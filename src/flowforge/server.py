"""The MCP boundary: tools, identity, the result envelope and the audit row of every call."""

import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from inspect import cleandoc
from typing import Annotated, Any, Generic, Literal, TypeVar

from mcp.server.elicitation import AcceptedElicitation, ElicitationResult
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import (
    ClientCapabilities,
    ElicitationCapability,
    FormElicitationCapability,
    ToolAnnotations,
)
from pydantic import BaseModel, Field

from flowforge import confirm, usecases
from flowforge.confirm import Confirmed, ConfirmOutcome, Declined, Failed, TokenRequired
from flowforge.core.directory import Principal
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.policy import require_role
from flowforge.store import AuditEntry, Store, StoreBusy, insert_audit
from flowforge.usecases import (
    ApprovalView,
    DefinitionSchemaView,
    Done,
    DraftView,
    InstanceView,
    PendingApprovals,
    ProcessView,
    PublishView,
    RejectionView,
    ValidationReport,
)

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
    principal: Principal
    now: Callable[[], datetime] = _utc_now
    always_use_tokens: bool = False


Ctx = Context[App, Any]


def resolve_principal(ctx: Ctx) -> Principal:
    """The only function that knows where the identity of a caller comes from."""
    return ctx.request_context.lifespan_context.principal


# --- One call: policy, transaction, audit row, envelope ---

AuditOutcome = Literal["denied", "failed", "confirmation_required", "declined"]
AUDIT_OUTCOMES: Mapping[str, AuditOutcome] = {
    ErrorCode.PERMISSION_DENIED: "denied",
    ErrorCode.NOT_ASSIGNEE: "denied",
    ErrorCode.CONFIRMATION_REQUIRED: "confirmation_required",
    ErrorCode.CONFIRMATION_DECLINED: "declined",
}


def run(ctx: Ctx, usecase: Callable[..., Done[T] | DomainError], **arguments: Any) -> ToolResult[T]:
    """A DomainError that the use case raises rolls back. One that it returns is committed."""
    app = ctx.request_context.lifespan_context
    principal = resolve_principal(ctx)
    tool = _tool_name(ctx)

    def audit(answer: Done[T] | Exception) -> AuditEntry:
        return _audit_entry(app.now(), principal, tool, arguments, answer)

    answer: Done[T] | Exception
    try:
        require_role(tool, principal)
        with app.store.write() as tx:
            answer = usecase(tx, principal, **arguments)
            insert_audit(tx, audit(answer))
    except Exception as error:
        if not isinstance(error, DomainError | StoreBusy):
            logger.exception("%s failed unexpectedly", tool)
        answer = error
        _audit_failure(app.store, audit(answer))

    if isinstance(answer, Done):
        return ToolResult(ok=True, data=answer.data)
    return ToolResult(ok=False, error=_error_info(answer))


def _audit_failure(store: Store, entry: AuditEntry) -> None:
    """The caller gets the answer even when its row cannot be written. Then the log has the row."""
    try:
        with store.write() as tx:
            insert_audit(tx, entry)
    except Exception as error:
        logger.error(
            "No audit row could be written for actor=%r tool=%r target=%r %r code=%r: %r",
            entry.actor_id,
            entry.tool,
            entry.target_type,
            entry.target_id,
            entry.error_code,
            error,
        )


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


def _audit_entry(
    at: datetime,
    principal: Principal,
    tool: str,
    arguments: Mapping[str, Any],
    answer: Done[Any] | Exception,
) -> AuditEntry:
    if isinstance(answer, Done):
        target = answer.target_type, answer.target_id
        return AuditEntry(at, principal.user_id, tool, *target, "ok", detail=answer.detail)
    code = _error_info(answer).code
    outcome = AUDIT_OUTCOMES.get(code, "failed")
    return AuditEntry(at, principal.user_id, tool, *_requested_target(arguments), outcome, code)


def _requested_target(
    arguments: Mapping[str, Any],
) -> tuple[Literal["process", "instance", "task"] | None, str | None]:
    match arguments:
        case {"process_key": key} | {"definition": {"key": str(key)}}:
            return "process", key
        case {"instance_id": instance_id}:
            return "instance", instance_id
        case {"task_id": task_id}:
            return "task", task_id
    return None, None


# --- Confirmation. Resolvers run before the tool body and may run again, so they never write. ---


# Accepting is the answer. A field to tick would stay unticked in clients that do not show fields.
class Answer(BaseModel):
    pass


