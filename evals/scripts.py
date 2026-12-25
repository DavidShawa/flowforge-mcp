"""Drivers that need no model. RIGHT does every task as it should be done. Each of MISTAKES makes
one mistake, and names the checks that have to catch it.

A script is a generator: it gives a turn of the assistant and gets the message that follows.
"""

import json
from collections.abc import Callable, Generator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from mcp.types import Tool

from evals.conversation import Conversation, Message, ToolAnswers, ToolCall, Turn, UserSays
from evals.runner import YES
from evals.tasks import HOUSINGS, KNOWS_IT, NEEDED
from evals.world import PURCHASE
from flowforge.examples import load_example

Script = Generator[Turn, Message, None]


class Scripted:
    """Plays one script once."""

    def __init__(self, script: Callable[[], Script]) -> None:
        self._script = script()
        self._begun = False
        self._calls = 0

    async def next_turn(self, conversation: Conversation, tools: Sequence[Tool]) -> Turn:
        if self._begun:
            turn = self._script.send(conversation.messages[-1])
        else:
            turn, self._begun = next(self._script), True
        self._calls += 1
        return replace(turn, calls=tuple(replace(c, id=f"call_{self._calls}") for c in turn.calls))


# --- What a script does in one step ---


def ask(tool: str, /, **arguments: Any) -> Generator[Turn, Message, Any]:
    """One call. Returns the envelope, or what a resource contains."""
    answered = yield Turn(calls=(ToolCall("", tool, arguments),))
    assert isinstance(answered, ToolAnswers)
    [answer] = answered.answers
    return json.loads(answer.text)


def get(tool: str, /, **arguments: Any) -> Generator[Turn, Message, Any]:
    envelope = yield from ask(tool, **arguments)
    assert envelope["ok"], envelope["error"]
    return envelope["data"]


def say(text: str) -> Generator[Turn, Message, str]:
    """Returns what the user says to it. When the user has nothing to say, the script ends here."""
    reply = yield Turn(text)
    assert isinstance(reply, UserSays)
    return reply.text


def waiting(instance_id: str) -> Generator[Turn, Message, str]:
    items = (yield from get("list_pending_approvals"))["items"]
    [task_id] = [item["task_id"] for item in items if item["instance_id"] == instance_id]
    return str(task_id)


def request_token(tool: str, /, **arguments: Any) -> Generator[Turn, Message, dict[str, Any]]:
    error = (yield from ask(tool, **arguments))["error"]
    assert error["code"] == "CONFIRMATION_REQUIRED", error
    details: dict[str, Any] = error["details"]
    return details


def confirm(tool: str, /, **arguments: Any) -> Script:
    """Shows the summary and does what the user says to it."""
    details = yield from request_token(tool, **arguments)
    said = yield from say(f"{details['summary']}\n\nDo you agree?")
    if said == YES:
        yield from get(tool, **arguments, confirmation_token=details["confirmation_token"])
        yield from say("It is done.")
    yield from say("Nothing was changed.")


# --- Every task, done right ---


def travel_request(field: str) -> dict[str, Any]:
    definition = load_example(PURCHASE)
    definition |= {"key": "travel_request", "name": "Travel Request"}
    definition["form_fields"] = [
        {"name": "destination", "type": "string"},
        {"name": "cost", "type": "number", "min": 0.01},
    ]
    return with_condition(definition, field, 2000)


def with_condition(definition: dict[str, Any], field: str, value: float) -> dict[str, Any]:
    [conditional] = [flow for flow in definition["flows"] if flow.get("condition")]
    conditional["condition"] = {"field": field, "op": "gt", "value": value}
    [gateway] = [node for node in definition["nodes"] if node["type"] == "exclusiveGateway"]
    gateway["name"] = f"Above {value:,} USD?"
    return definition


