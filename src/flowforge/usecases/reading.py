"""Look up requests and the audit log. Nothing here changes anything."""

from typing import get_args

from pydantic import BaseModel

from flowforge.audit_detail import AuditDetail
from flowforge.core.directory import Directory, Principal, Role
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.state import InstanceId, InstanceStatus
from flowforge.policy import POLICY
from flowforge.store import (
    InstanceRecord,
    Involvement,
    Outcome,
    TargetType,
    Tx,
    find_instances,
    load_directory,
    load_instances,
    search_audit,
)
from flowforge.usecases.done import Done
from flowforge.usecases.guards import (
    check_choice,
    check_instance_visible,
    check_limit,
    how_to_continue,
    viewer_of,
    visible_instance,
    visible_process,
)
from flowforge.views import (
    MAX_AUDIT_ROWS,
    AuditRow,
    InstanceView,
    audit_row,
    instance_view,
    open_steps,
)

MAX_FOUND = 50


class FoundRequest(BaseModel):
    instance_id: str
    process_key: str
    process_name: str
    applicant_id: str
    applicant_name: str
    status: InstanceStatus
    round: int
    waits_at: list[str]  # names of the steps that wait for an approval
    waits_for: list[str]  # ids of the people who can act now


class FoundRequests(BaseModel):
    requests: list[FoundRequest]  # newest first
    total_matches: int  # with those that the limit left out
    note: str | None


class AuditRows(BaseModel):
    rows: list[AuditRow]  # newest first
    total_matches: int  # with those that the limit left out
    note: str | None


def get_instance(tx: Tx, principal: Principal, instance_id: str) -> Done[InstanceView]:
    """Visible to the applicant, anyone who has or had a task on it, and admins."""
    record = visible_instance(tx, principal, instance_id)
    return Done(instance_view(tx, record, load_directory(tx)), "instance", instance_id)


def search_requests(
    tx: Tx,
    principal: Principal,
    status: InstanceStatus | None = None,
    process_key: str | None = None,
    involvement: Involvement | None = None,
    text: str | None = None,
    after: str | None = None,
    limit: int = 20,
) -> Done[FoundRequests]:
    """Only finds what get_instance would show this person."""
    check_choice("status", status, get_args(InstanceStatus))
    check_choice("involvement", involvement, get_args(Involvement))
    check_limit(limit, MAX_FOUND)
    if process_key is not None:
        visible_process(tx, principal, process_key)
    if after is not None:
        check_instance_visible(tx, principal, after)
    matches, total = find_instances(
        tx,
        principal.user_id,
        viewer_of(principal),
        status=status,
        process_key=process_key,
        involvement=involvement,
        text=(text or "").strip(),
        limit=limit + 1,  # the last one only tells that there are more
        after=None if after is None else InstanceId(after),
    )
    shown = matches[:limit]
    note = None
    if len(matches) > limit:
        note = _more_matches(total, limit, after, last=shown[-1])
    elif after is not None:
        note = (
            f"The list of {total} matches ends here. A request that was started or began to match "
            "since your first call can be nearer its start."
        )
    directory = load_directory(tx)
    view = FoundRequests(
        requests=[_found(one, directory) for one in load_instances(tx, shown)],
        total_matches=total,
        note=note,
    )
    filters = {
        "status": status,
        "process_key": process_key,
        "involvement": involvement,
        "text": text,
    }
    asked = {name: value for name, value in filters.items() if value is not None}
    return Done(view, detail=AuditDetail(filters=asked, total_matches=total))


def _more_matches(total: int, limit: int, after: str | None, last: str) -> str:
    shown = f"the newest {limit}" if after is None else f"{limit}"
    return (
        f"Only {shown} of {total} matches are shown. {how_to_continue(last, limit, MAX_FOUND)} To "
        "get fewer matches, narrow the filters."
    )


def _found(record: InstanceRecord, directory: Directory) -> FoundRequest:
    state = record.state
    steps = open_steps(record)
    waits_for = {user_id for step in steps for user_id in step.waiting_for}
    return FoundRequest(
        instance_id=state.id,
        process_key=record.version.process_key,
        process_name=record.version.definition.name,
        applicant_id=state.applicant,
        applicant_name=directory.users[state.applicant].name,
        status=state.status,
        round=state.round,
        waits_at=[step.name for step in steps],
        waits_for=[state.applicant] if state.status == "returned" else sorted(waits_for),
    )


def get_audit_log(
    tx: Tx,
    principal: Principal,
    instance_id: str | None = None,
    actor: str | None = None,
    tool: str | None = None,
    outcome: Outcome | None = None,
    limit: int = 50,
) -> Done[AuditRows]:
    """The rows of one request for whoever may see it, or of everything for an admin."""
    if instance_id is not None:
        visible_instance(tx, principal, instance_id)
    elif Role.ADMIN not in principal.roles:
        raise DomainError(
            ErrorCode.PERMISSION_DENIED,
            "Only an admin can read the audit log of everything. Pass the instance_id of one "
            "request to read its rows. search_requests finds the requests you can see.",
            {"required_roles": [Role.ADMIN], "your_roles": sorted(principal.roles)},
        )
    check_choice("actor", actor, load_directory(tx).users)
    check_choice("tool", tool, POLICY)
    check_choice("outcome", outcome, get_args(Outcome))
    check_limit(limit, MAX_AUDIT_ROWS)
    entries, total = search_audit(
        tx,
        limit,
        instance_id=InstanceId(instance_id) if instance_id is not None else None,
        actor=actor,
        tool=tool,
        outcome=outcome,
    )
    view = AuditRows(
        rows=[audit_row(entry) for entry in entries],
        total_matches=total,
        note=_left_out(total, limit, MAX_AUDIT_ROWS),
    )
    filters = {"actor": actor, "tool": tool, "outcome": outcome}
    asked = {name: value for name, value in filters.items() if value is not None}
    target_type: TargetType | None = "instance" if instance_id is not None else None
    return Done(view, target_type, instance_id, AuditDetail(filters=asked))


def _left_out(total: int, limit: int, most: int) -> str | None:
    if total <= limit:
        return None
    more = f", or raise limit, which can be up to {most}" if limit < most else ""
    return (
        f"Only the newest {limit} of {total} matches are shown. To see the others, narrow the "
        f"filters{more}."
    )