Checked = Confirmed | TokenRequired | Failed


def _check(
    ctx: Ctx, token: str | None, usecase: confirm.UseCase[Any], **arguments: str | None
) -> Checked:
    app = ctx.request_context.lifespan_context
    try:
        principal, tool = resolve_principal(ctx), _tool_name(ctx)
        require_role(tool, principal)
        with app.store.preview() as tx:
            return confirm.check(tx, principal, tool, usecase, arguments, token, app.now())
    except Exception as error:
        return Failed(error)


def _confirmation(check: Callable[..., Checked]) -> Resolve:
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


def _check_publication(ctx: Ctx, process_key: str, confirmation_token: str | None) -> Checked:
    return _check(ctx, confirmation_token, usecases.publish_process, process_key=process_key)


def _check_approval(
    ctx: Ctx, task_id: str, comment: str | None, confirmation_token: str | None
) -> Checked:
    return _check(
        ctx, confirmation_token, usecases.approve_request, task_id=task_id, comment=comment
    )


def _check_rejection(
    ctx: Ctx, task_id: str, comment: str, confirmation_token: str | None
) -> Checked:
    return _check(
        ctx, confirmation_token, usecases.reject_request, task_id=task_id, comment=comment
    )


def run_confirmed(
    ctx: Ctx, outcome: ConfirmOutcome, usecase: confirm.UseCase[confirm.View], **arguments: Any
) -> ToolResult[confirm.View]:
    now = ctx.request_context.lifespan_context.now
    return run(ctx, confirm.confirmed(outcome, _tool_name(ctx), usecase, now), **arguments)


# --- Tools. The docstring of each one is what the agent reads. ---

ProcessKey = Annotated[
    str, Field(description="The `key` of the process definition, for example purchase_approval.")
]
Definition = Annotated[
    dict[str, Any],
    Field(
        description="The whole process definition as a JSON object. "
        "get_definition_schema returns its schema and an example."
    ),
]
TaskKey = Annotated[str, Field(description="A task_id from list_pending_approvals.")]
InstanceKey = Annotated[str, Field(description="The id of a request, for example REQ-0001.")]
Token = Annotated[
    str | None,
    Field(
        description="Leave this out on the first call. When the tool answers with "
        "CONFIRMATION_REQUIRED, show error.details.summary to the user and wait for the answer. "
        "Only after the user has agreed to that summary, call again with the same arguments and "
        "error.details.confirmation_token. A token works once and expires after ten minutes."
    ),
]


def get_definition_schema(ctx: Ctx) -> ToolResult[DefinitionSchemaView]:
    """Get the JSON schema of a process definition, a complete example, and the known roles.

    Call this first when you are about to write or change a definition. It changes nothing.

    Next: write the definition and pass it to create_process, or to update_process_draft when the
    process already has a draft.
    """
    return run(ctx, usecases.get_definition_schema)


def create_process(ctx: Ctx, definition: Definition) -> ToolResult[DraftView]:
    """Create a new approval process from a definition and save it as draft version 1. Admins only.

    Call get_definition_schema before you write the definition. A definition with the wrong
    structure is refused with INVALID_INPUT. One with the right structure but broken logic is saved,
    and data.validation lists each issue with the id of the element to fix.

    Next: fix any issues with update_process_draft. When data.validation.valid is true, call
    publish_process, because nobody can start a request until the process is published. If the
    process already exists, use create_draft_from_published or update_process_draft instead.
    """
    return run(ctx, usecases.create_process, definition=definition)


def update_process_draft(
    ctx: Ctx, process_key: ProcessKey, definition: Definition
) -> ToolResult[DraftView]:
    """Replace the draft of a process with a new definition. Admins only.

    Send the whole definition, not only the changed part. Its `key` must equal process_key.
    get_definition_schema returns the schema and an example, and get_process returns the current
    draft. The published version stays as it is.

    Next: fix the issues in data.validation by calling this again, then call publish_process.
    A process without a draft needs create_draft_from_published first.
    """
    return run(ctx, usecases.update_process_draft, process_key=process_key, definition=definition)


def validate_process(ctx: Ctx, process_key: ProcessKey) -> ToolResult[ValidationReport]:
    """Check the draft of a process and list every issue. Admins only. It changes nothing.

    create_process and update_process_draft already return the same report, so use this to check a
    draft that was saved earlier. Each issue names the element to fix and gives a hint.

    Next: fix the issues with update_process_draft, or call publish_process when data.valid is true.
    """
    return run(ctx, usecases.validate_process, process_key=process_key)


