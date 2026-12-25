"""What the store holds, as JSON for programs. Read-only, and as open as the page itself."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from flowforge.core.errors import DomainError
from flowforge.core.state import InstanceId
from flowforge.store import Store, load_directory, search_audit
from flowforge.views import MAX_AUDIT_ROWS, AuditRow, audit_row
from flowforge.web.board import (
    ProcessBoard,
    RequestBoard,
    read_processes,
    read_request,
    read_requests,
)
from flowforge.web.pipeline import Call, read_calls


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

    @api.get("/api/processes")
    def processes() -> list[ProcessBoard]:
        with store.read() as tx:
            return read_processes(tx, load_directory(tx))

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

    return api
