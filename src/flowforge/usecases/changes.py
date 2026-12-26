"""What the calls since some state of the audit log have changed, for those who follow it."""

from dataclasses import dataclass, field

from flowforge.audit_detail import read_detail
from flowforge.core.directory import UserId
from flowforge.core.state import (
    TaskApproved,
    TaskCancelled,
    TaskCreated,
    TaskId,
    TaskRejected,
    TaskTransferred,
)
from flowforge.policy import POLICY, READ_ONLY
from flowforge.store import ReadUpTo, Tx, candidates_of, newest_place, successes_after


@dataclass
class Changes:
    last: ReadUpTo | None  # what they include. None when the log is empty
    everything: bool = False  # after a reset, when nobody knows any more what changed
    requests: set[str] = field(default_factory=set)
    inboxes: set[UserId] = field(default_factory=set)
    versions: set[tuple[str, int]] = field(default_factory=set)  # process keys and numbers
    published: bool = False


def changes_after(tx: Tx, last: ReadUpTo | None) -> Changes:
    """A call and its row are committed together, so there is no row of a call that was undone."""
    entries = successes_after(tx, last, POLICY.keys() - READ_ONLY)
    changes = Changes(newest_place(tx))
    if entries is None:
        changes.everything = True
        return changes
    ended: set[TaskId] = set()
    for entry in entries:
        detail = read_detail(entry.detail)
        if entry.target_id is None or detail.is_replay:
            continue
        if entry.target_type == "process":
            if detail.version_no is not None:
                changes.versions.add((entry.target_id, detail.version_no))
            changes.published |= entry.tool == "publish_process"
            continue
        changes.requests.add(entry.target_id)
        changes.inboxes.update(map(UserId, detail.recipients))
        for event in detail.events:
            match event:
                case TaskCreated(candidates=candidates):
                    changes.inboxes |= candidates
                case TaskTransferred(actor=giver, receiver=receiver):
                    changes.inboxes |= {giver, receiver}
                case TaskApproved(task_id=id_) | TaskRejected(task_id=id_):
                    ended.add(id_)
                case TaskCancelled(task_id=id_):
                    ended.add(id_)
    # The event names only the one who decided. The others who could have lose the task too.
    changes.inboxes |= candidates_of(tx, ended)
    return changes
