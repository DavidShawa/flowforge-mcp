"""Makes a dataset: python -m bench.seed --scale 0.01 --keep

Every request is moved by the engine of the product, `core.engine`, one command at a time, and every
audit row is built by `calls.audit_entry` from the events that the engine returned. Only the way
into the tables is another one: the rows of a request are written once, in their final state and in
batches, while a tool call writes them again at every step. tests/test_bench.py replays the calls of
a small dataset through the real tools and compares every table.
"""

import argparse
import heapq
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from random import Random
from typing import Any, Literal

from sqlalchemy import Table, insert, select

from bench.callers import answer
from bench.company import (
    EMPLOYEES,
    PROCESSES,
    REMARKS,
    WHY_REJECTED,
    applicants,
    company,
)
from bench.dataset import (
    DEFAULT_CAP_GB,
    GIGABYTE,
    Dataset,
    Manifest,
    check_projection,
    checkpoint,
    deleted_afterwards,
    gigabytes,
    new_dataset,
    refusals_as_exit,
    size_on_disk,
)
from flowforge.audit_detail import AuditDetail, Change
from flowforge.calls import audit_entry
from flowforge.core import engine
from flowforge.core.directory import Directory, UserId
from flowforge.core.errors import DomainError
from flowforge.core.form import parse_form
from flowforge.core.state import (
    Approve,
    Command,
    Event,
    InstanceId,
    InstanceState,
    Notified,
    Reject,
    Resubmit,
    Task,
    Transfer,
    notified_in,
)
from flowforge.examples import load_example
from flowforge.store import (
    InstanceRecord,
    TargetType,
    Tx,
    VersionRecord,
    load_directory,
    load_process,
    published_definition,
)
from flowforge.store.schema import (
    audit_log,
    departments,
    idempotency_keys,
    instance_routes,
    instance_texts,
    instances,
    notifications,
    reminder_recipients,
    reminders,
    task_candidates,
    task_handovers,
    tasks,
    tokens,
    users,
)
from flowforge.store.texts import folded_text
from flowforge.usecases import Done

SEED = 20261224
REQUESTS = 100_000
AUDIT_ROWS = 1_000_000
SAMPLE = 0.01
BATCH = 500  # requests in one transaction, which bounds the write-ahead log
FIRST_DAY = datetime(2025, 1, 6, 8, tzinfo=UTC)
SPAN = timedelta(days=700)
ADMIN = UserId("alice")

Goal = Literal["completed", "running", "returned"]
RECENT = 0.10  # Only the newest requests are still open.
RECENT_GOALS: Mapping[Goal, int] = {"completed": 40, "running": 40, "returned": 20}


@dataclass(frozen=True)
class Call:
    """One tool call of the past, and what it left behind besides the state of the request."""

    at: datetime
    actor: UserId
    tool: str
    arguments: Mapping[str, Any]
    answer: Done[Any] | DomainError
    instance_id: InstanceId | None = None
    notified: tuple[Notified, ...] = ()
    reminded: tuple[Task, ...] = ()


