from collections.abc import Mapping

from flowforge.core.directory import Principal, Role
from flowforge.core.errors import DomainError, ErrorCode

ADMIN_ONLY = frozenset({Role.ADMIN})
EVERYONE = frozenset(Role)

POLICY: Mapping[str, frozenset[Role]] = {
    "get_definition_schema": EVERYONE,
    "create_process": ADMIN_ONLY,
    "update_process_draft": ADMIN_ONLY,
    "validate_process": ADMIN_ONLY,
    "publish_process": ADMIN_ONLY,
    "create_draft_from_published": ADMIN_ONLY,
    "get_process": EVERYONE,
    "start_process_instance": EVERYONE,
    "list_pending_approvals": EVERYONE,
    "approve_request": EVERYONE,
    "reject_request": EVERYONE,
    "resubmit_request": EVERYONE,
    "get_instance": EVERYONE,
    "search_requests": EVERYONE,
    "transfer_task": EVERYONE,
    "remind_approvers": EVERYONE,
    "get_audit_log": EVERYONE,  # without an instance_id, the use case asks for an admin
    "get_comment_context": EVERYONE,
    "simulate_request": EVERYONE,  # for a draft, the use case asks for an admin
    "backtest_draft": ADMIN_ONLY,
}

# These run in a read transaction, which never commits, so a change that one made would be lost.
READ_ONLY = frozenset(
    {
        "get_definition_schema",
        "validate_process",
        "get_process",
        "list_pending_approvals",
        "get_instance",
        "search_requests",
        "get_audit_log",
        "get_comment_context",
        "simulate_request",
        "backtest_draft",
    }
)


def require_role(tool: str, principal: Principal) -> None:
    """Raises PERMISSION_DENIED.

    Rules about one object are elsewhere. The engine decides who may issue a command on a request,
    such as NOT_ASSIGNEE. The use cases decide who may see something or ask for it.
    """
    allowed = POLICY[tool]
    if not allowed & principal.roles:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            f"{principal.user_id} may not call {tool}. It needs the role {_listed(allowed)}.",
            {"required_roles": sorted(allowed), "your_roles": sorted(principal.roles)},
        )


def _listed(roles: frozenset[Role]) -> str:
    return " or ".join(sorted(roles))
