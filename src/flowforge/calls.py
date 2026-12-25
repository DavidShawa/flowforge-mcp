"""Around every tool call: identity, role, confirmation, transaction, audit row, envelope."""

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import ClientCapabilities, ElicitationCapability, FormElicitationCapability
from pydantic import BaseModel

from flowforge import confirm
from flowforge.audit_detail import write_detail
from flowforge.confirm import Confirmed, ConfirmOutcome, Declined, Failed, TokenRequired
from flowforge.core.directory import Principal
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.identity import FixedTokens, current_principal
from flowforge.policy import READ_ONLY, require_role
from flowforge.signin import SignIn
from flowforge.store import AuditEntry, Outcome, Store, StoreBusy, TargetType, insert_audit
from flowforge.usecases import Done

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class ErrorInfo(BaseModel):
    code: ErrorCode | Literal["BUSY", "INTERNAL_ERROR"]
    message: str
    details: dict[str, Any] | None = None


class ToolResult(BaseModel, Generic[T]):
    """Every tool answers with this. `data` is set when `ok` is true, `error` when it is false."""

    ok: bool
    data: T | None = None
    error: ErrorInfo | None = None


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class App:
    store: Store
    # One user for the whole process, or what tells the user of each request.
    caller: Principal | SignIn | FixedTokens
    now: Callable[[], datetime] = _utc_now
    always_use_tokens: bool = False


Ctx = Context[App, Any]


def resolve_principal(app: App) -> Principal:
    """The only function that knows where the identity of a caller comes from.

    It needs no Context, because the SDK gives none to a static resource or a completion. Over HTTP
    it raises when no request with a verified token is being served.
    """
    return app.caller if isinstance(app.caller, Principal) else current_principal(app.store)


# --- One call: policy, transaction, audit row, envelope ---


def is_failure(envelope: Mapping[str, Any]) -> bool:
    """Whether the protocol calls this answer an error. Takes a ToolResult as JSON.

    CONFIRMATION_REQUIRED is the normal first step of a confirmation, and a client that sees an
    error there may give up.
    """
    return not envelope["ok"] and envelope["error"]["code"] != ErrorCode.CONFIRMATION_REQUIRED


AUDIT_OUTCOMES: Mapping[str, Outcome] = {
    ErrorCode.PERMISSION_DENIED: "denied",
    ErrorCode.NOT_ASSIGNEE: "denied",
    ErrorCode.CONFIRMATION_REQUIRED: "confirmation_required",
    ErrorCode.CONFIRMATION_DECLINED: "declined",
}


def run(ctx: Ctx, usecase: Callable[..., Done[T] | DomainError], **arguments: Any) -> ToolResult[T]:
    """A DomainError that the use case raises rolls back. One that it returns is committed.

    A look-up holds the write lock only for its audit row. Without that row there is no answer.
    """
    app = ctx.request_context.lifespan_context
    principal = resolve_principal(app)
    tool = _tool_name(ctx)

    def audit(answer: Done[T] | Exception) -> AuditEntry:
        return audit_entry(app.now(), principal, tool, arguments, answer)

    answer: Done[T] | Exception
    try:
        require_role(tool, principal)
        if tool in READ_ONLY:
            with app.store.read() as tx:
                answer = usecase(tx, principal, **arguments)
            with app.store.write() as tx:
                insert_audit(tx, audit(answer))
        else:
            with app.store.write() as tx:
                answer = usecase(tx, principal, **arguments)
                insert_audit(tx, audit(answer))
    except Exception as error:
        if not isinstance(error, DomainError | StoreBusy):
            logger.exception("%s failed unexpectedly", tool)
        answer = _audit_failure(app.store, audit(error), error)

    if isinstance(answer, Done):
        return ToolResult(ok=True, data=answer.data)
    return ToolResult(ok=False, error=_error_info(answer))


def _audit_failure(store: Store, entry: AuditEntry, error: Exception) -> Exception:
    """What the caller gets. When the row cannot be written, the log has it instead.

    A refusal can say what is stored, so the caller does not get it while its row has to wait. A
    look-up never gives it without the row, whatever the trouble is.
    """
    try:
        with store.write() as tx:
            insert_audit(tx, entry)
    except Exception as trouble:
        logger.error(
            "No audit row could be written for actor=%r tool=%r target=%r %r code=%r: %r",
            entry.actor_id,
            entry.tool,
            entry.target_type,
            entry.target_id,
            entry.error_code,
            trouble,
        )
        if isinstance(error, DomainError) and (
            isinstance(trouble, StoreBusy) or entry.tool in READ_ONLY
        ):
            return trouble
    return error