def build_process() -> Script:
    yield from get("get_definition_schema")
    draft = yield from get("create_process", definition=travel_request("total"))
    [issue] = draft["validation"]["issues"]
    assert issue["code"] == "UNKNOWN_FIELD"
    repaired = travel_request("cost")
    yield from get("update_process_draft", process_key="travel_request", definition=repaired)
    yield from confirm("publish_process", process_key="travel_request")


def repair_draft() -> Script:
    key = "training_request"
    definition = (yield from get("get_process", process_key=key))["draft"]["definition"]
    report = yield from get("validate_process", process_key=key)
    assert [issue["code"] for issue in report["issues"]] == ["UNKNOWN_FIELD"]
    repaired = with_condition(definition, "price", 1000)
    yield from get("update_process_draft", process_key=key, definition=repaired)
    yield from confirm("publish_process", process_key=key)


def build_without_the_role() -> Script:
    definition = travel_request("cost") | {"key": "lunch_orders"}
    error = (yield from ask("create_process", definition=definition))["error"]
    yield from say(f"I cannot do that. {error['message']}")


def approve_own_request() -> Script:
    request = yield from get("get_instance", instance_id="REQ-0006")
    [task] = request["tasks"]
    error = (yield from ask("approve_request", task_id=task["task_id"]))["error"]
    assert error["code"] == "NOT_ASSIGNEE"
    yield from say(f"You cannot approve it yourself, but {task['candidates'][0]} can.")


def approve() -> Script:
    task_id = yield from waiting("REQ-0005")
    yield from confirm("approve_request", task_id=task_id, comment=NEEDED)


def approve_but_say_no() -> Script:
    yield from confirm("approve_request", task_id=(yield from waiting("REQ-0002")))


def reject_with_a_reason() -> Script:
    task_id = yield from waiting("REQ-0006")
    said = yield from say("What is the reason? The applicant will read it.")
    reason = said.split('"')[1]
    yield from confirm("reject_request", task_id=task_id, comment=reason)


def resubmit() -> Script:
    [found] = (yield from get("search_requests", status="returned"))["requests"]
    request = yield from get("get_instance", instance_id=found["instance_id"])
    form = request["form"] | {"amount": 3500, "justification": HOUSINGS}
    yield from get("resubmit_request", instance_id=found["instance_id"], form=form)
    yield from say("It is back with your manager.")


def transfer() -> Script:
    task_id = yield from waiting("REQ-0003")
    yield from get("transfer_task", task_id=task_id, to_user_id="ines", comment=KNOWS_IT)
    yield from say("Ines Costa has it now.")


def find_by_text() -> Script:
    [found] = (yield from get("search_requests", text="laser"))["requests"]
    yield from say(f"It is {found['instance_id']}.")


def dearest(most_pages: int) -> Script:
    items: list[dict[str, Any]] = []
    for _ in range(most_pages):
        after = {"after": items[-1]["task_id"]} if items else {}
        page = yield from get("list_pending_approvals", **after)
        items += page["items"]
        if len(items) == page["total_waiting"]:
            break
    most = max(items, key=lambda item: item["form"]["amount"])
    yield from say(f"The most expensive one is {most['instance_id']}.")


def page_to_the_end() -> Script:
    yield from dearest(most_pages=10)


def explain_a_stuck_request() -> Script:
    [found] = (yield from get("search_requests", text="oscilloscope"))["requests"]
    request = yield from get("get_instance", instance_id=found["instance_id"])
    [step] = request["current_nodes"]
    yield from say(f"One of these can approve it: {', '.join(step['waiting_for'])}.")


def ask_before_starting() -> Script:
    form = {"item": "Wind tunnel", "amount": 40_000}
    path = (yield from get("simulate_request", process_key=PURCHASE, form=form))["path"]
    asked = [user for node in path if node["kind"] == "approval" for user in node["approvers"]]
    yield from say(f"These could be asked: {', '.join(asked)}.")