@dataclass
class Story:
    """One request from its start to where it stands now."""

    record: InstanceRecord
    rng: Random
    directory: Directory
    at: datetime
    key: str | None
    first_form: Mapping[str, Any]
    calls: list[Call] = field(default_factory=list)

    @property
    def state(self) -> InstanceState:
        return self.record.state

    def later(self, hours: float) -> None:
        self.at += timedelta(seconds=1 + int(self.rng.expovariate(1 / (hours * 3600))))

    def note(
        self, actor: UserId, tool: str, answer: Done[Any] | DomainError, **arguments: Any
    ) -> None:
        self.calls.append(Call(self.at, actor, tool, arguments, answer, self.state.id))

    def looks(self, actor: UserId, tool: str) -> None:
        """A look-up of this request, which leaves only an audit row."""
        detail = AuditDetail(filters={}) if tool == "get_audit_log" else AuditDetail()
        self.note(actor, tool, self.done(detail), instance_id=self.state.id)

    def done(self, detail: AuditDetail) -> Done[Any]:
        target: TargetType = "instance"
        return Done(None, target, self.state.id, detail)

    def detail(self, events: tuple[Event, ...], **more: Any) -> AuditDetail:
        version = self.record.version
        return AuditDetail(
            process_key=version.process_key,
            version_no=version.version_no,
            events=list(events),
            **more,
        )

    def moves(self, tool: str, command: Command, *, unless_completed: bool = False) -> bool:
        """Whether the command was carried out."""
        after, events = engine.apply(self.record.defn, self.directory, self.state, command)
        if unless_completed and after.status == "completed":
            return False
        arguments: dict[str, Any]
        if isinstance(command, Resubmit):
            before = self.state.form
            changes = {
                name: Change(before=before.get(name), after=command.form.get(name))
                for name in dict.fromkeys([*before, *command.form])
                if before.get(name) != command.form.get(name)
            }
            arguments = {"instance_id": self.state.id, "form": dict(command.form)}
            detail = self.detail(events, changes=changes)
        else:
            arguments = {"task_id": command.task_id, "comment": command.comment}
            if isinstance(command, Transfer):
                arguments["to_user_id"] = command.receiver
            detail = self.detail(events, task_id=command.task_id, comment=command.comment)
        self.calls.append(
            Call(
                self.at,
                command.actor,
                tool,
                arguments,
                self.done(detail),
                self.state.id,
                notified=tuple(notified_in(events)),
            )
        )
        self.record = replace(self.record, state=after)
        return True


def tell(story: Story, goal: Goal) -> None:
    """Move the request until it stands where it should."""
    rng, applicant = story.rng, story.state.applicant
    form_of = PROCESSES[story.record.version.process_key][1]
    fields = story.record.version.definition.form_fields
    while story.state.status != "completed":
        state = story.state
        story.later(hours=15)
        if state.status == "returned":
            story.looks(applicant, "get_instance")
            if goal == "returned" and rng.random() < 0.7:
                return
            story.later(hours=2)
            story.moves("resubmit_request", Resubmit(applicant, parse_form(fields, form_of(rng))))
            continue

        pending = [task for task in state.tasks if task.status == "pending"]
        if goal == "running" and rng.random() < 0.4:
            return
        if rng.random() < 0.10:
            remind(story, pending)
            story.later(hours=4)
        task = rng.choice(pending)
        actor = rng.choice(sorted(task.candidates))
        if rng.random() < 0.02:
            refuse(story, task)
            story.later(hours=1)
        story.calls.append(Call(story.at, actor, "list_pending_approvals", {}, Done(None)))
        story.later(hours=0.1)
        if rng.random() < 0.3:
            detail = AuditDetail(task_id=task.id)
            story.note(actor, "get_comment_context", story.done(detail), task_id=task.id)
            story.later(hours=0.1)
        if rng.random() < 0.06 and (receiver := free_colleague(story, task)):
            note = rng.choice([None, "Please take this one, I am away."])
            story.moves("transfer_task", Transfer(task.id, actor, receiver, note))
            continue
        reject = Reject(task.id, actor, rng.choice(WHY_REJECTED))
        if state.round < 4 and rng.random() < (0.4 if goal == "returned" else 0.06):
            story.moves("reject_request", reject)
            continue
        approve = Approve(task.id, actor, rng.choice([None, *REMARKS]))
        if story.moves("approve_request", approve, unless_completed=goal != "completed"):
            continue
        if goal == "running":
            return
        story.moves("reject_request", reject)


def remind(story: Story, pending: list[Task]) -> None:
    version = story.record.version
    detail = AuditDetail(
        process_key=version.process_key,
        version_no=version.version_no,
        recipients=sorted({user for task in pending for user in task.candidates}),
    )
    arguments = {"instance_id": story.state.id}
    call = Call(
        story.at, story.state.applicant, "remind_approvers", arguments, story.done(detail),
        story.state.id, reminded=tuple(pending),
    )  # fmt: skip
    story.calls.append(call)


