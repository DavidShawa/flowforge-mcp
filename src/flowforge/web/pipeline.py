"""How the newest calls went, stage by stage. Read-only.

It shows no more than the audit log and its stats have. A prompt has one row there for each resource
that it reads, and none if it reads nothing. Rows from before the name of the prompt was recorded
look like any other read of a resource.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from flowforge.audit_detail import read_detail
from flowforge.core.text import readable_name
from flowforge.store import AuditEntry, CallStats, Outcome, Transport, Tx, newest_calls

STAGES = ("identity", "policy", "rehearsal", "confirmation", "execution", "audit")
PASSED = frozenset(
    {
        "process",
        "token",
        "allowed",
        "ok",
        "token_accepted",
        "client_agreed",
        "read",
        "write",
        "write_matched",
        "written",
    }
)

StageStatus = Literal[
    "passed",
    "stopped",  # the call ended here without doing what it was for
    "not_needed",  # the call went on to a later stage without this one
    "not_reached",
]


CallKind = Literal["tool", "resource", "prompt"]


class Stage(BaseModel):
    name: str
    status: StageStatus
    # The rest is None for a stage that the call did not enter.
    conclusion: str | None = None
    ms: float | None = None
    fingerprint: str | None = None  # of what was rehearsed, or of what was then done


class Pipeline(BaseModel):
    protocol_version: str | None
    transport: Transport
    client_name: str | None  # what the client calls itself, made readable
    result_bytes: int
    total_ms: float  # of the stages. The SDK and the network come on top
    stages: list[Stage]  # always all of STAGES, in this order


class Call(BaseModel):
    id: int
    at: datetime
    kind: CallKind
    name: str  # of the tool or the prompt, or the URI of the resource
    resource: str | None  # the URI that was read, also for a prompt
    actor_id: str
    outcome: Outcome
    error_code: str | None
    is_error: bool  # whether the protocol calls the answer an error
    pipeline: Pipeline | None  # None for a call from before the stages were measured


def read_calls(tx: Tx, limit: int) -> list[Call]:
    """Newest first."""
    return [_call(*row) for row in newest_calls(tx, limit)]


def _call(id_: int, entry: AuditEntry, stats: CallStats | None) -> Call:
    detail = read_detail(entry.detail)
    kind: CallKind = "prompt" if detail.prompt else "resource" if detail.resource else "tool"
    return Call(
        id=id_,
        at=entry.at,
        kind=kind,
        name=detail.prompt or detail.resource or entry.tool,
        resource=detail.resource,
        actor_id=entry.actor_id,
        outcome=entry.outcome,
        error_code=entry.error_code,
        # Being asked to confirm is the normal first step of a confirmation.
        is_error=entry.outcome not in ("ok", "confirmation_required"),
        pipeline=_pipeline(stats, succeeded=entry.outcome == "ok") if stats else None,
    )


def _pipeline(stats: CallStats, *, succeeded: bool) -> Pipeline:
    return Pipeline(
        protocol_version=stats.protocol_version,
        transport=stats.transport,
        client_name=readable_name(stats.client_name),  # older code stored it as it came
        result_bytes=stats.result_bytes,
        total_ms=round(sum(stage["ms"] for stage in stats.stages), 3),
        stages=_stages({stage["name"]: stage for stage in stats.stages}, succeeded),
    )


def _stages(entered: dict[str, dict[str, Any]], succeeded: bool) -> list[Stage]:
    # Every call ends with its audit row, so that one does not say how far the call came.
    last = max((STAGES.index(name) for name in entered if name in STAGES[:-1]), default=-1)

    def status(place: int, name: str) -> StageStatus:
        if name not in entered:
            return "not_needed" if place < last else "not_reached"
        return "passed" if entered[name]["conclusion"] in PASSED else "stopped"

    stages = [
        Stage(status=status(place, name), **entered.get(name, {"name": name}))
        for place, name in enumerate(STAGES)
    ]
    if not succeeded and all(stage.status != "stopped" for stage in stages):
        # The answer was there, but its audit row could not be written at first.
        stages[-1].status = "stopped"
    return stages