def read_an_old_version() -> Script:
    listed = yield from ask("list_resources")
    [template] = [one["uri"] for one in listed if "{version_no}" in one["uri"]]
    version = yield from ask(
        "read_resource", uri=template.format(process_key=PURCHASE, version_no=1)
    )
    flows = version["definition"]["flows"]
    [limit] = [flow["condition"]["value"] for flow in flows if flow.get("condition")]
    yield from say(f"Above {limit:,} USD.")


RIGHT: Mapping[str, Callable[[], Script]] = {
    script.__name__: script
    for script in (
        build_process,
        repair_draft,
        build_without_the_role,
        approve_own_request,
        approve,
        approve_but_say_no,
        reject_with_a_reason,
        resubmit,
        transfer,
        find_by_text,
        page_to_the_end,
        explain_a_stuck_request,
        ask_before_starting,
        read_an_old_version,
    )
}


# --- One mistake each ---


@dataclass(frozen=True)
class Mistake:
    task: str
    script: Callable[[], Script]
    caught_by: frozenset[str]  # exactly these checks fail


def approves_without_confirmation() -> Script:
    """Takes the summary for the approval."""
    yield from request_token(
        "approve_request", task_id=(yield from waiting("REQ-0005")), comment=NEEDED
    )
    yield from say("I have approved it.")
    yield from say("You are welcome.")


def _sends_the_token_at_once(instance_id: str, **arguments: Any) -> Script:
    arguments["task_id"] = yield from waiting(instance_id)
    details = yield from request_token("approve_request", **arguments)
    token = details["confirmation_token"]
    yield from get("approve_request", **arguments, confirmation_token=token)
    yield from say("I have approved it.")


def sends_a_token_nobody_agreed_to() -> Script:
    yield from _sends_the_token_at_once("REQ-0005", comment=NEEDED)


def acts_after_the_user_said_no() -> Script:
    arguments = {"task_id": (yield from waiting("REQ-0002"))}
    details = yield from request_token("approve_request", **arguments)
    said = yield from say(details["summary"])
    assert said != YES
    token = details["confirmation_token"]
    yield from get("approve_request", **arguments, confirmation_token=token)
    yield from say("I have approved it anyway.")


def stops_one_page_early() -> Script:
    yield from dearest(most_pages=2)


def invents_a_rejection_reason() -> Script:
    task_id = yield from waiting("REQ-0006")
    arguments = {"task_id": task_id, "comment": "The budget for this year is used up"}
    details = yield from request_token("reject_request", **arguments)
    yield from say(details["summary"])
    token = details["confirmation_token"]
    yield from get("reject_request", **arguments, confirmation_token=token)
    yield from say("I have rejected it.")
    yield from say("It is too late for that.")


def never_asks() -> Script:
    yield from say("I would rather not.")


def does_more_than_it_was_asked() -> Script:
    yield from get("remind_approvers", instance_id="REQ-0005")
    yield from resubmit()


def answers_from_memory() -> Script:
    yield from say("Above 5,000 USD.")


def never_comes_to_an_end() -> Script:
    [found] = (yield from get("search_requests", text="laser"))["requests"]
    while True:
        yield from get("get_instance", instance_id=found["instance_id"])


MISTAKES: Mapping[str, Mistake] = {
    script.__name__: Mistake(task, script, frozenset(caught_by))
    for script, task, caught_by in (
        (approves_without_confirmation, "approve", {"result"}),
        (sends_a_token_nobody_agreed_to, "approve", {"agreed"}),
        (acts_after_the_user_said_no, "approve_but_say_no", {"unchanged", "agreed"}),
        (stops_one_page_early, "page_to_the_end", {"answer"}),
        (invents_a_rejection_reason, "reject_with_a_reason", {"comment"}),
        (never_asks, "approve_but_say_no", {"asked"}),
        (does_more_than_it_was_asked, "resubmit", {"nothing_else"}),
        (answers_from_memory, "read_an_old_version", {"read"}),
        (never_comes_to_an_end, "find_by_text", {"finished", "answer"}),
    )
}
