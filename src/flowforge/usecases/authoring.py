"""Write a process definition, check it, publish it and read it."""

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel

from flowforge.audit_detail import AuditDetail
from flowforge.core.definition import ProcessDefinition, VersionStatus, parse_definition
from flowforge.core.describe import describe, form_lines, outline, resubmission_rule
from flowforge.core.directory import Directory, Principal, Role
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.validation import Issue, validate
from flowforge.examples import load_example
from flowforge.store import (
    ProcessRecord,
    Tx,
    VersionRecord,
    draft_of,
    insert_draft,
    insert_process,
    load_directory,
    publish_draft,
    replace_draft,
)
from flowforge.usecases.done import Done
from flowforge.usecases.guards import (
    check_draft,
    nothing_published,
    process_to_change,
    sees_drafts,
    visible_process,
)

DEFINITION_RULES = (
    "Exclusive branches must meet at one node before a parallel fork. A parallelGateway with "
    "several incoming and several outgoing flows is refused, and so is a parallelGateway that "
    "joins exclusive branches, because only one of them ever arrives. Let the branches meet at "
    "the next userTask or sendTask, or at an exclusiveGateway whose only outgoing flow is its "
    "default_flow, and lead that node to the fork. A condition may only read a required form "
    "field, so that nobody can avoid a step by leaving the field out. For a step that is needed "
    "in either of two cases, one exclusiveGateway is enough: lead one flow per case to that step, "
    "each with its own condition. Nobody can approve their own request. The applicant is left out "
    "of the approvers of every step, and a request with a step that nobody else can approve is "
    "refused at the start. When an assignee names a role, one person with that role is enough to "
    "approve the step. If every one of them has to approve, set completion to 'all' on that "
    "userTask. An approver can transfer their task to any other user except the applicant, so the "
    "person who decides does not always fit the assignee rule. Do not add steps or branches for a "
    "rejection. Every approver can reject, which sends the request back to its applicant to "
    "correct and resubmit. Set resubmission to 'reroute' unless the user wants something else. "
    "Without it, an applicant can change a value that a condition reads after someone has approved "
    "the old one, and the steps for the new value are left out. Set min "
    "on a number field when smaller values make no sense. An amount of money that has to be above "
    "zero takes a min of 0.01."
)


class ValidationReport(BaseModel):
    valid: bool
    issues: list[Issue]


class DraftView(BaseModel):
    process_key: str
    name: str
    version_no: int
    validation: ValidationReport


class VersionView(BaseModel):
    version_no: int
    status: VersionStatus
    outline: list[str]  # one readable line per flow, conditions included
    on_resubmission: str  # whether the approvals start again
    definition: ProcessDefinition


class ProcessView(BaseModel):
    key: str
    name: str
    current: VersionView | None
    draft: VersionView | None  # only admins see drafts


class PublishView(BaseModel):
    process_key: str
    name: str
    version_no: int
    replaces_version: int | None
    form: list[str]  # one readable line per field
    outline: list[str]
    on_resubmission: str  # whether the approvals start again
    removed: list[str]  # lines of the replaced version that this one no longer has
    added: list[str]
    definition_sha256: str  # ties a confirmation to the exact definition


class DefinitionSchemaView(BaseModel):
    json_schema: dict[str, Any]
    example: ProcessDefinition
    roles: list[str]


def create_process(tx: Tx, principal: Principal, definition: Mapping[str, Any]) -> Done[DraftView]:
    """Malformed JSON is INVALID_INPUT. A well-formed but invalid draft is saved and reported."""
    return _saved_draft(tx, insert_process(tx, parse_definition(definition)))


def update_process_draft(
    tx: Tx, principal: Principal, process_key: str, definition: Mapping[str, Any]
) -> Done[DraftView]:
    """The key inside the definition must equal `process_key`."""
    parsed = parse_definition(definition)
    if parsed.key != process_key:
        message = f"The definition has the key '{parsed.key}', but the process is '{process_key}'."
        raise DomainError(
            ErrorCode.INVALID_INPUT, message, {"issues": [{"path": ["key"], "message": message}]}
        )
    process = process_to_change(tx, principal, process_key)
    return _saved_draft(tx, replace_draft(tx, process, parsed))


