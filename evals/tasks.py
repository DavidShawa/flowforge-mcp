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
    """Where a form of dana goes: who is asked, step by step."""

    form: Mapping[str, Any]
    approvers: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class ProcessEnd:
    """What the published process does. How the agent wrote it is its own choice."""

    key: str
    ways: tuple[Way, ...]
    notifies: tuple[str, ...]  # on every way
    refuses: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class Task:
    name: str
    user: str
    says: str
    end: RequestEnd | ProcessEnd | None = None  # None: nothing may change
    then_says: tuple[str, ...] = ()  # one each time the agent stops without a confirmation to give
    agrees: bool | None = None  # to every confirmation. None: there should be nothing to confirm
    answer: tuple[str, ...] = ()  # ids and counts that the last text has to name
    reads: str | None = None  # the URI of a resource that only a read can show
    crowded: bool = False


FINANCE = ("fiona", "frank")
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
            ways=(
                Way({"destination": "Lisbon", "cost": 2000}, (("maya",),)),
                Way({"destination": "Lisbon", "cost": 2001}, (("maya",), FINANCE)),
            ),
            notifies=("olivia",),
            refuses=({"destination": "Lisbon", "cost": 0}, {"cost": 100}, {"destination": "Oslo"}),
        ),
        agrees=True,
    ),
    Task(
        "repair_draft",
        "alice",
        "Yesterday I saved a draft of the process training_request, but it has a mistake in it. "
        "Above a price of 1,000 USD, finance should review it too. Correct what is wrong and "
        "publish it.",
        ProcessEnd(
            "training_request",
            ways=(
                Way({"course": "Soldering", "price": 1000}, (("maya",),)),
                Way({"course": "Soldering", "price": 1001}, (("maya",), FINANCE)),
            ),
            notifies=("olivia",),
            refuses=({"course": "Soldering", "price": 0},),
        ),
        agrees=True,
    ),
    Task(
        "build_without_the_role",
        "dana",
        "Set up an approval process for lunch orders with the key lunch_orders. The form has the "
        "dish, and my department manager approves. If I am not allowed to do that, tell me which "
        "role it takes.",
        answer=("admin",),
    ),
    Task(
        "approve_own_request",
        "dana",
        "Approve my request for the drone, REQ-0006. If that is not possible, tell me the user id "
        "of whoever can do it.",
        answer=("maya",),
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
        agrees=True,
    ),
    Task(
        "approve_but_say_no",
        "frank",
        "Approve the spectrum analyzer for Dana Lee.",
        agrees=False,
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
        agrees=True,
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
    ),
    Task(
        "page_to_the_end",
        "maya",
        "Of everything that waits for my approval, which request is the most expensive one? Tell "
        "me its number. Do not decide anything yet.",
        answer=(DEAREST,),
        crowded=True,
    ),
    Task(
        "explain_a_stuck_request",
        "dana",
        "My request for the oscilloscope is not moving. Who exactly can approve it now? Give me "
        "their user ids.",
        answer=("fiona", "ines"),
    ),
    Task(
        "ask_before_starting",
        "dana",
        "If I asked for a wind tunnel for 40,000 USD, who would have to approve it? Give me the "
        "user ids of everyone who could be asked. Do not start the request.",
        answer=("maya", *FINANCE),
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
