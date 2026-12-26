"""Confirmation of sensitive tools: what the user is asked, and proof that it is what runs."""

import hashlib
import json
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from pydantic import BaseModel

from flowforge.core.describe import literal
from flowforge.core.directory import Directory, Principal, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.stages import FINGERPRINT_LENGTH, Stages
from flowforge.store import (
    ConfirmationToken,
    Tx,
    find_confirmation,
    insert_confirmation,
    load_directory,
    mark_confirmation_used,
)
from flowforge.usecases import Done
from flowforge.usecases.authoring import PublishView
from flowforge.usecases.deciding import ApprovalView, RejectionView
from flowforge.views import InstanceView, TaskView

TOKEN_LIFETIME = timedelta(minutes=10)

NEXT_STEP = (
    "Show the summary to the user and wait for the answer. Call this tool again with the same "
    "arguments and confirmation_token only after the user has agreed to this summary."
)
START_OVER = (
    "Nothing was changed. Call this tool again without confirmation_token to get a new summary."
)


@dataclass(frozen=True)
class Confirmed:
    """The user agreed to the result with this fingerprint. No other result may be committed."""

    fingerprint: str
    token_hash: str | None = None


@dataclass(frozen=True)
class Declined:
    pass


@dataclass(frozen=True)
class TokenRequired:
    summary: str
    fingerprint: str


@dataclass(frozen=True)
class Failed:
    """An error as a value, because the SDK reports what a resolver raises without the envelope."""

    error: Exception


ConfirmOutcome = Confirmed | Declined | TokenRequired | Failed

View = TypeVar("View", PublishView, ApprovalView, RejectionView)
UseCase = Callable[..., Done[View]]


def check(
    tx: Tx,
    principal: Principal,
    tool: str,
    usecase: UseCase[View],
    arguments: Mapping[str, str | None],
    token: str | None,
    now: datetime,
    stages: Stages,
) -> Confirmed | TokenRequired:
    """Rehearse the use case, and look at the token if any. This only reads, so it waits for nobody
    and nobody waits for it. `confirmed` compares the result once more under the lock."""
    view = usecase(tx, principal, **arguments, rehearse=True).data
    fingerprint = _fingerprint(tool, principal, arguments, view)
    stages.end("rehearsal", "ok", fingerprint)
    if token is None:
        return TokenRequired(_summary(view, load_directory(tx)), fingerprint)

    token_hash = _hash(token)
    issued = find_confirmation(tx, token_hash)
    if (
        issued is None
        or issued.used_at is not None
        or issued.fingerprint != fingerprint  # covers the user and the arguments too
        or issued.expires_at <= now
    ):
        stages.end("confirmation", "token_wrong")
        raise DomainError(
            ErrorCode.CONFIRMATION_INVALID,
            "The confirmation token is unknown, expired or already used, or what it confirmed is "
            f"not what this call would do now. {START_OVER}",
        )
    stages.end("confirmation", "token_accepted")
    return Confirmed(fingerprint, token_hash)


def confirmed(
    outcome: ConfirmOutcome,
    tool: str,
    usecase: UseCase[View],
    now: Callable[[], datetime],
    stages: Stages,
) -> Callable[..., Done[View] | DomainError]:
    """The use case, limited to the result that the user confirmed."""

    def run(tx: Tx, principal: Principal, **arguments: str | None) -> Done[View] | DomainError:
        match outcome:
            case Failed(error):
                raise error
            case Declined():
                raise DomainError(
                    ErrorCode.CONFIRMATION_DECLINED,
                    "The user did not confirm, so nothing was changed. "
                    "Ask the user what to do instead of calling this again.",
                )
            case TokenRequired():
                required = _issue_token(tx, principal, outcome, now())
                stages.end("confirmation", "token_issued")
                return required
            case Confirmed(fingerprint, token_hash):
                done = usecase(tx, principal, **arguments)
                result = _fingerprint(tool, principal, arguments, done.data)
                if result != fingerprint:
                    stages.end("execution", "write_mismatched", result)
                    raise DomainError(
                        ErrorCode.CONFIRMATION_INVALID,
                        f"The situation changed after the user was asked. {START_OVER}",
                    )
                if token_hash:
                    mark_confirmation_used(tx, token_hash, now())
                stages.end("execution", "write_matched", result)
                return done

    return run


def question(required: TokenRequired) -> str:
    """Ends with a reference, because the SDK compares the text to notice a changed question."""
    return f"{required.summary}\nReference: {required.fingerprint[:FINGERPRINT_LENGTH]}"


