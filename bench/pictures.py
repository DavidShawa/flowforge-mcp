"""The recording and the four pictures in the README: python -m bench.pictures

Starts a server on an empty database, makes real tool calls for the people of the demo company, and
takes pictures of the live page in Chrome while they arrive. The picture of the load has a small
dataset of its own. Needs Google Chrome and ffmpeg, and takes about two minutes, because a recording
lasts as long as what it shows and the chart of the load has a whole minute.
"""

import argparse
import json
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread

from bench.callers import Address, Caller, Reply, callers, serving
from bench.chrome import Box, Page, chrome, find_chrome
from bench.dataset import (
    DEFAULT_CAP_GB,
    GIGABYTE,
    ROOT,
    Dataset,
    Refused,
    deleted_afterwards,
    new_dataset,
    refusals_as_exit,
)
from bench.load import mixed, seats
from bench.seed import SEED, make
from flowforge import examples
from flowforge.core.directory import UserId

DOCS = ROOT / "docs"
RECORDING = "live-page.gif"
CALLS, STEPS, CHECKS, LOAD = "calls.png", "step-by-step.png", "how-checked.png", "load.png"

# GitHub shows a README about 880 pixels wide, so every picture is of a part about that wide.
RECORDING_VIEW = (960, 690)  # the widest page that has its lists in a bar on top
RECORDING_SCALE = 1.125  # 1080 pixels wide
STILL_SCALE = 2
FRAMES_PER_SECOND = 12.5  # A GIF counts in hundredths of a second, so this is exact.
MARGIN = 14  # CSS pixels above and below what is cut out

LOAD_SCALE = 0.03
LOAD_CLIENTS = 8
LOAD_READS = 0.8
LOAD_SECONDS = 64  # The chart shows the last 60.

# Somebody forgot that the join waits for both branches, also when finance has nothing to review.
STUCK_DRAFT = {
    "key": "travel_request",
    "name": "Travel Request",
    "form_fields": [
        {"name": "destination", "type": "string"},
        {"name": "cost", "type": "number", "min": 0.01},
    ],
    "nodes": [
        {"type": "startEvent", "id": "submitted", "name": "Trip requested"},
        {"type": "parallelGateway", "id": "split", "name": "Review in parallel"},
        {
            "type": "userTask",
            "id": "manager_approval",
            "name": "Manager approval",
            "assignee": {"kind": "applicant_manager"},
        },
        {
            "type": "exclusiveGateway",
            "id": "cost_check",
            "name": "Cost above 2,000 USD?",
            "default_flow": "cheap",
        },
        {
            "type": "userTask",
            "id": "finance_review",
            "name": "Finance review",
            "assignee": {"kind": "role", "role": "finance"},
        },
        {"type": "parallelGateway", "id": "merge", "name": "Both reviews done"},
        {"type": "endEvent", "id": "booked", "name": "Trip approved"},
        {"type": "endEvent", "id": "no_review", "name": "No review needed"},
    ],
    "flows": [
        {"id": "to_split", "source": "submitted", "target": "split"},
        {"id": "to_manager", "source": "split", "target": "manager_approval"},
        {"id": "to_check", "source": "split", "target": "cost_check"},
        {
            "id": "costly",
            "source": "cost_check",
            "target": "finance_review",
            "condition": {"field": "cost", "op": "gt", "value": 2000},
        },
        {"id": "cheap", "source": "cost_check", "target": "no_review"},
        {"id": "manager_done", "source": "manager_approval", "target": "merge"},
        {"id": "finance_done", "source": "finance_review", "target": "merge"},
        {"id": "to_booked", "source": "merge", "target": "booked"},
    ],
}


def purchase_approval() -> dict[str, Any]:
    """The example without its notification, so that the diagram fits across the recording."""
    definition = examples.load_example("purchase_approval")
    gone = "notify_office"
    nodes = [node for node in definition["nodes"] if node["id"] != gone]
    flows = [
        flow | {"target": "done" if flow["target"] == gone else flow["target"]}
        for flow in definition["flows"]
        if flow["source"] != gone
    ]
    return definition | {"nodes": nodes, "flows": flows}


async def done(call: Any, expected: str = "ok") -> Reply:
    """The answer, which has to be the one that the picture is about."""
    reply: Reply = await call
    if reply.code != expected:
        raise RuntimeError(f"expected {expected}, got {reply.code}: {reply.details}")
    return reply


