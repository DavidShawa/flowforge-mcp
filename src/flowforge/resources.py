"""Everything that an agent reads about the resources, and the completion of their arguments.

The docstring of a resource is its description.
"""

from collections.abc import Callable, Mapping
from inspect import cleandoc

from anyio import to_thread
from mcp.server.caching import CacheableMethod, CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.types import (
    Completion,
    CompletionArgument,
    CompletionContext,
    PromptReference,
    ResourceTemplateReference,
)

from flowforge import usecases
from flowforge.calls import App, busy_as_error, read, resolve_principal

DEFINITION_SCHEMA = "flowforge://schema/definition"
PROCESSES = "flowforge://processes"
PROCESS_VERSION = "flowforge://processes/{process_key}/versions/{version_no}"
REQUEST = "flowforge://requests/{instance_id}"
REQUEST_TIMELINE = "flowforge://requests/{instance_id}/timeline"
USER_INBOX = "flowforge://users/{user_id}/inbox"

HOUR_MS = 60 * 60 * 1000
# The lists are the same for every caller and change only with a new version of the server. What a
# resource contains depends on the caller, and one hint has to do for all of them, so no client may
# keep it, not even the public schema.
CACHE_HINTS: Mapping[CacheableMethod, CacheHint] = {
    "resources/list": CacheHint(ttl_ms=HOUR_MS, scope="public"),
    "resources/templates/list": CacheHint(ttl_ms=HOUR_MS, scope="public"),
    "resources/read": CacheHint(ttl_ms=0, scope="private"),
}


def add_resources(server: MCPServer[App], app: App) -> None:
    """They get the app from here, because the SDK gives no Context to one without arguments."""

    def resource(uri: str, title: str) -> Callable[[Callable[..., str]], Callable[..., str]]:
        def add(show: Callable[..., str]) -> Callable[..., str]:
            description = cleandoc(show.__doc__ or "")
            return server.resource(
                uri, title=title, description=description, mime_type="application/json"
            )(show)

        return add

    @resource(DEFINITION_SCHEMA, "How to write a process definition")
    def definition_schema() -> str:
        """The JSON schema of a process definition, a complete example, and the known roles.

        Read it before you write or change a definition. It has the same as the tool
        get_definition_schema, so you need only one of them, and only once.

        Next: pass your definition to create_process, or to update_process_draft when the process
        already has a draft. Only admins can call these two.
        """
        return read(app, "get_definition_schema", DEFINITION_SCHEMA, usecases.get_definition_schema)

    @resource(PROCESSES, "Processes you can see")
    def processes() -> str:
        """The approval processes that you can see, each with its key, name and version numbers.

        Read it to find out which processes there are, or the key of one, instead of guessing a key
        for get_process. published_version is the version that a new request uses. draft_version is
        only shown to admins.

        Next: call get_process with a key to see the form fields and the steps. Then
        start_process_instance starts a request.
        """
        return read(app, "get_process", PROCESSES, usecases.list_processes)

    @resource(PROCESS_VERSION, "One version of a process")
    def process_version(process_key: str, version_no: str) -> str:
        """One version of a process: its definition and a readable outline of its steps.

        Read it to see the version that a request runs on, which can be older than the published
        one. get_instance has its process_key and version_no. For the published version and the
        draft, the tool get_process is enough. A published version never changes. A draft is only
        shown to admins, and for everyone else it does not exist.

        Next: to change the process, an admin calls create_draft_from_published, which copies the
        published version and not an older one.
        """
        uri = PROCESS_VERSION.format(process_key=process_key, version_no=version_no)
        version = {"process_key": process_key, "version_no": version_no}
        return read(app, "get_process", uri, usecases.get_process_version, **version)

    @resource(REQUEST, "One request")
    def request(instance_id: str) -> str:
        """One request as it is now: its form, status, tasks, transfers, reminders and comments.

        It has the same as the data of the tool get_instance, so you need only one of them. Its
        applicant, everyone who has or had a task on it, and admins can read it. For everyone else
        it does not exist. An instance_id looks like REQ-0001, and search_requests finds it.

        Next: current_nodes says who has to act. An approver calls approve_request or
        reject_request with a task_id from tasks. When returned is set, its next_step says what the
        applicant does.
        """
        uri = REQUEST.format(instance_id=instance_id)
        return read(app, "get_instance", uri, usecases.get_instance, instance_id=instance_id)

    @resource(REQUEST_TIMELINE, "What happened to a request")
    def request_timeline(instance_id: str) -> str:
        """What happened to one request, oldest first: who did what, when, and who was asked next.

        Read it to tell the story of a request, or to find out when something was decided, which
        get_instance does not say. It leaves out look-ups and refused calls, which get_audit_log
        has. Whoever can read the request can read this. It has the newest 100 events, and note
        says when there are more.

        Next: read the request itself or call get_instance to see how it stands now.
        """
        uri = REQUEST_TIMELINE.format(instance_id=instance_id)
        return read(app, "get_instance", uri, usecases.get_timeline, instance_id=instance_id)

    @resource(USER_INBOX, "Approvals that wait for a user")
    def user_inbox(user_id: str) -> str:
        """The tasks that wait for an approval by one user, the first 20 of them.

        Read your own, or that of any user if you are an admin. For everyone else it does not
        exist. For your own tasks, the tool list_pending_approvals has the same, needs no user_id,
        and can filter and continue the list. In the inbox of another user, "you" means that user.

        Next: only that user can decide, with approve_request or reject_request and a task_id from
        here.
        """
        uri = USER_INBOX.format(user_id=user_id)
        return read(app, "list_pending_approvals", uri, usecases.get_inbox, user_id=user_id)


def add_completion(server: MCPServer[App], app: App) -> None:
    @server.completion()  # type: ignore[no-untyped-call, untyped-decorator]
    async def complete(
        _ref: PromptReference | ResourceTemplateReference,
        argument: CompletionArgument,
        context: CompletionContext | None,
    ) -> Completion:
        """Goes by the name of the argument, which means the same in every template and prompt.

        It leaves no audit row. Clients ask with every key that is pressed, and the answer has only
        ids that the caller can see anyway.
        """
        filled = (context.arguments if context else None) or {}

        def look_up() -> Completion:
            with busy_as_error():
                return found()

        def found() -> Completion:
            principal = resolve_principal(app)
            with app.store.read() as tx:
                values, more = usecases.complete(
                    tx, principal, argument.name, argument.value, filled
                )
            return Completion(values=values, has_more=more)

        return await to_thread.run_sync(look_up)