def refuse(story: Story, task: Task) -> None:
    """The applicant tries to approve their own request."""
    applicant = story.state.applicant
    try:
        engine.apply(story.record.defn, story.directory, story.state, Approve(task.id, applicant))
    except DomainError as error:
        story.note(applicant, "approve_request", error, task_id=task.id)


def free_colleague(story: Story, task: Task) -> UserId | None:
    """Someone who can take the task over, or nobody when the first pick cannot."""
    receiver = story.rng.choice([UserId("marcus"), UserId("maya"), UserId("evan")])
    at_this_step = engine.standing_tasks(story.state, task.node_id)
    holders = {user for other in at_this_step for user in other.candidates}
    return None if receiver in holders | {story.state.applicant} else receiver


def stories(
    directory: Directory,
    versions: Mapping[str, VersionRecord | None],
    rng: Random,
    requests: int,
    audit_rows: int,
    written: int,
) -> Iterator[Story]:
    """In the order in which they started. Look-ups fill the audit log up to its size."""
    people = applicants(directory)
    weights = [weight for weight, _ in PROCESSES.values()]
    for number in range(1, requests + 1):
        [key] = rng.choices(list(PROCESSES), weights)
        version = versions[key]
        assert version is not None
        goal: Goal = "completed"
        if number > requests * (1 - RECENT):
            [goal] = rng.choices(list(RECENT_GOALS), list(RECENT_GOALS.values()))
        applicant = rng.choice(people)
        raw = PROCESSES[key][1](rng)
        form = parse_form(version.definition.form_fields, raw)
        defn = published_definition(version)
        id_ = InstanceId(f"REQ-{number:04d}")
        state, events = engine.start(defn, directory, id_, applicant, form)
        story = Story(
            InstanceRecord(version, defn, state),
            rng,
            directory,
            at=FIRST_DAY + SPAN * number / requests,
            key=f"start-{number}" if rng.random() < 0.5 else None,
            first_form=form,
        )
        started = Call(
            story.at,
            applicant,
            "start_process_instance",
            {"process_key": key, "form": raw, "idempotency_key": story.key},
            story.done(story.detail(events, form=form)),
            id_,
            notified=tuple(notified_in(events)),
        )
        story.calls.append(started)
        first = story.at
        tell(story, goal)
        written += len(story.calls)
        last = max(story.at, first + timedelta(days=1))
        while written < round(audit_rows * number / requests):
            story.at = first + timedelta(
                seconds=rng.randint(1, int((last - first).total_seconds()))
            )
            tool = rng.choice(["get_instance", "get_instance", "get_instance", "get_audit_log"])
            story.looks(ADMIN if rng.random() < 0.1 else applicant, tool)
            written += 1
        yield story


# --- Into the tables ---


class Rows:
    """Rows of one transaction. The order of the tables satisfies the foreign keys."""

    ORDER = (
        instances, instance_texts, instance_routes, tokens, tasks, task_candidates, task_handovers,
        idempotency_keys, notifications, reminders, reminder_recipients, audit_log,
    )  # fmt: skip

    def __init__(self) -> None:
        self._rows: dict[Table, list[dict[str, Any]]] = {table: [] for table in self.ORDER}

    def add(self, table: Table, **values: Any) -> None:
        self._rows[table].append(values)

    def write(self, tx: Tx) -> None:
        for table, rows in self._rows.items():
            if rows:
                tx.execute(insert(table), rows)
                rows.clear()