def task_of(started: Reply, user: str) -> str:
    """What waits for this person in the request that was just sent."""
    waiting = [task for task in started.data["tasks"] if task["status"] == "pending"]
    return next(str(task["task_id"]) for task in waiting if user in task["candidates"])


def open_page(page: Page, server: Address) -> None:
    """In English, and with the clock of nobody's machine."""
    page.ask("Emulation.setTimezoneOverride", timezoneId="UTC")
    page.ask("Page.navigate", url=server.url.removesuffix("mcp"))
    page.wait_for("document.querySelector('#language')?.textContent")
    page.evaluate(
        "document.documentElement.lang === 'en' || document.querySelector('#language').click()"
    )
    page.wait_for("document.querySelector('#connection').dataset.state === 'live'")


def film(page: Page, directory: Path, stop: threading.Event) -> list[tuple[Path, float]]:
    """One picture after the other, as fast as Chrome gives them, and how long each one stood."""
    taken: list[tuple[Path, float]] = []
    while not stop.is_set():
        at = time.monotonic()
        path = directory / f"{len(taken):05}.png"
        path.write_bytes(page.picture())
        taken.append((path, at))
    ends = [at for _, at in taken[1:]] + [time.monotonic()]
    return [(path, end - at) for (path, at), end in zip(taken, ends, strict=True)]


def write_gif(ffmpeg: str, frames: list[tuple[Path, float]], target: Path) -> None:
    listed = target.parent / "frames.txt"
    lines = [f"file '{path}'\nduration {seconds:.4f}\n" for path, seconds in frames]
    listed.write_text("".join(lines) + f"file '{frames[-1][0]}'\n", "utf-8")
    filters = (
        f"fps={FRAMES_PER_SECOND},split[a][b];"
        "[a]palettegen[colours];"
        "[b][colours]paletteuse=dither=none:diff_mode=rectangle"
    )
    source = ["-f", "concat", "-safe", "0", "-i", str(listed)]
    subprocess.run([ffmpeg, "-v", "error", "-y", *source, "-vf", filters, str(target)], check=True)


async def record(page: Page, people: Mapping[str, Caller], ffmpeg: str, target: Path) -> None:
    """Dana asks for something, may not approve it, and Maya does."""
    page.resize(*RECORDING_VIEW, RECORDING_SCALE)
    stop = threading.Event()
    with tempfile.TemporaryDirectory(prefix="flowforge-frames-") as directory:
        frames: list[tuple[Path, float]] = []

        async def filming() -> None:
            frames.extend(await anyio.to_thread.run_sync(film, page, Path(directory), stop))

        async with anyio.create_task_group() as group:
            group.start_soon(filming)
            try:
                await anyio.sleep(1.8)
                form = {
                    "item": "Oscilloscope",
                    "amount": 3200,
                    "justification": "Old one failed calibration",
                }
                started = await done(
                    people["dana"](
                        "start_process_instance", process_key="purchase_approval", form=form
                    )
                )
                await anyio.sleep(4.5)
                await done(
                    people["dana"]("approve_request", task_id=task_of(started, "maya")),
                    "NOT_ASSIGNEE",
                )
                await anyio.sleep(4.7)
                await done(
                    people["maya"](
                        "approve_request",
                        task_id=task_of(started, "maya"),
                        comment="Needed for the lab",
                    )
                )
                await anyio.sleep(8)
            finally:
                stop.set()
        gif = Path(directory, target.name)
        write_gif(ffmpeg, frames, gif)
        shutil.copyfile(gif, target)


def show(page: Page, address: str, ready: str, width: int, height: int) -> None:
    page.resize(width, height, STILL_SCALE)
    subject = address.removesuffix("/steps").removesuffix("/checks")
    page.wait_for(f"document.querySelector('.rail a[href=\"{subject}\"]')")
    page.evaluate(f"location.hash = {address!r}")
    page.wait_for(ready)
    time.sleep(2)  # until what is new has faded in and the slip has arrived


def cut(page: Page, view: str, first: str, last: str) -> bytes:
    """The whole width of a view, from the top of one element in it to the bottom of another one."""
    edges = page.evaluate(
        f"""(() => {{
          const box = (selector) => document.querySelector(selector).getBoundingClientRect();
          const {{ left, right, top }} = box({view!r});
          return JSON.stringify([left, right, top, box({first!r}).top, box({last!r}).bottom]);
        }})()"""
    )
    left, right, start, top, bottom = json.loads(edges)
    top = max(start, top - MARGIN)
    return page.picture(Box(left, top, right - left, bottom + MARGIN - top))


