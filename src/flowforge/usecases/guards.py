"""Checks that several use cases share: who may see what, and which arguments make sense."""

from collections.abc import Iterable

from flowforge.core.definition import ValidatedDefinition
from flowforge.core.directory import Directory, Principal, Role, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import InstanceId, TaskId
from flowforge.core.validation import validate
from flowforge.store import (
    InstanceRecord,
    ProcessRecord,
    Tx,
    VersionRecord,
    instance_of_task,
    is_visible,
    load_instance,
    load_process,
    no_instance,
    no_task,
    process_names,
    version_numbers,
)


def viewer_of(principal: Principal) -> UserId | None:
    """Whose requests to look at. None for an admin, who sees every request."""
    return None if Role.ADMIN in principal.roles else principal.user_id


def check_instance_visible(tx: Tx, principal: Principal, instance_id: str) -> InstanceId:
    """NOT_FOUND for anyone who may not see it, so ids cannot be probed."""
    if not is_visible(tx, InstanceId(instance_id), viewer_of(principal)):
        raise no_instance(instance_id)
    return InstanceId(instance_id)


def visible_instance(tx: Tx, principal: Principal, instance_id: str) -> InstanceRecord:
    return load_instance(tx, check_instance_visible(tx, principal, instance_id))


def check_task_visible(tx: Tx, principal: Principal, task_id: TaskId) -> InstanceId:
    """Like check_instance_visible. The numbers of tasks can be guessed as easily."""
    instance_id = instance_of_task(tx, task_id)
    if not is_visible(tx, instance_id, viewer_of(principal)):
        raise no_task(task_id)
    return instance_id


def instance_with_task(tx: Tx, principal: Principal, task_id: TaskId) -> InstanceRecord:
    return load_instance(tx, check_task_visible(tx, principal, task_id))


def sees_drafts(principal: Principal) -> bool:
    return Role.ADMIN in principal.roles


def visible_processes(tx: Tx, principal: Principal) -> dict[str, str]:
    """Names by key. A process that has only a draft is there for those who see drafts."""
    return process_names(tx, unpublished=sees_drafts(principal))


def visible_versions(tx: Tx, principal: Principal, key: str) -> list[int]:
    """The numbers, newest first, of a process that the caller can see."""
    return version_numbers(tx, key, draft=sees_drafts(principal))


def visible_process(tx: Tx, principal: Principal, key: str) -> ProcessRecord:
    check_process_visible(tx, principal, key)
    return load_process(tx, key)


def check_process_visible(tx: Tx, principal: Principal, key: str) -> None:
    """NOT_FOUND lists what the caller can see. For anyone but an admin, a process that has only a
    draft is not in that list, so it cannot be told from one that does not exist."""
    known = visible_processes(tx, principal)
    if key not in known:
        hint = f"The known keys are: {', '.join(known)}." if known else "None is published yet."
        raise DomainError(
            ErrorCode.NOT_FOUND,
            f"No process with key '{key}'. {hint}",
            {"known_processes": [{"key": k, "name": name} for k, name in known.items()]},
        )


def nothing_published(key: str) -> DomainError:
    return DomainError(
        ErrorCode.INVALID_STATE,
        f"Process '{key}' has no published version. Publish its draft with publish_process first.",
    )


def check_draft(draft: VersionRecord, directory: Directory) -> ValidatedDefinition:
    """The draft, ready to run or to publish. VALIDATION_FAILED carries `details.issues`."""
    result = validate(draft.definition, directory)
    if isinstance(result, ValidatedDefinition):
        return result
    raise DomainError(
        ErrorCode.VALIDATION_FAILED,
        f"The draft of '{draft.process_key}' has {len(result)} issue(s) to fix first.",
        {"issues": [issue.model_dump(mode="json") for issue in result]},
    )


def check_choice(argument: str, value: str | None, allowed: Iterable[str]) -> None:
    """Checked here and not by the SDK, whose refusal has neither an envelope nor an audit row."""
    if value is not None and value not in allowed:
        raise invalid_argument(
            argument, f"{argument} cannot be '{value}'. Use one of these: {', '.join(allowed)}."
        )


def check_limit(limit: int, most: int) -> None:
    if not 1 <= limit <= most:
        raise invalid_argument("limit", f"limit has to be from 1 to {most}, and {limit} is not.")


def how_to_continue(last: str, limit: int, most: int) -> str:
    """For the note of a list that has more after `last`."""
    text = f'To see the next ones, call this again with the same arguments and after "{last}".'
    if limit < most:
        text += f" To get more at once, raise limit, which can be up to {most}."
    return text


def invalid_argument(argument: str, message: str, **details: str) -> DomainError:
    issues = [{"path": argument, "message": message}]
    return DomainError(ErrorCode.INVALID_INPUT, message, {"issues": issues} | details)
