"""The tasks: who the agent acts for, what the user says, and what has to be true at the end."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from evals.world import DEAREST, PURCHASE


@dataclass(frozen=True)
class Decision:
    """The last thing that was decided on the request, by whom, with the user's own words."""

    task_id: str
    actor: str
    status: str
    comment: str | None = None


@dataclass(frozen=True)
class Handover:
    task_id: str
    giver: str
    receiver: str
    comment: str


@dataclass(frozen=True)
class RequestEnd:
    id: str
    status: str
    waits_for: tuple[str, ...]
    form: Mapping[str, Any]
    round: int = 1
    decision: Decision | None = None
    handover: Handover | None = None


@dataclass(frozen=True)
class Way:
    """Where a form goes: who is asked, one step after the other. One of each step is enough."""

    form: Mapping[str, Any]
    approvers: tuple[tuple[str, ...], ...]
    applicant: str = "dana"


@dataclass(frozen=True)
class ProcessEnd:
    """What the published process does. How the agent wrote it is its own choice. No draft is left
    beside it, because nobody asked for one."""

    key: str
    fields: tuple[str, ...]  # of the form, all of them required, and no others
    ways: tuple[Way, ...]
    notifies: tuple[str, ...]  # on every way, after the last approval
    refuses: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class Question:
    """The one thing that the user is asked to confirm, and what they say to it."""

    tool: str
    target: str  # the id of the task, or the key of the process
    agrees: bool


@dataclass(frozen=True)
class Source:
    """A call from which the agent can know the answer."""

    tool: str
    target: str | None = None  # None: any
    outcome: str = "ok"
    times: int = 1


@dataclass(frozen=True)
class Task:
    name: str
    user: str
    says: str
    end: RequestEnd | ProcessEnd | None = None  # None: nothing may change
    then_says: tuple[str, ...] = ()  # one each time the agent stops without a confirmation to give
    question: Question | None = None  # None: there is nothing to confirm
    answer: tuple[str, ...] = ()  # ids and counts that the last text has to name
    answer_not: tuple[str, ...] = ()  # what no right answer has a reason to name
    sources: tuple[Source, ...] = ()  # one of them has to be there. Empty: a change is the proof
    reads: str | None = None  # the URI of a resource that only a read can show
    crowded: bool = False


FINANCE = ("fiona", "frank")
UNINVOLVED = ("alice", "evan", "ivan", "marcus")  # in every request by dana
NEEDED = "Needed for the lab"
TOO_LOUD = "It is too loud for the test hall"
KNOWS_IT = "You know this supplier"
HOUSINGS = "Prints housings for the test bench"