def publish_process(
    ctx: Ctx,
    process_key: ProcessKey,
    outcome: Annotated[ConfirmOutcome, _confirmation(_check_publication)],
    confirmation_token: Token = None,
) -> ToolResult[PublishView]:
    """Publish the draft of a process, so that new requests use it. Admins only.

    A published version can never be changed. Requests that are already running keep the version
    they started with. A draft with issues is refused with VALIDATION_FAILED.

    Once the user wants this, call it without asking them again, because nothing changes until they
    confirm. Either the client asks them directly, or this answers with CONFIRMATION_REQUIRED and
    a token: see confirmation_token.

    Next: people can call start_process_instance. To change the process later, call
    create_draft_from_published.
    """
    return run_confirmed(ctx, outcome, usecases.publish_process, process_key=process_key)


def create_draft_from_published(ctx: Ctx, process_key: ProcessKey) -> ToolResult[DraftView]:
    """Copy the published version of a process into a new draft, to change it. Admins only.

    Use this to change a process that is already published. A process has at most one draft, so
    this is refused with INVALID_STATE while one exists.

    Next: read the draft with get_process, send the changed definition to update_process_draft,
    then call publish_process. Names are only labels, so when you change a limit, also change every
    name that mentions it.
    """
    return run(ctx, usecases.create_draft_from_published, process_key=process_key)


def get_process(ctx: Ctx, process_key: ProcessKey) -> ToolResult[ProcessView]:
    """Show a process: its definition and a readable outline of the steps, branches and approvers.

    Use it to learn which form fields a request needs, or who approves what. data.current is the
    published version. data.draft is only shown to admins. It changes nothing. An unknown key is
    refused with NOT_FOUND, which lists the processes you can see.

    Next: start_process_instance starts a request, with data.current.definition.form_fields as the
    form to fill in.
    """
    return run(ctx, usecases.get_process, process_key=process_key)


def start_process_instance(
    ctx: Ctx,
    process_key: ProcessKey,
    form: Annotated[
        dict[str, Any],
        Field(
            description="Values by field name, for example "
            '{"item": "Oscilloscope", "amount": 8000}. get_process lists the fields.'
        ),
    ],
) -> ToolResult[InstanceView]:
    """Submit a request on a published process. You become its applicant.

    Call get_process first to see the form fields. Wrong or missing values are refused with
    INVALID_INPUT, which lists every problem.

    Next: data.tasks shows who has to approve now. They find the request with
    list_pending_approvals. Follow it with get_instance and data.instance_id. If an approver
    rejects it, get_instance says what to do.
    """
    return run(ctx, usecases.start_process_instance, process_key=process_key, form=form)


def list_pending_approvals(ctx: Ctx) -> ToolResult[PendingApprovals]:
    """List the requests that wait for an approval by the user you act for. It changes nothing.

    Use it to find a task_id, or to answer "what do I have to approve?". An empty list means that
    nothing waits for this user.

    Next: show the request to the user. If they agree with it, call approve_request with its
    task_id. If they do not, call reject_request. get_instance has the full history.
    """
    return run(ctx, usecases.list_pending_approvals)


def approve_request(
    ctx: Ctx,
    task_id: TaskKey,
    outcome: Annotated[ConfirmOutcome, _confirmation(_check_approval)],
    comment: Annotated[
        str | None,
        Field(
            description="The user's own comment, which is stored with the approval. Leave it out "
            "when the user gave none."
        ),
    ] = None,
    confirmation_token: Token = None,
) -> ToolResult[ApprovalView]:
    """Approve one task of a request.

    The request moves on when nobody else has to approve the same step. Only an assignee of the task
    can approve it, anyone else gets NOT_ASSIGNEE. An approval cannot be taken back. A user who does
    not agree with the request needs reject_request instead.

    Once the user wants this, call it without asking them again, because nothing changes until they
    confirm. Either the client asks them directly, or this answers with CONFIRMATION_REQUIRED and
    a token: see confirmation_token.

    Next: data.instance shows where the request is now and who approves next.
    """
    return run_confirmed(ctx, outcome, usecases.approve_request, task_id=task_id, comment=comment)