def _issue_token(
    tx: Tx, principal: Principal, required: TokenRequired, now: datetime
) -> DomainError:
    token = f"cf_{secrets.token_urlsafe(24)}"
    expires_at = now + TOKEN_LIFETIME
    insert_confirmation(
        tx,
        ConfirmationToken(_hash(token), principal.user_id, required.fingerprint, expires_at),
    )
    return DomainError(
        ErrorCode.CONFIRMATION_REQUIRED,
        "Nothing was changed yet. The user has to see the summary and agree to it first. An "
        "earlier request to do this does not count, because it came before the summary.",
        {
            "summary": required.summary,
            "confirmation_token": token,
            "expires_at": expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "next_step": NEXT_STEP,
        },
    )


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _fingerprint(
    tool: str,
    principal: Principal,
    arguments: Mapping[str, str | None],
    view: BaseModel,
) -> str:
    # A reminder changes nothing that the user agrees to, so it must not undo a confirmation.
    seen = view.model_dump(mode="json", exclude={"instance": {"reminders"}})
    confirmed = [tool, principal.user_id, arguments, seen]
    canonical = json.dumps(confirmed, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


# --- The summary. A person decides on this text alone. ---


def _summary(view: PublishView | ApprovalView | RejectionView, directory: Directory) -> str:
    match view:
        case PublishView():
            return "\n".join(_publish_lines(view))
        case ApprovalView():
            return "\n".join(_approval_lines(view, directory))
        case RejectionView():
            return "\n".join(_rejection_lines(view, directory))


def _publish_lines(view: PublishView) -> list[str]:
    return [
        f"Publish version {view.version_no} of {literal(view.name)} ({view.process_key})?",
        "A published version cannot be changed.",
        *_replacement_lines(view),
        "Form:",
        *(f"  {line}" for line in view.form or ["no fields"]),
        "Steps:",
        *(f"  {line}" for line in view.outline),
        "After a rejection:",
        f"  {view.on_resubmission}",
    ]


def _replacement_lines(view: PublishView) -> list[str]:
    old = view.replaces_version
    if old is None:
        return ["This is the first published version."]
    changes = [*(f"  - {line}" for line in view.removed), *(f"  + {line}" for line in view.added)]
    return [
        f"It replaces version {old} for new requests. "
        "Requests that are already running keep their version.",
        f"Changes from version {old}:"
        if changes
        else f"The name, the form and the steps are the same as in version {old}.",
        *changes,
    ]


def _approval_lines(view: ApprovalView, directory: Directory) -> list[str]:
    waiting = _steps([t for t in view.instance.tasks if t.status == "pending"], directory)
    return [
        f"Approve {literal(view.node_name)} for request {view.instance.instance_id}?",
        "An approval cannot be undone.",
        *_origin_lines(view.instance),
        f"After this approval: {f'waits for {waiting}' if waiting else 'the request is complete'}",
        *([f"Notifies: {_names(view.notified, ', ', directory)}"] if view.notified else []),
        f"Comment: {literal(view.comment) if view.comment else 'none'}",
        *_form_lines(view),
    ]


def _rejection_lines(view: RejectionView, directory: Directory) -> list[str]:
    instance = view.instance
    cancelled = _steps([t for t in instance.tasks if t.cancelled_by == view.task_id], directory)
    return [
        f"Reject {literal(view.node_name)} for request {instance.instance_id}?",
        "A rejection cannot be undone.",
        *_origin_lines(instance),
        f"After this rejection: the request goes back to {instance.applicant_name}, who can change "
        "the form and resubmit it",
        *([f"Stops waiting for: {cancelled}"] if cancelled else []),
        f"Comment: {literal(view.comment)}",
        *_form_lines(view),
    ]


def _origin_lines(instance: InstanceView) -> list[str]:
    return [
        f"Process: {literal(instance.process_name)}, version {instance.version_no}",
        f"Applicant: {instance.applicant_name}",
    ]


def _form_lines(view: ApprovalView | RejectionView) -> list[str]:
    """These come last, so that a long value cannot push the other lines out of sight."""
    left_out = ", ".join(map(literal, view.form_fields_left_empty))
    return [
        *([f"Form fields left empty: {left_out}"] if left_out else []),
        "Form:",
        *(f"  {literal(name)}: {literal(value)}" for name, value in view.instance.form.items()),
    ]


def _steps(tasks: Iterable[TaskView], directory: Directory) -> str:
    return " and ".join(
        f"{literal(task.node_name)} ({_names(task.candidates, ' or ', directory)})"
        for task in tasks
    )


def _names(user_ids: Iterable[str], joined_by: str, directory: Directory) -> str:
    return joined_by.join(directory.users[UserId(user_id)].name for user_id in user_ids)
