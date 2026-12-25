"""Try a draft on past requests, beside the published version. Nothing is written."""

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from flowforge.audit_detail import AuditDetail
from flowforge.core import engine
from flowforge.core.definition import (
    MAX_TEXT_LENGTH,
    Completion,
    Scalar,
    UserTask,
    ValidatedDefinition,
)
from flowforge.core.describe import literal
from flowforge.core.directory import Directory, Principal, UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.core.form import parse_form
from flowforge.core.state import InstanceId, Notified, TaskCreated
from flowforge.store import (
    History,
    InstanceRecord,
    ProcessRecord,
    Tx,
    VersionRecord,
    find_instances,
    load_directory,
    load_histories,
    load_instances,
    published_definition,
)
from flowforge.usecases.done import Done
from flowforge.usecases.guards import check_draft, check_limit, viewer_of, visible_process

MAX_TRIED = 1000
MAX_EXAMPLES = 5
MAX_LINES = 20  # of each list of counts
REPORT_EVERY = 50  # requests

OnProgress = Callable[[int, int, str], None]  # how many are done, of how many, and in words
StepKind = Literal["approval", "notification"]


class RequestCounts(BaseModel):
    """Every request that was tried is in exactly one of the counts after `tried`."""

    tried: int
    same_path: int
    other_path: int
    only_draft_refuses: int
    only_published_refuses: int
    both_refuse: int


class StepCount(BaseModel):
    node_id: str
    name: str
    kind: StepKind
    requests: int


class RefusalCount(BaseModel):
    reason: str  # the draft gives it and the published version does not
    requests: int


class BacktestExample(BaseModel):
    instance_id: str
    applicant_id: str
    requests_like_this: int  # with the same difference, this one included
    condition_values: dict[str, Scalar]  # of the fields that a condition of either version reads
    added_steps: list[str]  # node ids, as in the two lists below
    removed_steps: list[str]
    changed_steps: list[str]
    draft_refuses: list[str]  # the reasons
    published_refuses: list[str]


class BacktestReport(BaseModel):
    process_key: str
    published_version: int
    draft_version: int
    requests: RequestCounts
    added_steps: list[StepCount]
    removed_steps: list[StepCount]
    changed_steps: list[StepCount]
    draft_refusals: list[RefusalCount]
    examples: list[BacktestExample]
    note: str | None


@dataclass(frozen=True)
class _Step:
    people: frozenset[UserId]
    completion: Completion | None  # None for a notification


_Problem = tuple[str, ...]  # the same in both versions, also when a step has another name


@dataclass(frozen=True)
class _Walk:
    """What one version does with one form: the steps by node id, or why it refuses."""

    steps: Mapping[str, _Step]
    refusals: Mapping[_Problem, str] = field(default_factory=dict)  # in words


