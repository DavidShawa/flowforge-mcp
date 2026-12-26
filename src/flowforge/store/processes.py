"""Processes and their versions. No function changes a published version."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, Row, func, insert, select, update

from flowforge.core.definition import ProcessDefinition, ValidatedDefinition, VersionStatus
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.store.backends import insert_if_new, lock_rows
from flowforge.store.database import Tx
from flowforge.store.schema import is_draft, process_versions, processes


@dataclass(frozen=True)
class VersionRecord:
    id: int
    process_key: str
    version_no: int
    status: VersionStatus
    definition: ProcessDefinition


@dataclass(frozen=True)
class ProcessRecord:
    key: str
    name: str
    current: VersionRecord | None
    draft: VersionRecord | None


def version_from(row: Row[Any]) -> VersionRecord:
    return VersionRecord(
        id=row.id,
        process_key=row.process_key,
        version_no=row.version_no,
        status=row.status,
        definition=ProcessDefinition.model_validate(row.definition),
    )


def find_version(tx: Tx, *where: ColumnElement[bool]) -> VersionRecord | None:
    row = tx.execute(select(process_versions).where(*where)).one_or_none()
    return version_from(row) if row else None


def published_definition(version: VersionRecord) -> ValidatedDefinition:
    """Being published is the proof: publishing checked it, and it never changes after that."""
    assert version.status == "published"
    return ValidatedDefinition(version.definition)


def process_names(tx: Tx, *, unpublished: bool) -> dict[str, str]:
    """Names by key, in the order of the keys. Processes that only have a draft are optional."""
    query = select(processes.c.key, processes.c.name).order_by(processes.c.key)
    if not unpublished:
        query = query.where(processes.c.current_version_id.is_not(None))
    return {row.key: row.name for row in tx.execute(query)}


def lock_process(tx: Tx, key: str) -> None:
    """Before the first look at a process whose versions are about to change. Without such a process
    there is nothing to lock."""
    lock_rows(tx, select(processes.c.key).where(processes.c.key == key), processes)


def load_process(tx: Tx, key: str) -> ProcessRecord:
    """Raises NOT_FOUND."""
    row = tx.execute(select(processes).where(processes.c.key == key)).one_or_none()
    if row is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"No process with key '{key}'.")
    return ProcessRecord(
        key=row.key,
        name=row.name,
        current=find_version(tx, process_versions.c.id == row.current_version_id),
        draft=find_version(tx, process_versions.c.process_key == key, is_draft),
    )


def newest_versions(tx: Tx, keys: Collection[str]) -> dict[str, dict[VersionStatus, int]]:
    """By process and status. The newest published version is the current one."""
    rows = tx.execute(
        select(
            process_versions.c.process_key,
            process_versions.c.status,
            func.max(process_versions.c.version_no).label("version_no"),
        )
        .where(process_versions.c.process_key.in_(keys))
        .group_by(process_versions.c.process_key, process_versions.c.status)
    )
    found: dict[str, dict[VersionStatus, int]] = {key: {} for key in keys}
    for row in rows:
        found[row.process_key][row.status] = row.version_no
    return found


def version_numbers(tx: Tx, key: str, *, draft: bool) -> list[int]:
    """Newest first. The draft is optional."""
    query = select(process_versions.c.version_no).where(process_versions.c.process_key == key)
    if not draft:
        query = query.where(process_versions.c.status == "published")
    return list(tx.scalars(query.order_by(process_versions.c.version_no.desc())))


def load_version(tx: Tx, key: str, version_no: int) -> VersionRecord:
    """Raises NOT_FOUND."""
    found = find_version(
        tx, process_versions.c.process_key == key, process_versions.c.version_no == version_no
    )
    if found is None:
        raise DomainError(ErrorCode.NOT_FOUND, f"Process '{key}' has no version {version_no}.")
    return found


def versions_of(tx: Tx, key: str) -> list[VersionRecord]:
    """Newest first, the draft included."""
    rows = tx.execute(
        select(process_versions)
        .where(process_versions.c.process_key == key)
        .order_by(process_versions.c.version_no.desc())
    )
    return [version_from(row) for row in rows]


def draft_of(process: ProcessRecord) -> VersionRecord:
    """Raises INVALID_STATE without a draft."""
    if process.draft is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{process.key}' has no draft. Call create_draft_from_published first.",
        )
    return process.draft


def _insert_version(tx: Tx, definition: ProcessDefinition, version_no: int) -> VersionRecord:
    row = tx.execute(
        insert(process_versions)
        .values(
            process_key=definition.key,
            version_no=version_no,
            status="draft",
            definition=definition.model_dump(mode="json"),
        )
        .returning(process_versions)
    ).one()
    return version_from(row)


def insert_process(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """New process with version 1 as a draft. Raises INVALID_STATE when the key exists."""
    key = definition.key
    if not insert_if_new(tx, processes, key=key, name=definition.name):
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{key}' already exists. Change its draft with update_process_draft. "
            "If it has no draft, call create_draft_from_published first.",
        )
    return _insert_version(tx, definition, 1)


def insert_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """Next version as a draft. Raises INVALID_STATE when a draft already exists."""
    key = definition.key
    if load_process(tx, key).draft:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{key}' already has a draft. Change it with update_process_draft.",
        )
    versions = select(func.max(process_versions.c.version_no)).where(
        process_versions.c.process_key == key
    )
    return _insert_version(tx, definition, tx.scalars(versions).one() + 1)


def replace_draft(tx: Tx, definition: ProcessDefinition) -> VersionRecord:
    """An unpublished process takes the name of its draft.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    draft = draft_of(load_process(tx, definition.key))
    tx.execute(
        update(processes)
        .where(processes.c.key == definition.key, processes.c.current_version_id.is_(None))
        .values(name=definition.name)
    )
    row = tx.execute(
        update(process_versions)
        .where(process_versions.c.id == draft.id)
        .values(definition=definition.model_dump(mode="json"))
        .returning(process_versions)
    ).one()
    return version_from(row)


def publish_draft(tx: Tx, key: str) -> VersionRecord:
    """Draft becomes the current version, and the process takes its name.

    Raises NOT_FOUND without a process, INVALID_STATE without a draft.
    """
    draft = draft_of(load_process(tx, key))
    row = tx.execute(
        update(process_versions)
        .where(process_versions.c.id == draft.id)
        .values(status="published")
        .returning(process_versions)
    ).one()
    tx.execute(
        update(processes)
        .where(processes.c.key == key)
        .values(name=draft.definition.name, current_version_id=draft.id)
    )
    return version_from(row)