def picture_of_calls(page: Page, target: Path) -> None:
    show(page, "#calls", "document.querySelectorAll('#calls-list > li').length > 4", 1160, 900)
    page.evaluate("document.querySelector('#calls details.refused').open = true")
    target.write_bytes(cut(page, "#calls", "#calls-title", "#calls-list"))


async def picture_of_steps(page: Page, people: Mapping[str, Caller], target: Path) -> None:
    """Finance sends a request back, and in its second round one branch waits for the other."""
    equipment = examples.load_example("equipment_request")
    await done(people["alice"]("create_process", definition=equipment))
    await done(people["alice"]("publish_process", process_key="equipment_request"))
    form = {"equipment": "laptop", "estimated_cost": 1800}
    started = await done(
        people["dana"]("start_process_instance", process_key="equipment_request", form=form)
    )
    await done(
        people["ines"]("approve_request", task_id=task_of(started, "ines"), comment="In stock")
    )
    await done(
        people["frank"](
            "reject_request", task_id=task_of(started, "frank"), comment="When do you need it?"
        )
    )
    form |= {"needed_by": "2027-02-01"}
    await done(people["dana"]("resubmit_request", instance_id="REQ-0002", form=form))
    show(page, "#request/REQ-0002/steps", "!document.querySelector('#player').hidden", 960, 1200)
    target.write_bytes(cut(page, "#stage", ".title", "#choices ol:last-of-type"))


async def picture_of_checks(page: Page, people: Mapping[str, Caller], target: Path) -> None:
    await done(people["alice"]("create_process", definition=STUCK_DRAFT))
    show(
        page,
        "#process/travel_request/1/checks",
        "!document.querySelector('#player').hidden",
        1240,
        1250,
    )
    target.write_bytes(cut(page, "#stage", ".title", ".levels .failed"))


async def tell(page: Page, story: Dataset, ffmpeg: str, out: Path) -> None:
    users = [UserId(name) for name in ("alice", "dana", "maya", "frank", "ines")]
    with serving(story, users) as server:
        async with callers(story, server, users) as connected:
            people = {str(user): caller for user, caller in zip(users, connected, strict=True)}
            await done(people["alice"]("create_process", definition=purchase_approval()))
            await done(people["alice"]("publish_process", process_key="purchase_approval"))
            open_page(page, server)
            await record(page, people, ffmpeg, out / RECORDING)
            picture_of_calls(page, out / CALLS)
            await picture_of_steps(page, people, out / STEPS)
            await picture_of_checks(page, people, out / CHECKS)


async def picture_of_load(page: Page, dataset: Dataset, target: Path) -> None:
    team = seats(dataset.store(), LOAD_CLIENTS, SEED)
    with serving(dataset, [seat.user for seat in team]) as server:
        open_page(page, server)

        def take() -> None:
            show(page, "#load", "document.querySelector('.throughput .chart')", 1160, 1500)
            page.wait_for(
                "document.querySelectorAll('.throughput rect').length >= 59", LOAD_SECONDS
            )
            second_metric = "#load-tests .metrics > section:nth-child(2)"
            target.write_bytes(cut(page, "#load", ".minute", second_metric))

        async with anyio.create_task_group() as group:
            group.start_soon(mixed, dataset, server, team, LOAD_READS, LOAD_SECONDS, 1)
            await anyio.to_thread.run_sync(take)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.pictures", description=__doc__)
    parser.add_argument("--out", type=Path, default=DOCS, help="by default docs/")
    options = parser.parse_args()
    with refusals_as_exit():
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise Refused("ffmpeg is missing. Install it, such as with: brew install ffmpeg")
        find_chrome()
        options.out.mkdir(parents=True, exist_ok=True)
        with chrome() as page:
            with deleted_afterwards(new_dataset(None), keep=False) as story:
                anyio.run(tell, page, story, ffmpeg, options.out)
            cap = round(DEFAULT_CAP_GB * GIGABYTE)
            busy = make(None, seed=SEED, scale=LOAD_SCALE, cap=cap)
            with deleted_afterwards(busy, keep=False):
                anyio.run(picture_of_load, page, busy, options.out / LOAD)
    for name in (RECORDING, CALLS, STEPS, CHECKS, LOAD):
        path = options.out / name
        print(f"{path}: {path.stat().st_size / 1000:,.0f} kB")


if __name__ == "__main__":
    main()