@dataclass(frozen=True)
class _Difference:
    """What the draft does otherwise. Requests with equal ones are counted together."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    draft_refuses: tuple[str, ...] = ()
    published_refuses: tuple[str, ...] = ()
    new_refusals: tuple[str, ...] = ()  # those of draft_refuses that the draft alone gives

    @property
    def is_shown(self) -> bool:
        """Whether an admin has to know it before publishing the draft."""
        return bool(self.new_refusals) or self.outcome not in ("same_path", "both_refuse")

    @property
    def outcome(self) -> str:
        """The name of its count in RequestCounts."""
        match bool(self.draft_refuses), bool(self.published_refuses):
            case True, True:
                return "both_refuse"
            case True, False:
                return "only_draft_refuses"
            case False, True:
                return "only_published_refuses"
        return "same_path" if self == _Difference() else "other_path"


def backtest_draft(
    tx: Tx,
    principal: Principal,
    process_key: str,
    limit: int = 200,
    on_progress: OnProgress | None = None,
) -> Done[BacktestReport]:
    """Starts each request again on both versions with its first form, as if everyone approves.

    `on_progress` may raise to stop the work.
    """
    check_limit(limit, MAX_TRIED)
    published, draft = _versions(visible_process(tx, principal, process_key))
    directory = load_directory(tx)
    before, after = published_definition(published), check_draft(draft, directory)
    ids, total = find_instances(
        tx,
        principal.user_id,
        viewer_of(principal),
        status=None,
        process_key=process_key,
        involvement=None,
        text="",
        limit=limit,
    )
    if not ids:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Nobody has started a request on '{process_key}' yet, so there is no past request to "
            "try the draft on. To try it on a form that you make up, call simulate_request with "
            'version "draft".',
        )

    records = load_instances(tx, ids)
    forms, unknown = _first_forms(tx, records)
    counts: Counter[_Difference] = Counter()
    newest: dict[_Difference, InstanceRecord] = {}
    for done, record in enumerate(records, 1):
        form, applicant = forms[record.state.id], record.state.applicant
        difference = _compare(
            _walk(before, directory, applicant, form), _walk(after, directory, applicant, form)
        )
        counts[difference] += 1
        newest.setdefault(difference, record)
        if on_progress and (done % REPORT_EVERY == 0 or done == len(records)):
            on_progress(done, len(records), f"Tried {done} of {len(records)} past requests")

    outcomes: Counter[str] = Counter()
    added, removed, changed, refusals = (Counter[str]() for _ in range(4))
    for difference, requests in counts.items():
        outcomes[difference.outcome] += requests
        for counter, found in (
            (added, difference.added),
            (removed, difference.removed),
            (changed, difference.changed),
            (refusals, difference.new_refusals),
        ):
            counter.update(dict.fromkeys(found, requests))
    view = BacktestReport(
        process_key=process_key,
        published_version=published.version_no,
        draft_version=draft.version_no,
        requests=RequestCounts(tried=len(records), **{name: outcomes[name] for name in _OUTCOMES}),
        added_steps=_step_counts(after, added),
        removed_steps=_step_counts(before, removed),
        changed_steps=_step_counts(after, changed),
        draft_refusals=[
            RefusalCount(reason=reason, requests=requests)
            for reason, requests in refusals.most_common(MAX_LINES)
        ],
        examples=[
            _example(newest[difference], forms, difference, requests, (before, after))
            for difference, requests in counts.most_common()
            if difference.is_shown
        ][:MAX_EXAMPLES],
        note=_note(limit, total, unknown, cut=max(map(len, (added, removed, changed, refusals)))),
    )
    detail = AuditDetail(
        version_no=draft.version_no, version_status="draft", backtest=view.requests.model_dump()
    )
    return Done(view, "process", process_key, detail)


_OUTCOMES = [name for name in RequestCounts.model_fields if name != "tried"]


def _versions(process: ProcessRecord) -> tuple[VersionRecord, VersionRecord]:
    if process.current is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{process.key}' was never published, so it has no past requests and no "
            "version to compare its draft with. To try the draft on a form that you make up, call "
            'simulate_request with version "draft".',
        )
    if process.draft is None:
        raise DomainError(
            ErrorCode.INVALID_STATE,
            f"Process '{process.key}' has no draft to try. Call create_draft_from_published, make "
            "the change with update_process_draft, then call this tool again.",
        )
    return process.current, process.draft


def _first_forms(
    tx: Tx, records: Sequence[InstanceRecord]
) -> tuple[Mapping[InstanceId, Mapping[str, Scalar]], int]:
    """The form that each request started with, and for how many only the corrected one is known.

    A request in its first round still has it. Only for the others does the log have to be read.
    """
    forms = {record.state.id: record.state.form for record in records}
    corrected = [record.state.id for record in records if record.state.round > 1]
    unknown = 0
    for id_, history in load_histories(tx, corrected).items():
        if isinstance(history, History) and history.form is not None:
            forms[id_] = history.form
        else:
            unknown += 1
    return forms, unknown


def _walk(
    defn: ValidatedDefinition, directory: Directory, applicant: UserId, form: Mapping[str, Scalar]
) -> _Walk:
    """A value for a field that this version does not have is left out, because nobody could have
    sent it."""
    fields = defn.definition.form_fields
    known = {field.name for field in fields}
    try:
        parsed = parse_form(fields, {name: form[name] for name in form if name in known})
        state, events = engine.start(defn, directory, InstanceId("backtest"), applicant, parsed)
        events += engine.rest_of_path(defn, directory, state)
    except DomainError as error:
        return _Walk({}, _reasons(defn, error))
    steps: dict[str, _Step] = {}
    for event in events:
        match event:
            case TaskCreated(node_id=node_id, candidates=people) | Notified(node_id, people):
                node = defn.nodes[node_id]
                completion = node.completion if isinstance(node, UserTask) else None
                if node_id in steps:  # one task for each person who has to approve
                    people |= steps[node_id].people
                steps[node_id] = _Step(people, completion)
    return _Walk(steps)


def _reasons(defn: ValidatedDefinition, error: DomainError) -> Mapping[_Problem, str]:
    details = error.details or {}
    if error.code == ErrorCode.NO_ASSIGNEE:
        node = defn.nodes[details["node_id"]]
        return {(node.id,): f"Nobody other than the applicant can approve {literal(node.name)}."}
    return {
        (i["path"], i["message"]): f"Field {literal(i['path'])}: {i['message']}"
        for i in details["issues"]
    }


def _compare(published: _Walk, draft: _Walk) -> _Difference:
    if published.refusals or draft.refusals:
        return _Difference(
            draft_refuses=tuple(draft.refusals.values()),
            published_refuses=tuple(published.refusals.values()),
            new_refusals=tuple(
                reason
                for problem, reason in draft.refusals.items()
                if problem not in published.refusals
            ),
        )
    before, after = published.steps, draft.steps
    return _Difference(
        added=tuple(sorted(after.keys() - before.keys())),
        removed=tuple(sorted(before.keys() - after.keys())),
        changed=tuple(sorted(id_ for id_ in before.keys() & after if before[id_] != after[id_])),
    )


def _step_counts(defn: ValidatedDefinition, counts: Counter[str]) -> list[StepCount]:
    return [
        StepCount(
            node_id=node_id,
            name=defn.nodes[node_id].name,
            kind="approval" if isinstance(defn.nodes[node_id], UserTask) else "notification",
            requests=requests,
        )
        for node_id, requests in counts.most_common(MAX_LINES)
    ]


def _example(
    record: InstanceRecord,
    forms: Mapping[InstanceId, Mapping[str, Scalar]],
    difference: _Difference,
    requests: int,
    versions: Iterable[ValidatedDefinition],
) -> BacktestExample:
    form = forms[record.state.id]
    read = {flow.condition.field for d in versions for flow in d.definition.flows if flow.condition}
    return BacktestExample(
        instance_id=record.state.id,
        applicant_id=record.state.applicant,
        requests_like_this=requests,
        condition_values={name: _short(form[name]) for name in form if name in read},
        added_steps=list(difference.added),
        removed_steps=list(difference.removed),
        changed_steps=list(difference.changed),
        draft_refuses=list(difference.draft_refuses),
        published_refuses=list(difference.published_refuses),
    )


def _short(value: Scalar) -> Scalar:
    if isinstance(value, str) and len(value) > MAX_TEXT_LENGTH:
        return value[:MAX_TEXT_LENGTH] + "..."
    return value


def _note(limit: int, total: int, unknown: int, cut: int) -> str | None:
    notes = []
    if total > limit:
        more = (
            f" To try more, raise limit, which can be up to {MAX_TRIED}."
            if limit < MAX_TRIED
            else " That is the most that one call tries, so the older ones cannot be tried."
        )
        notes.append(f"Only the newest {limit} of {total} past requests were tried." + more)
    if unknown:
        notes.append(
            f"{unknown} of the requests were corrected after a rejection, and the audit log does "
            "not have their first form. They were tried with the corrected one."
        )
    if cut > MAX_LINES:
        notes.append(f"A list of steps or refusals has only its {MAX_LINES} most frequent entries.")
    return " ".join(notes) or None
