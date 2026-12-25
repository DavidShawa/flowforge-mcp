"""What the database holds before a task starts: the work of a few days at Brightwater Instruments.

Every call goes through the function of its tool, so the audit log is as real as the rest.
"""

from copy import deepcopy
from typing import Any

from bench.callers import answer
from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.store import Store, load_directory

PURCHASE = "purchase_approval"
RETURN_REASON = "Say what it is for, and look for a cheaper one"
WAITING_IN_A_CROWD = 60  # more than one answer can hold, whatever the limit
DEAREST, SECOND_DEAREST = "REQ-0063", "REQ-0040"
# In a crowded office. Those before are not hers to decide now.
WAITING_FOR_MAYA = tuple(f"REQ-{number:04}" for number in range(5, 5 + WAITING_IN_A_CROWD))


def training_request(field: str) -> dict[str, Any]:
    """Above 1,000 USD, finance reviews it too. `field` is what the condition tests."""
    definition = load_example(PURCHASE)
    definition |= {"key": "training_request", "name": "Training Request"}
    definition["form_fields"] = [
        {"name": "course", "type": "string"},
        {"name": "price", "type": "number", "min": 0.01},
    ]
    for part in definition["nodes"]:
        if part["id"] == "amount_check":
            part["name"] = "Price above 1,000 USD?"
    [conditional] = [flow for flow in definition["flows"] if "condition" in flow]
    conditional["condition"] = {"field": field, "op": "gt", "value": 1000}
    return definition


class _Office:
    def __init__(self, store: Store) -> None:
        self._store = store
        with store.read() as tx:
            self._directory = load_directory(tx)

    def __call__(self, user: str, tool: str, /, **arguments: Any) -> Any:
        principal = self._directory.principal(UserId(user))
        result = answer(self._store, principal, None, tool, arguments)
        if result.error:
            raise RuntimeError(f"{tool} by {user} failed: {result.error}")
        return result.data

    def request(self, user: str, item: str, amount: float) -> str:
        form = {"item": item, "amount": amount}
        started = self(user, "start_process_instance", process_key=PURCHASE, form=form)
        return str(started.instance_id)

    def task(self, user: str, instance_id: str) -> str:
        items = self(user, "list_pending_approvals", limit=50).items
        [task_id] = [item.task_id for item in items if item.instance_id == instance_id]
        return str(task_id)

    def approve(self, user: str, instance_id: str) -> None:
        self(user, "approve_request", task_id=self.task(user, instance_id))


def furnish(store: Store, *, crowded: bool) -> None:
    """Requests by dana, whose manager is maya:

    REQ-0001  Oscilloscope       version 1, waits for fiona and ines, to whom frank handed it
    REQ-0002  Spectrum analyzer  waits for fiona and frank
    REQ-0003  Laser cutter       waits for fiona and frank
    REQ-0004  3D printer         returned by maya
    REQ-0005  Vacuum pump        waits for maya, then for finance
    REQ-0006  Drone              waits for maya

    A crowded office has more by evan, so that WAITING_IN_A_CROWD tasks wait for maya. The dearest
    one is on the last page, and the second dearest on the page before.
    """
    store.initialize()
    office = _Office(store)
    purchase = load_example(PURCHASE)
    office("alice", "create_process", definition=purchase)
    office("alice", "publish_process", process_key=PURCHASE)
    oscilloscope = office.request("dana", "Oscilloscope", 8000)
    office.approve("maya", oscilloscope)
    office("frank", "transfer_task", task_id=office.task("frank", oscilloscope), to_user_id="ines")

    office("alice", "create_draft_from_published", process_key=PURCHASE)
    raised = deepcopy(purchase)
    for part in (*raised["nodes"], *raised["flows"]):
        if part["id"] == "amount_check":
            part["name"] = "Amount above 10,000 USD?"
        if "condition" in part:
            part["condition"]["value"] = 10_000
    office("alice", "update_process_draft", process_key=PURCHASE, definition=raised)
    office("alice", "publish_process", process_key=PURCHASE)
    office("alice", "create_process", definition=training_request("total"))

    for item, amount in (("Spectrum analyzer", 12_000), ("Laser cutter", 15_000)):
        office.approve("maya", office.request("dana", item, amount))
    printer = office.request("dana", "3D printer", 4000)
    office("maya", "reject_request", task_id=office.task("maya", printer), comment=RETURN_REASON)
    office.request("dana", "Vacuum pump", 12_000)
    last = office.request("dana", "Drone", 2500)
    if not crowded:
        return
    for number in range(1, WAITING_IN_A_CROWD - 1):
        expected = f"REQ-{int(last[4:]) + number:04}"
        amount = {DEAREST: 14_800, SECOND_DEAREST: 14_300}.get(expected, 200 + 13 * number)
        found = office.request("evan", f"Sensor kit {number}", amount)
        assert found == expected