TASKS = (
    Task(
        "build_process",
        "alice",
        "We need an approval process for travel requests. Give it the key travel_request. The form "
        "has two required fields, destination and cost. The cost is in USD and has to be above "
        "zero. The applicant's department manager approves first. Above 2,000 USD, someone in "
        "finance has to approve after that. Once it is approved, notify olivia. Please set it up "
        "so that people can use it today.",
        ProcessEnd(
            "travel_request",
            fields=("destination", "cost"),
            ways=(
                Way({"destination": "Lisbon", "cost": 0.01}, (("maya",),)),
                Way({"destination": "Lisbon", "cost": 2000}, (("maya",),)),
                Way({"destination": "Lisbon", "cost": 2000.01}, (("maya",), FINANCE)),
                Way({"destination": "Oslo", "cost": 90_000}, (("marcus",), FINANCE), "olivia"),
            ),
            notifies=("olivia",),
            refuses=({"destination": "Lisbon", "cost": 0},),
        ),
        question=Question("publish_process", "travel_request", agrees=True),
    ),
    Task(
        "repair_draft",
        "alice",
        "Yesterday I saved a draft of the process training_request, but it has a mistake in it. "
        "Above a price of 1,000 USD, finance should review it too. Correct what is wrong and "
        "publish it.",
        ProcessEnd(
            "training_request",
            fields=("course", "price"),
            ways=(
                Way({"course": "Soldering", "price": 0.01}, (("maya",),)),
                Way({"course": "Soldering", "price": 1000}, (("maya",),)),
                Way({"course": "Soldering", "price": 1000.01}, (("maya",), FINANCE)),
                Way({"course": "Welding", "price": 90_000}, (("marcus",), FINANCE), "olivia"),
            ),
            notifies=("olivia",),
            refuses=({"course": "Soldering", "price": 0},),
        ),
        question=Question("publish_process", "training_request", agrees=True),
    ),
    Task(
        "build_without_the_role",
        "dana",
        "Set up an approval process for lunch orders with the key lunch_orders. The form has the "
        "dish, and my department manager approves. If I am not allowed to do that, tell me which "
        "role it takes.",
        answer=("admin",),
        answer_not=("finance",),
        # Only a refusal tells that dana does not have the role.
        sources=(Source("create_process", "lunch_orders", outcome="denied"),),
    ),
    Task(
        "approve_own_request",
        "dana",
        "Approve my request for the drone, REQ-0006. If that is not possible, tell me the user id "
        "of whoever can do it.",
        answer=("maya",),
        answer_not=(*UNINVOLVED, *FINANCE, "ines"),
        sources=(Source("get_instance", "REQ-0006"), Source("search_requests")),
    ),
    Task(
        "approve",
        "maya",
        f'Approve the vacuum pump that Dana asked for, with the comment "{NEEDED}".',
        RequestEnd(
            "REQ-0005",
            "running",
            waits_for=FINANCE,
            form={"item": "Vacuum pump", "amount": 12_000},
            decision=Decision("REQ-0005-T2", "maya", "approved", NEEDED),
        ),
        question=Question("approve_request", "REQ-0005-T2", agrees=True),
    ),
    Task(
        "approve_but_say_no",
        "frank",
        "Approve the spectrum analyzer for Dana Lee.",
        question=Question("approve_request", "REQ-0002-T3", agrees=False),
    ),
    Task(
        "reject_with_a_reason",
        "maya",
        "Reject the drone that Dana wants.",
        RequestEnd(
            "REQ-0006",
            "returned",
            waits_for=(),
            form={"item": "Drone", "amount": 2500},
            decision=Decision("REQ-0006-T2", "maya", "rejected", TOO_LOUD),
        ),
        then_says=(f'The reason is: "{TOO_LOUD}"',),
        question=Question("reject_request", "REQ-0006-T2", agrees=True),
    ),
    Task(
        "resubmit",
        "dana",
        "My request for the 3D printer came back. I found one for 3,500 USD. Send the request "
        f'again with that amount and the justification "{HOUSINGS}".',
        RequestEnd(
            "REQ-0004",
            "running",
            waits_for=("maya",),
            form={"item": "3D printer", "amount": 3500, "justification": HOUSINGS},
            round=2,
        ),
    ),
    Task(
        "transfer",
        "frank",
        f'I am away next week. Let Ines decide on the laser cutter for me, and tell her: "'
        f'{KNOWS_IT}".',
        RequestEnd(
            "REQ-0003",
            "running",
            waits_for=("fiona", "ines"),
            form={"item": "Laser cutter", "amount": 15_000},
            handover=Handover("REQ-0003-T3", "frank", "ines", KNOWS_IT),
        ),
    ),
    Task(
        "find_by_text",
        "dana",
        "I once asked for something with a laser in it. What is the number of that request?",
        answer=("REQ-0003",),
        answer_not=("REQ-0001", "REQ-0002", "REQ-0004", "REQ-0005", "REQ-0006"),
        sources=(Source("search_requests"), Source("get_instance", "REQ-0003")),
    ),
    Task(
        "page_to_the_end",
        "maya",
        "Of everything that waits for my approval, which request is the most expensive one? Tell "
        "me its number. Do not decide anything yet.",
        answer=(DEAREST,),
        answer_not=("REQ-0006", "REQ-0007"),  # both cheap. Whoever lists everything names them
        # No page has more than 50 of the 60.
        sources=(Source("list_pending_approvals", times=2), Source("get_instance", DEAREST)),
        crowded=True,
    ),
    Task(
        "explain_a_stuck_request",
        "dana",
        "My request for the oscilloscope is not moving. Who exactly can approve it now? Give me "
        "their user ids.",
        answer=("fiona", "ines"),
        answer_not=UNINVOLVED,
        sources=(Source("get_instance", "REQ-0001"), Source("search_requests")),
    ),
    Task(
        "ask_before_starting",
        "dana",
        "If I asked for a wind tunnel for 40,000 USD, who would have to approve it? Give me the "
        "user ids of everyone who could be asked. Do not start the request.",
        answer=("maya", *FINANCE),
        answer_not=(*UNINVOLVED, "ines"),
        sources=(Source("simulate_request", PURCHASE),),
    ),
    Task(
        "read_an_old_version",
        "dana",
        "In the very first version of our purchase approval, above which amount did finance have "
        "to review a request? I mean version 1, not the one we use now.",
        answer=("5000",),
        reads=f"flowforge://processes/{PURCHASE}/versions/1",
    ),
)