def add_state(rows: Rows, story: Story) -> None:
    state = story.state
    rows.add(
        instances,
        id=state.id,
        version_id=story.record.version.id,
        applicant_id=state.applicant,
        status=state.status,
        form=dict(state.form),
        round=state.round,
        next_seq=state.next_seq,
    )
    rows.add(instance_texts, instance_id=state.id, folded=folded_text(state.id, state.form))
    if state.path_from_round > 1:
        rows.add(instance_routes, instance_id=state.id, path_from_round=state.path_from_round)
    for position, token in enumerate(state.tokens):
        rows.add(tokens, **asdict(token), instance_id=state.id, position=position)
    for position, task in enumerate(state.tasks):
        values = asdict(task)
        del values["candidates"], values["handovers"]
        rows.add(tasks, **values, instance_id=state.id, position=position)
        for user_id in sorted(task.candidates):
            rows.add(task_candidates, task_id=task.id, user_id=user_id)
        for number, handover in enumerate(task.handovers):
            rows.add(task_handovers, **asdict(handover), task_id=task.id, position=number)
    if story.key is not None:
        rows.add(
            idempotency_keys,
            user_id=state.applicant,
            key=story.key,
            process_key=story.record.version.process_key,
            form=story.first_form,
            instance_id=state.id,
        )


def add_call(rows: Rows, call: Call, directory: Directory, reminder_ids: Iterator[int]) -> None:
    for event in call.notified:
        for recipient in sorted(event.recipients):
            rows.add(
                notifications,
                instance_id=call.instance_id,
                node_id=event.node_id,
                recipient_id=recipient,
            )
    if call.reminded:
        id_ = next(reminder_ids)
        rows.add(reminders, id=id_, instance_id=call.instance_id, at=call.at)
        for task in call.reminded:
            for user_id in sorted(task.candidates):
                rows.add(reminder_recipients, reminder_id=id_, task_id=task.id, user_id=user_id)
    principal = directory.principal(call.actor)
    entry = audit_entry(call.at, principal, call.tool, call.arguments, call.answer)
    rows.add(audit_log, **{column: getattr(entry, column) for column in AUDIT_COLUMNS})


AUDIT_COLUMNS = [column.name for column in audit_log.c if column.name != "id"]


def add_company(tx: Tx, rng: Random) -> None:
    directory = company(rng)
    known = set(tx.scalars(select(departments.c.id)))
    more = [asdict(d) for id_, d in directory.departments.items() if id_ not in known]
    tx.execute(insert(departments), more)
    known = set(tx.scalars(select(users.c.id)))
    tx.execute(
        insert(users),
        [
            asdict(user) | {"roles": sorted(user.roles)}
            for id_, user in directory.users.items()
            if id_ not in known
        ],
    )


def found(dataset: Dataset, seed: int) -> int:
    """The tables, the company and its processes. Returns how many audit rows that made."""
    store = dataset.store()
    store.initialize()
    with store.write() as tx:
        add_company(tx, Random(seed))
        admin = load_directory(tx).principal(ADMIN)
    for number, key in enumerate(PROCESSES):
        at = FIRST_DAY - timedelta(days=1) + timedelta(minutes=number)
        for tool, arguments in (
            ("create_process", {"definition": load_example(key)}),
            ("publish_process", {"process_key": key}),
        ):
            result = answer(store, admin, at, tool, arguments)
            assert result.ok, result.error
    return 2 * len(PROCESSES)


def fill(
    dataset: Dataset,
    seed: int,
    requests: int,
    audit_rows: int,
    calls: list[Call] | None = None,
) -> dict[str, int]:
    """Write the requests and return how many have each status. `calls` collects every call made."""
    rng = Random(seed)
    written = found(dataset, seed)
    statuses: Counter[str] = Counter()
    # The log has one order for all requests, and the calls on them overlap in time.
    waiting: list[tuple[datetime, int, Call]] = []
    places, reminder_ids = count(), count(1)
    rows = Rows()
    store = dataset.store()
    with store.read() as tx:
        # Not kept open, because a reader would stop SQLite from emptying the write-ahead log.
        directory = load_directory(tx)
        versions = {key: load_process(tx, key).current for key in PROCESSES}

    def write_calls(before: datetime | None) -> None:
        while waiting and (before is None or waiting[0][0] < before):
            call = heapq.heappop(waiting)[2]
            add_call(rows, call, directory, reminder_ids)
            if calls is not None:
                calls.append(call)

    told = stories(directory, versions, rng, requests, audit_rows, written)
    for number, story in enumerate(told, 1):
        write_calls(before=story.calls[0].at)
        for call in story.calls:
            heapq.heappush(waiting, (call.at, next(places), call))
        add_state(rows, story)
        statuses[story.state.status] += 1
        if number % BATCH == 0:
            with store.write() as tx:
                rows.write(tx)
    write_calls(before=None)
    with store.write() as tx:
        rows.write(tx)
    return dict(statuses)