def _tool_name(ctx: Ctx) -> str:
    params = ctx.request_context.params or {}
    return str(params["name"])


def _error_info(error: Exception) -> ErrorInfo:
    if isinstance(error, DomainError):
        return ErrorInfo(code=error.code, message=error.message, details=error.details)
    if isinstance(error, StoreBusy):
        return ErrorInfo(
            code="BUSY",
            message="Another process is using the database, so nothing was changed. "
            "Try the same call again shortly.",
        )
    return ErrorInfo(
        code="INTERNAL_ERROR",
        message="The server failed unexpectedly and changed nothing. Its log has the details.",
    )


def audit_entry(
    at: datetime,
    principal: Principal,
    tool: str,
    arguments: Mapping[str, Any],
    answer: Done[Any] | Exception,
) -> AuditEntry:
    if isinstance(answer, Done):
        target = answer.target_type, answer.target_id
        detail = write_detail(answer.detail)
        return AuditEntry(at, principal.user_id, tool, *target, "ok", detail=detail)
    code = _error_info(answer).code
    outcome = AUDIT_OUTCOMES.get(code, "failed")
    return AuditEntry(at, principal.user_id, tool, *_requested_target(arguments), outcome, code)


def _requested_target(arguments: Mapping[str, Any]) -> tuple[TargetType | None, str | None]:
    match arguments:
        case {"process_key": str(key)} | {"definition": {"key": str(key)}}:
            return "process", key
        case {"instance_id": str(instance_id)}:
            return "instance", instance_id
        case {"task_id": task_id}:
            return "task", task_id
    return None, None


# --- Confirmation. Resolvers run before the tool body and may run again, so they never write. ---


# Accepting is the answer. A field to tick would stay unticked in clients that do not show fields.
class Answer(BaseModel):
    pass


Checked = Confirmed | TokenRequired | Failed


def preview(
    ctx: Ctx, token: str | None, usecase: confirm.UseCase[Any], **arguments: str | None
) -> Checked:
    app = ctx.request_context.lifespan_context
    try:
        principal, tool = resolve_principal(app), _tool_name(ctx)
        require_role(tool, principal)
        with app.store.preview() as tx:
            return confirm.check(tx, principal, tool, usecase, arguments, token, app.now())
    except Exception as error:
        return Failed(error)


def confirmation(check: Callable[..., Checked]) -> Resolve:
    """Ask through the client when it can show a form. Otherwise a token is still required.

    `check` is a resolver of its own, because its fingerprint has to be the one from before the
    question. Computed after the answer, it would accept a change that the user never saw.
    """

    def ask(ctx: Ctx, checked: Annotated[Checked, Resolve(check)]) -> Elicit[Answer] | None:
        if isinstance(checked, TokenRequired) and _can_ask(ctx):
            return Elicit(confirm.question(checked), Answer)
        return None

    def decide(
        checked: Annotated[Checked, Resolve(check)],
        answer: Annotated[ElicitationResult[Answer], Resolve(ask)],
    ) -> ConfirmOutcome:
        match checked, answer:
            case _, AcceptedElicitation(data=None):  # nobody was asked
                return checked
            case TokenRequired(fingerprint=fingerprint), AcceptedElicitation():
                return Confirmed(fingerprint)
        return Declined()

    return Resolve(decide)


def _can_ask(ctx: Ctx) -> bool:
    # Without a mode, the check would also accept a client that can only open URLs.
    form = ElicitationCapability(form=FormElicitationCapability())
    return not ctx.request_context.lifespan_context.always_use_tokens and (
        ctx.session.check_client_capability(ClientCapabilities(elicitation=form))
    )


def run_confirmed(
    ctx: Ctx, outcome: ConfirmOutcome, usecase: confirm.UseCase[confirm.View], **arguments: Any
) -> ToolResult[confirm.View]:
    now = ctx.request_context.lifespan_context.now
    return run(ctx, confirm.confirmed(outcome, _tool_name(ctx), usecase, now), **arguments)
