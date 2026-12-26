"""What the store holds, as JSON for programs. Read-only, and as open as the page itself."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query
from pydantic import BaseModel

from flowforge.core.errors import DomainError
from flowforge.core.state import InstanceId
from flowforge.core.validation import ExplorationReport
from flowforge.store import Store, load_directory, search_audit
from flowforge.views import MAX_AUDIT_ROWS, AuditRow, audit_row
from flowforge.web.board import (
    ProcessBoard,
    RequestBoard,
    read_processes,
    read_request,
    read_requests,
)
from flowforge.web.paths import read_paths
from flowforge.web.pipeline import Call, read_calls
from flowforge.web.runs import LoadTest, read_load_tests
from flowforge.web.steps import Replay, read_steps
from flowforge.web.telemetry import LoadMeter, Telemetry

MAX_VERSION = 2**31 - 1  # more would not fit into the column


class Health(BaseModel):
    status: str


class Requests(BaseModel):
    requests: list[RequestBoard]  # newest first
    older_requests: int  # how many more there are. Each can still be read by its id


class AuditLog(BaseModel):
    rows: list[AuditRow]  # newest first
    total: int  # with those that the limit left out


def create_health(store: Store) -> APIRouter:
    """Apart from the rest, because it shows no data."""
    api = APIRouter()

    @api.get("/health")
    def health() -> Health:
        with store.read() as tx:
            load_directory(tx)
        return Health(status="ok")

    return api


def create_api(store: Store) -> APIRouter:
    api = APIRouter()
    meter = LoadMeter(store)

    @api.get("/api/processes")
    def processes() -> list[ProcessBoard]:
        with store.read() as tx:
            return read_processes(tx, load_directory(tx))

    @api.get("/api/processes/{key}/versions/{no}/paths")
    def paths(key: str, no: Annotated[int, Path(ge=1, le=MAX_VERSION)]) -> ExplorationReport:
        """At most MAX_REPORTED_RUNS paths, and only as many as fit into MAX_ANSWER_BYTES."""
        with store.read() as tx:
            try:
                return read_paths(tx, key, no)
            except DomainError as error:
                raise HTTPException(404, f"No version {no} of a process '{key}'.") from error

    @api.get("/api/requests")
    def requests() -> Requests:
        with store.read() as tx:
            newest, older = read_requests(tx)
        return Requests(requests=newest, older_requests=older)

    @api.get("/api/requests/{request_id}")
    def request(request_id: str) -> RequestBoard:
        with store.read() as tx:
            try:
                return read_request(tx, InstanceId(request_id))
            except DomainError as error:
                raise HTTPException(404, f"No request with id '{request_id}'.") from error

    @api.get("/api/requests/{request_id}/steps")
    def steps(request_id: str) -> Replay:
        """The newest MAX_STEPS steps, and only as many as fit into MAX_ANSWER_BYTES."""
        with store.read() as tx:
            try:
                return read_steps(tx, InstanceId(request_id))
            except DomainError as error:
                raise HTTPException(404, f"No request with id '{request_id}'.") from error

    @api.get("/api/audit")
    def audit(limit: Annotated[int, Query(ge=1, le=MAX_AUDIT_ROWS)] = 50) -> AuditLog:
        with store.read() as tx:
            entries, total = search_audit(
                tx, limit, instance_id=None, actor=None, tool=None, outcome=None
            )
        return AuditLog(rows=[audit_row(entry) for entry in entries], total=total)

    @api.get("/api/pipeline")
    def pipeline(limit: Annotated[int, Query(ge=1, le=MAX_AUDIT_ROWS)] = 100) -> list[Call]:
        """Newest first. There is no total, because counting would read the whole log."""
        with store.read() as tx:
            return read_calls(tx, limit)

    @api.get("/api/telemetry")
    def telemetry() -> Telemetry:
        """The last minute, and only as many tools as fit into MAX_ANSWER_BYTES."""
        return meter.read()

    @api.get("/api/telemetry/runs")
    def runs() -> list[LoadTest]:
        """Apart from the live numbers, which the page asks for again and again."""
        return read_load_tests()

    return api