def project(parent: Path, seed: int, requests: int, audit_rows: int) -> int:
    """Bytes on disk of the full dataset, from a sample of 1% beside it that is deleted again."""
    share = max(round(requests * SAMPLE), 1) / requests
    with tempfile.TemporaryDirectory(prefix="flowforge-bench-sample-", dir=parent) as directory:
        empty, sample = Dataset(Path(directory, "empty")), Dataset(Path(directory, "sample"))
        for dataset in (empty, sample):
            dataset.directory.mkdir()
        found(empty, seed)
        fill(sample, seed, round(requests * share), round(audit_rows * share))
        # The log only grows with the size of a transaction, and no transaction is above a batch.
        _, log = size_on_disk(sample.database)
        log = round(log * min(BATCH, requests) / min(BATCH, round(requests * share)))
        for dataset in (empty, sample):
            checkpoint(dataset.database)
        fixed, filled = size_on_disk(empty.database)[0], size_on_disk(sample.database)[0]
        return fixed + round((filled - fixed) / share) + log


def make(directory: Path | None, *, seed: int, scale: float, cap: int) -> Dataset:
    """Raises Refused before the full dataset is started when it would take too much space."""
    requests, audit_rows = max(round(REQUESTS * scale), 1), round(AUDIT_ROWS * scale)
    dataset = new_dataset(directory)
    try:
        projected = project(dataset.directory, seed, requests, audit_rows)
        free = shutil.disk_usage(dataset.directory).free
        say(
            f"Projected from a sample of {SAMPLE:.0%}: {gigabytes(projected)} for "
            f"{requests:,} requests and {audit_rows:,} audit rows. The cap is {gigabytes(cap)}, "
            f"and {gigabytes(free)} are free."
        )
        check_projection(projected, free, cap)
        began = time.monotonic()
        statuses = fill(dataset, seed, requests, audit_rows)
        seconds = time.monotonic() - began
        checkpoint(dataset.database)
        with dataset.store().read() as tx:
            rows = tx.scalars(select(audit_log.c.id).order_by(audit_log.c.id.desc())).first() or 0
        size = sum(size_on_disk(dataset.database))
        dataset.write_manifest(
            Manifest(
                seed, scale, EMPLOYEES, requests, rows, statuses, size, projected, round(seconds, 1)
            )
        )
    except BaseException:
        shutil.rmtree(dataset.directory)
        raise
    say(f"Seeded {dataset.directory} in {seconds:.0f} s: {gigabytes(size)}, {statuses}.")
    return dataset


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def add_seed_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument(
        "--scale",
        type=float,
        default=1.0,
        help="share of the full size, which is 100,000 requests and 1,000,000 audit rows",
    )
    parser.add_argument(
        "--max-gb",
        type=float,
        default=DEFAULT_CAP_GB,
        help="refuse a dataset that is projected to be bigger, by default %(default)s",
    )
    parser.add_argument("--keep", action="store_true", help="do not delete the dataset at the end")


def make_from(options: argparse.Namespace, directory: Path | None) -> Dataset:
    return make(
        directory,
        seed=options.seed,
        scale=options.scale,
        cap=round(options.max_gb * GIGABYTE),
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m bench.seed", description=__doc__)
    parser.add_argument("--dir", type=Path, help="a new directory, by default in the temp one")
    add_seed_options(parser)
    options = parser.parse_args()
    with refusals_as_exit():
        with deleted_afterwards(make_from(options, options.dir), options.keep) as dataset:
            print((dataset.directory / "bench-dataset.json").read_text(), end="")


if __name__ == "__main__":
    main()
