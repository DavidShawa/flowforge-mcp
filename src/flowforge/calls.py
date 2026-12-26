"""Around every tool call: identity, role, confirmation, transaction, audit row, envelope.

Reading a resource goes the same way, without a confirmation and an envelope. Every stage is
measured, and the result is stored beside the audit row.
"""

import logging
import math
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import CancelledError
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from anyio import current_effective_deadline, from_thread
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INTERNAL_ERROR,
    ClientCapabilities,
    ElicitationCapability,
    FormElicitationCapability,
)
from pydantic import BaseModel
from pydantic_core import to_json

from flowforge import confirm
from flowforge.audit_detail import AuditDetail, write_detail
from flowforge.confirm import Confirmed, ConfirmOutcome, Declined, Failed, TokenRequired
from flowforge.core.directory import Principal
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.text import readable_name
from flowforge.identity import FixedTokens, current_principal
from flowforge.policy import READ_ONLY, require_role
from flowforge.signin import SignIn
from flowforge.stages import StageName, Stages
from flowforge.store import (
    AuditEntry,
    CallStats,
    Outcome,
    Store,
    StoreBusy,
    TargetType,
    Transport,
    Tx,
    insert_audit,
    insert_call_stats,
)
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

    @property
    def transport(self) -> Transport:
        """How it was started: over stdio a process has one user, and over HTTP each request."""
        return "stdio" if isinstance(self.caller, Principal) else "http"


Ctx = Context[App, Any]


def resolve_principal(app: App) -> Principal:
    """The only function that knows where the identity of a caller comes from.

    It needs no Context, because the SDK gives none to a static resource or a completion. Over HTTP
    it raises when no request with a verified token is being served.
    """
    return app.caller if isinstance(app.caller, Principal) else current_principal(app.store)


async def is_still_signed_in(app: App) -> bool:
    """For an answer that goes on for hours. The SDK checks a token only when its request comes."""
    if isinstance(app.caller, Principal):
        return True
    token = get_access_token()
    if token is None:
        return False
    if isinstance(app.caller, SignIn):
        found = await app.caller.load_access_token(token.token)
    else:
        found = await app.caller.verify_token(token.token)
    return found is not None and found.expires_at is None


# --- The request that is being served ---


@dataclass(frozen=True)
class Request:
    protocol_version: str | None = None
    client_name: str | None = None
    stages: Stages = field(default_factory=Stages)  # of a tool. A prompt can read twice


_request: ContextVar[Request] = ContextVar("request")


@contextmanager
def serving(ctx: Ctx | None) -> Iterator[None]:
    """Whatever runs inside belongs to this request, also in the threads that the SDK starts.

    Not an argument, because the SDK gives no Context to a static resource.
    """
    request = Request()
    if ctx is not None:
        client = ctx.session.client_params
        name = readable_name(client.client_info.name) if client else None
        request = Request(ctx.protocol_version, name)
    token = _request.set(request)
    try:
        yield
    finally:
        _request.reset(token)


def _current_request() -> Request:
    return _request.get(None) or Request()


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


NO_SOURCE: Mapping[str, str] = {}  # of a tool


def run(ctx: Ctx, usecase: Callable[..., Done[T] | DomainError], **arguments: Any) -> ToolResult[T]:
    return _run(ctx, _current_request(), "execution", usecase, arguments)


def report_progress(ctx: Ctx, done: int, total: int, message: str) -> None:
    """From the thread of a tool. The client hears of it when it asked for progress.

    When the client has cancelled the call, this ends it. What it raises is no Exception, so
    nothing answers and no audit row is written.
    """

    async def send() -> None:
        # A cancellation from before this moment does not reach the task that runs this, so the
        # sending could wait forever for a client that has left. A later one ends the wait.
        if current_effective_deadline() > -math.inf:
            await ctx.report_progress(done, total, message)

    with suppress(CancelledError):  # which is an Exception, unlike the one that follows
        from_thread.run(send)
    from_thread.check_cancelled()


def _run(
    ctx: Ctx,
    request: Request,
    attempt: StageName | None,
    usecase: Callable[..., Done[T] | DomainError],
    arguments: Mapping[str, Any],
) -> ToolResult[T]:
    app = ctx.request_context.lifespan_context
    return _envelope(_audited(app, request, _tool_name(ctx), attempt, usecase, arguments))


def read(
    app: App,
    tool: str,
    uri: str,
    usecase: Callable[..., Done[T]],
    /,
    *,
    prompt: str | None = None,
    **arguments: Any,
) -> str:
    """The content of a resource, as JSON: the `data` of an answer, without the envelope.

    `tool` is the one that tells the caller the same or the most similar thing. Its role applies,
    and the audit row has its name, with the URI in the detail. `prompt` is the name of the prompt
    that shows this content, if any, and the detail has it too.
    """
    source = {"resource": uri} if prompt is None else {"resource": uri, "prompt": prompt}
    request = replace(_current_request(), stages=Stages())
    answer = _audited(app, request, tool, "execution", usecase, arguments, source)
    if isinstance(answer, Done):
        return answer.data.model_dump_json()
    error = _error_info(answer)
    not_found = error.code == ErrorCode.NOT_FOUND
    raise (ResourceNotFoundError if not_found else ResourceError)(error.message)


