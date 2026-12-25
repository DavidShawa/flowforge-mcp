"""What a run came to, as JSON and as a short table."""

from collections.abc import Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from evals.runner import Result


def as_json(
    results: Sequence[Result],
    *,
    model: str | None,
    effort: str | None,
    script: str | None,
    given_up: str | None,
) -> dict[str, Any]:
    """`model` is None when a script stood in for one. `given_up` says why tasks are missing."""
    return {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "model": model,
        "effort": effort,
        "script": script,
        "given_up": given_up,
        "tasks": [{"passed": result.passed} | asdict(result) for result in results],
        "totals": {
            "tasks": len(results),
            "passed": sum(result.passed for result in results),
            **{
                name: sum(getattr(result, name) for result in results)
                for name in ("calls", "bytes_read", "turns", "input_tokens", "output_tokens")
            },
        },
    }


def as_table(results: Sequence[Result]) -> str:
    rows = [("task", "result", "calls", "bytes read")]
    rows += [
        (
            result.task,
            f"FAILED {', '.join(result.failed)}" if result.failed else "passed",
            f"{result.calls}",
            f"{result.bytes_read:,}",
        )
        for result in results
    ]
    rows.append(
        (
            "total",
            f"{sum(result.passed for result in results)} of {len(results)} passed",
            f"{sum(result.calls for result in results)}",
            f"{sum(result.bytes_read for result in results):,}",
        )
    )
    first, second, third, fourth = (
        max(len(cell) for cell in column) for column in zip(*rows, strict=True)
    )
    lines = [f"{a:{first}}  {b:{second}}  {c:>{third}}  {d:>{fourth}}" for a, b, c, d in rows]
    reasons = [
        f"{result.task}, {check}: {wrong}"
        for result in results
        for check, wrong in result.failed.items()
    ]
    return "\n".join([*lines, *(["", *reasons] if reasons else [])])
