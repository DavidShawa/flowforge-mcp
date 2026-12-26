"""Start a request, or find the one that an earlier try has already started."""

from collections.abc import Mapping
from typing import Any

from pydantic import Field

from flowforge.audit_detail import AuditDetail
from flowforge.core import engine
from flowforge.core.definition import Scalar
from flowforge.core.directory import Principal
from flowforge.core.form import parse_form
from flowforge.core.state import notified_in
from flowforge.core.text import is_blank
from flowforge.store import (
    InstanceRecord,
    Tx,
    UsedKey,
    insert_instance,
    insert_key,
    insert_notifications,
    load_directory,
    lock_and_find_key,
    lock_instance,
    next_instance_id,
    published_definition,
)
from flowforge.usecases.done import Done
from flowforge.usecases.guards import invalid_argument, nothing_published, visible_process
from flowforge.views import InstanceView, instance_view

MAX_KEY_LENGTH = 200


class StartedView(InstanceView):
    is_replay: bool = Field(
        description="True when the idempotency_key was used before. Then this call created nothing."
    )
    replay_note: str | None


def start_process_instance(
    tx: Tx,
    principal: Principal,
    process_key: str,
    form: Mapping[str, Any],
    idempotency_key: str | None = None,
) -> Done[StartedView]:
    """With a key that this user has used before, the first request comes back unchanged."""
    if idempotency_key is not None and (
        replay := _replay(tx, principal, idempotency_key, process_key, form)
    ):
        return replay
    version = visible_process(tx, principal, process_key).current
    if version is None:
        raise nothing_published(process_key)
    defn = published_definition(version)
    directory = load_directory(tx)
    parsed = parse_form(version.definition.form_fields, form)
    state, events = engine.start(defn, directory, next_instance_id(tx), principal.user_id, parsed)
    insert_instance(tx, version.id, state)
    insert_notifications(tx, state.id, notified_in(events))
    if idempotency_key is not None:
        used = UsedKey(process_key, parsed, state.id)
        insert_key(tx, principal.user_id, idempotency_key, used)
    view = instance_view(tx, InstanceRecord(version, defn, state), directory)
    started = StartedView(**dict(view), is_replay=False, replay_note=None)
    detail = AuditDetail(
        form=parsed,
        process_key=view.process_key,
        version_no=view.version_no,
        events=list(events),
    )
    return Done(started, "instance", state.id, detail)


def _replay(
    tx: Tx, principal: Principal, key: str, process_key: str, form: Mapping[str, Any]
) -> Done[StartedView] | None:
    """The request that this key created, as it is now. None when the key is new."""
    if is_blank(key) or len(key) > MAX_KEY_LENGTH:
        raise invalid_argument(
            "idempotency_key",
            f"An idempotency_key needs 1 to {MAX_KEY_LENGTH} characters that are not all blank. "
            "Nothing was changed. Use a new unique text, or leave idempotency_key out.",
        )
    used = lock_and_find_key(tx, principal.user_id, key)
    if used is None:
        return None
    if used.process_key != process_key or not _same_form(used.form, form):
        difference = (
            "a different form" if used.process_key == process_key else "a different process"
        )
        message = (
            f"The idempotency_key '{key}' was already used to start {used.instance_id} on "
            f"'{used.process_key}', and this call has {difference}. Nothing was changed. If the "
            "user wants another request, call this tool again with a new key. If they want the "
            f"earlier one, call get_instance with {used.instance_id}."
        )
        raise invalid_argument("idempotency_key", message, instance_id=used.instance_id)
    # Locked, or an approval that is committed between two statements would be in one half of it.
    view = instance_view(tx, lock_instance(tx, used.instance_id), load_directory(tx))
    note = (
        f"This idempotency_key was used before, so no new request was created. This is "
        f"{used.instance_id}, which the first call created, as it is now."
    )
    detail = AuditDetail(
        process_key=view.process_key, version_no=view.version_no, events=[], is_replay=True
    )
    started = StartedView(**dict(view), is_replay=True, replay_note=note)
    return Done(started, "instance", used.instance_id, detail)


def _same_form(first: Mapping[str, Scalar], raw: Mapping[str, Any]) -> bool:
    """The raw form is not parsed, because the process may have a stricter version by now."""
    again = {name: value for name, value in raw.items() if value is not None}
    return first == again and all(  # True equals 1 in Python
        isinstance(first[name], bool) == isinstance(again[name], bool) for name in first
    )