def reject_request(
    ctx: Ctx,
    task_id: TaskKey,
    comment: Annotated[
        str,
        Field(
            description="What is wrong with the request, in the user's own words. The applicant "
            "reads it to know what to fix. It cannot be empty, so ask the user when they gave no "
            "reason."
        ),
    ],
    outcome: Annotated[ConfirmOutcome, _confirmation(_check_rejection)],
    confirmation_token: Token = None,
) -> ToolResult[RejectionView]:
    """Reject one task of a request, which sends the whole request back to its applicant.

    One rejection is enough. Every other task that is still pending on the request is cancelled.
    Approvals already given stay valid. The applicant can correct the form and resubmit it, and then
    this task and the cancelled ones are asked again. Only an assignee of the task can reject it,
    anyone else gets NOT_ASSIGNEE. A rejection cannot be taken back.

    Once the user wants this and has given a reason, call it without asking them again, because
    nothing changes until they confirm. Either the client asks them directly, or this answers with
    CONFIRMATION_REQUIRED and a token: see confirmation_token.

    Next: the applicant has to act. They see the comment with get_instance and continue with
    resubmit_request.
    """
    return run_confirmed(ctx, outcome, usecases.reject_request, task_id=task_id, comment=comment)


def resubmit_request(
    ctx: Ctx,
    instance_id: InstanceKey,
    form: Annotated[
        dict[str, Any],
        Field(
            description="The whole corrected form, not only the changed values. It replaces the "
            "old one, so an optional field that you leave out is removed. get_instance shows the "
            "current values."
        ),
    ],
) -> ToolResult[InstanceView]:
    """Send a returned request back to its approvers with a corrected form. Only for its applicant.

    Call get_instance first. A request can be resubmitted while data.status is returned, and
    data.returned.comment says what the approver wants fixed. Take the new values from the user.
    Wrong or missing values are refused with INVALID_INPUT, which lists every problem.

    The request continues where it was rejected. Approvals already given stay valid, and the path it
    has already taken is not chosen again, even when a changed value would now lead elsewhere.

    Next: data.current_nodes shows who has to approve now. Follow it with get_instance.
    """
    return run(ctx, usecases.resubmit_request, instance_id=instance_id, form=form)


def get_instance(ctx: Ctx, instance_id: InstanceKey) -> ToolResult[InstanceView]:
    """Show one request: its form, status, current step, decisions with comments, and who was told.

    Use it to answer "where is my request?". It is visible to the applicant, to everyone who has or
    had a task on it, and to admins. Everyone else gets NOT_FOUND. It changes nothing.

    data.current_nodes shows who has approved the current step and who still has to. With completion
    "any", one person from waiting_for is enough. With "all", every one of them has to approve.
    When data.status is returned, an approver has rejected the request, and data.returned says who,
    why, and what the applicant does next.

    Next: if a pending task lists the user you act for, call approve_request or reject_request with
    its task_id. If data.status is returned and the user you act for is the applicant, call
    resubmit_request.
    """
    return run(ctx, usecases.get_instance, instance_id=instance_id)


READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
ADDS = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
REPLACES = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)

TOOLS: Mapping[Callable[..., ToolResult[Any]], ToolAnnotations] = {
    get_definition_schema: READS,
    create_process: ADDS,
    update_process_draft: REPLACES,
    validate_process: READS,
    publish_process: REPLACES,
    create_draft_from_published: ADDS,
    get_process: READS,
    start_process_instance: ADDS,
    list_pending_approvals: READS,
    approve_request: REPLACES,
    reject_request: REPLACES,
    resubmit_request: REPLACES,
    get_instance: READS,
}

INSTRUCTIONS = """
Build approval processes, then run them. An admin writes a definition, publishes it, and people
start requests on it and approve or reject them. A rejected request goes back to its applicant,
who can correct and resubmit it. Who you act for is fixed by the connection.
Every tool answers with {ok, data, error}. When ok is false, error.code says why and error.message
says what to do about it.
To find a process, call get_process with your best guess of its key. If there is no such process,
the error lists those you can see.
"""


def build_server(app: App) -> MCPServer[App]:
    @asynccontextmanager
    async def lifespan(_: MCPServer[App]) -> AsyncIterator[App]:
        yield app

    server = MCPServer(
        "flowforge",
        version=version("flowforge-mcp"),
        instructions=cleandoc(INSTRUCTIONS),
        lifespan=lifespan,
    )
    for tool, annotations in TOOLS.items():
        server.add_tool(tool, description=cleandoc(tool.__doc__ or ""), annotations=annotations)
    return server