def _audited(
    app: App,
    request: Request,
    tool: str,
    attempt: StageName | None,
    usecase: Callable[..., Done[T] | DomainError],
    arguments: Mapping[str, Any],
    source: Mapping[str, str] = NO_SOURCE,
) -> Done[T] | Exception:
    """A DomainError that the use case raises rolls back. One that it returns is committed.

    A look-up holds the write lock only for its audit row. Without that row there is no answer. When
    the caller cannot be found out, there is an error and no row, because a row needs an actor.
    `attempt` is the stage that the use case stands for, if any.
    """
    stages = request.stages
    stages.resume()
    try:
        principal = _identify(app, stages)
    except Exception as error:
        logger.error(
            "No audit row could be written for tool=%r, because its caller is not known: %r",
            tool,
            error,
            exc_info=not isinstance(error, StoreBusy),
        )
        return error

    def row(answer: Done[T] | Exception, result_bytes: int) -> _Row:
        entry = audit_entry(app.now(), principal, tool, arguments, answer, source)
        return _Row(entry, request, app.transport, result_bytes)

    answer: Done[T] | Exception
    try:
        _check_role(tool, principal, stages)
        if tool in READ_ONLY:
            with stages.cut_short(attempt), app.store.read() as tx:
                answer = usecase(tx, principal, **arguments)
            stages.end("execution", "read")
            result_bytes = _result_bytes(answer, source)
            with app.store.write() as tx:
                row(answer, result_bytes).insert(tx)
        else:
            with stages.cut_short(attempt), app.store.write() as tx:
                answer = usecase(tx, principal, **arguments)
                if attempt not in stages:  # a confirmed use case has said itself how it ended
                    stages.end("execution", "write")
                row(answer, _result_bytes(answer, source)).insert(tx)
    except Exception as error:
        if not isinstance(error, DomainError | StoreBusy):
            logger.exception("%s failed unexpectedly", tool)
        answer = _audit_failure(app.store, row(error, _result_bytes(error, source)), error)
    return answer


def _identify(app: App, stages: Stages) -> Principal:
    principal = resolve_principal(app)
    stages.end("identity", "process" if isinstance(app.caller, Principal) else "token")
    return principal


def _check_role(tool: str, principal: Principal, stages: Stages) -> None:
    try:
        require_role(tool, principal)
    except DomainError:
        stages.end("policy", "denied")
        raise
    stages.end("policy", "allowed")


@dataclass(frozen=True)
class _Row:
    """An audit row, and how its call went. Neither is stored without the other."""

    entry: AuditEntry
    request: Request
    transport: Transport
    result_bytes: int

    def insert(self, tx: Tx) -> None:
        audit_id = insert_audit(tx, self.entry)
        request = self.request
        request.stages.end("audit", "written")
        stats = CallStats(
            request.stages.as_json(),
            request.protocol_version,
            self.transport,
            request.client_name,
            self.result_bytes,
        )
        insert_call_stats(tx, audit_id, stats)


def _audit_failure(store: Store, row: _Row, error: Exception) -> Exception:
    """What the caller gets. When the row cannot be written, the log has it instead.

    A refusal can say what is stored, so the caller does not get it while its row has to wait. A
    look-up never gives it without the row, whatever the trouble is.
    """
    entry = row.entry
    try:
        with store.write() as tx:
            row.insert(tx)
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


def _envelope(answer: Done[T] | Exception) -> ToolResult[T]:
    if isinstance(answer, Done):
        return ToolResult(ok=True, data=answer.data)
    return ToolResult(ok=False, error=_error_info(answer))


def _result_bytes(answer: Done[Any] | Exception, source: Mapping[str, str]) -> int:
    """Of the text that the client gets: the envelope of a tool, or what `read` gives or raises."""
    if not source:
        return len(to_json(_envelope(answer), fallback=str))  # as the SDK writes it
    if isinstance(answer, Done):
        return len(to_json(answer.data))
    return len(_error_info(answer).message.encode())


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


@contextmanager
def busy_as_error() -> Iterator[None]:
    """For what has no envelope and no `read` around it: a prompt, a completion, a subscription.
    The SDK passes the text of an MCPError on, and hides that of any other exception."""
    try:
        yield
    except StoreBusy as error:
        raise MCPError(INTERNAL_ERROR, _error_info(error).message) from error


def audit_entry(
    at: datetime,
    principal: Principal,
    tool: str,
    arguments: Mapping[str, Any],
    answer: Done[Any] | Exception,
    source: Mapping[str, str] = NO_SOURCE,
) -> AuditEntry:
    """`source` is what the detail says about where the data was read, when no tool was called."""
    if isinstance(answer, Done):
        target = answer.target_type, answer.target_id
        detail = write_detail(answer.detail.model_copy(update=source))
        return AuditEntry(at, principal.user_id, tool, *target, "ok", detail=detail)
    code = _error_info(answer).code
    outcome = AUDIT_OUTCOMES.get(code, "failed")
    # Without the URI, the row of a refused inbox would not say whose it was.
    refused = write_detail(AuditDetail.model_validate(source)) if source else None
    target = _requested_target(arguments)
    return AuditEntry(at, principal.user_id, tool, *target, outcome, code, refused)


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
    stages = _current_request().stages
    stages.resume()
    try:
        principal, tool = _identify(app, stages), _tool_name(ctx)
        _check_role(tool, principal, stages)
        with stages.cut_short("rehearsal"), app.store.read() as tx:
            return confirm.check(tx, principal, tool, usecase, arguments, token, app.now(), stages)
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
                _current_request().stages.end("confirmation", "client_agreed")
                return Confirmed(fingerprint)
        _current_request().stages.end("confirmation", "client_declined")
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
    request = _current_request()
    attempt: StageName | None = None  # what failed or was declined before is only told again
    match outcome:
        case Confirmed():
            attempt = "execution"
        case TokenRequired():
            attempt = "confirmation"
    limited = confirm.confirmed(outcome, _tool_name(ctx), usecase, now, request.stages)
    return _run(ctx, request, attempt, limited, arguments)