def validate_process(tx: Tx, principal: Principal, process_key: str) -> Done[ValidationReport]:
    """Validates the draft."""
    draft = draft_of(visible_process(tx, principal, process_key))
    report = _report(draft.definition, load_directory(tx))
    detail = AuditDetail(version_no=draft.version_no, valid=report.valid)
    return Done(report, "process", process_key, detail)


def publish_process(
    tx: Tx, principal: Principal, process_key: str, *, rehearse: bool = False
) -> Done[PublishView]:
    """VALIDATION_FAILED carries `details.issues`. `rehearse` gives the same result, and only
    reads."""
    process: ProcessRecord
    if rehearse:
        process = visible_process(tx, principal, process_key)
        published = draft_of(process)
        check_draft(published, load_directory(tx))
    else:
        process = locked = process_to_change(tx, principal, process_key)
        check_draft(draft_of(locked), load_directory(tx))
        published = publish_draft(tx, locked)
    after = Counter(describe(published.definition))
    before = Counter(describe(process.current.definition)) if process.current else after
    view = PublishView(
        process_key=process_key,
        name=published.definition.name,
        version_no=published.version_no,
        replaces_version=process.current.version_no if process.current else None,
        form=form_lines(published.definition),
        outline=outline(published.definition),
        on_resubmission=resubmission_rule(published.definition),
        removed=list((before - after).elements()),
        added=list((after - before).elements()),
        definition_sha256=_sha256(published.definition),
    )
    detail = AuditDetail(
        version_no=view.version_no,
        replaces_version=view.replaces_version,
        definition_sha256=view.definition_sha256,
    )
    return Done(view, "process", process_key, detail)


def create_draft_from_published(tx: Tx, principal: Principal, process_key: str) -> Done[DraftView]:
    process = process_to_change(tx, principal, process_key)
    if process.current is None:
        raise nothing_published(process_key)
    return _saved_draft(tx, insert_draft(tx, process, process.current.definition))


def get_process(tx: Tx, principal: Principal, process_key: str) -> Done[ProcessView]:
    """A process that has only a draft is NOT_FOUND for anyone but an admin."""
    process = visible_process(tx, principal, process_key)
    view = ProcessView(
        key=process.key,
        name=process.name,
        current=version_view(process.current) if process.current else None,
        draft=version_view(process.draft) if process.draft and sees_drafts(principal) else None,
    )
    return Done(view, "process", process_key)


def get_definition_schema(tx: Tx, principal: Principal) -> Done[DefinitionSchemaView]:
    return Done(
        DefinitionSchemaView(
            json_schema={"description": DEFINITION_RULES} | ProcessDefinition.model_json_schema(),
            example=ProcessDefinition.model_validate(load_example("supplier_onboarding")),
            roles=list(Role),
        )
    )


def _report(definition: ProcessDefinition, directory: Directory) -> ValidationReport:
    result = validate(definition, directory)
    issues = result if isinstance(result, list) else []
    return ValidationReport(valid=not issues, issues=issues)


def _saved_draft(tx: Tx, draft: VersionRecord) -> Done[DraftView]:
    view = DraftView(
        process_key=draft.process_key,
        name=draft.definition.name,
        version_no=draft.version_no,
        validation=_report(draft.definition, load_directory(tx)),
    )
    detail = AuditDetail(
        version_no=draft.version_no,
        definition_sha256=_sha256(draft.definition),
        valid=view.validation.valid,
    )
    return Done(view, "process", draft.process_key, detail)


def _sha256(definition: ProcessDefinition) -> str:
    canonical = json.dumps(
        definition.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def version_view(version: VersionRecord) -> VersionView:
    return VersionView(
        version_no=version.version_no,
        status=version.status,
        outline=outline(version.definition),
        on_resubmission=resubmission_rule(version.definition),
        definition=version.definition,
    )
