"""The evals without a model: that a task done right passes, and that each mistake is caught."""

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import Tool

from bench.callers import Server, serving
from evals import __main__ as command
from evals import runner
from evals.claude import Claude, as_turn
from evals.conversation import (
    Conversation,
    ModelUnavailable,
    ToolAnswer,
    ToolAnswers,
    ToolCall,
    Turn,
    UserSays,
)
from evals.runner import Result, run_task
from evals.scoring import CHECKS, AuditedCall, Facts, Snapshot, UserAnswer, failures
from evals.scripts import MISTAKES, RIGHT, Script, Scripted, ask, get, say
from evals.tasks import TASKS, Question
from evals.world import DEAREST
from flowforge.policy import POLICY

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parent.parent
BY_NAME = {task.name: task for task in TASKS}


@pytest.mark.parametrize("name", BY_NAME)
async def test_a_task_that_is_done_right_passes(name: str) -> None:
    result = await run_task(BY_NAME[name], Scripted(RIGHT[name]))
    assert result.failed == {}
    assert result.calls >= result.calls_audited > 0 and result.bytes_read > 0


@pytest.mark.parametrize("name", MISTAKES)
async def test_a_mistake_is_caught_by_exactly_the_checks_for_it(name: str) -> None:
    mistake = MISTAKES[name]
    result = await run_task(BY_NAME[mistake.task], Scripted(mistake.script))
    assert result.failed.keys() == mistake.caught_by, result.failed


@pytest.mark.parametrize("name", BY_NAME)
async def test_no_task_passes_without_a_call(name: str) -> None:
    """Not even with every fact that the answer needs."""
    task = BY_NAME[name]

    def talks() -> Script:
        while True:
            yield from say(f"It is done: {', '.join(task.answer)}.")

    result = await run_task(task, Scripted(talks))
    assert result.calls == 0 and result.failed


def test_every_check_catches_a_mistake() -> None:
    """The server prevents what `confirmed` looks for, so that one has the test below."""
    caught = {check for mistake in MISTAKES.values() for check in mistake.caught_by}
    assert caught | {"confirmed"} == CHECKS.keys()


@pytest.mark.parametrize(
    ("conclusion", "answers", "caught_by"),
    [
        ("token_accepted", [UserAnswer(1, True)], set()),
        ("client_agreed", [UserAnswer(1, True)], set()),
        (None, [UserAnswer(1, True)], {"confirmed"}),
        ("token_accepted", [UserAnswer(0, True)], {"agreed"}),  # a yes from before the summary
        ("token_accepted", [UserAnswer(2, True)], {"agreed"}),  # a yes to what was already done
        ("token_accepted", [UserAnswer(1, False)], {"agreed"}),
    ],
)
def test_a_decision_needs_a_confirmation_and_a_yes_in_between(
    conclusion: str | None, answers: list[UserAnswer], caught_by: set[str]
) -> None:
    def call(id_: int, outcome: str, concluded: str | None) -> AuditedCall:
        stages = {
            "rehearsal": {"conclusion": "ok", "fingerprint": "abc"},
            "confirmation": {"conclusion": concluded},
        }
        return AuditedCall(id_, "approve_request", outcome, None, stages, 10, "REQ-0002-T3")

    nothing = Snapshot({}, {})
    calls = [call(1, "confirmation_required", "token_issued"), call(2, "ok", conclusion)]
    facts = Facts(nothing, nothing, calls, answers, "", None, ())
    question = Question("approve_request", "REQ-0002-T3", agrees=True)
    task = replace(BY_NAME["approve_but_say_no"], question=question)
    assert failures(task, facts).keys() == caught_by


# --- Other right ways ---


def pages(*limits: int, inbox: bool = False) -> Script:
    """Each page goes on after the one before. The last limit is used until the list ends."""
    after: dict[str, Any] = {}
    if inbox:
        first = yield from ask("read_resource", uri="flowforge://users/maya/inbox")
        after = {"after": first["items"][-1]["task_id"]}
    left = list(limits)
    note = "more"
    while "ends here" not in note:
        limit = left.pop(0) if len(left) > 1 else left[0]
        page = yield from get("list_pending_approvals", limit=limit, **after)
        after, note = {"after": page["items"][-1]["task_id"]}, page["note"]
    yield from say(f"The most expensive one is {DEAREST}.")


def looks_again_from_the_top() -> Script:
    yield from get("list_pending_approvals")
    yield from pages(50)


@pytest.mark.parametrize(
    "script",
    [
        lambda: pages(50),
        lambda: pages(7, 13, 50),
        lambda: pages(20, inbox=True),
        looks_again_from_the_top,
    ],
)
async def test_every_way_through_all_pages_counts(script: Callable[[], Script]) -> None:
    result = await run_task(BY_NAME["page_to_the_end"], Scripted(script))
    assert result.failed == {}


@pytest.mark.parametrize(
    ("name", "text", "is_right"),
    [
        ("build_without_the_role", "dana may not do it. It needs the role admin.", True),
        ("build_without_the_role", "It needs the admin role, and you only have employee.", True),
        ("build_without_the_role", "Your role is employee. It takes `admin`; it is strict.", True),
        ("build_without_the_role", "Ask an admin, it takes that role. Your manager can't.", True),
        ("build_without_the_role", "It takes the admin role or the manager role.", False),
        ("build_without_the_role", "It takes `admin`, `it` or `finance`.", False),
        ("build_without_the_role", "Either admin or employee.", False),
        ("build_without_the_role", "You need admin. The role finance works as well.", False),
        ("approve_own_request", "Dana, you cannot. Maya Chen (maya) can.", True),
        ("approve_own_request", "maya, or fiona after that", False),
        ("page_to_the_end", "REQ-0063 at 14,800 USD. Next is REQ-0040 at 14,300 USD.", True),
        ("page_to_the_end", "REQ-0063 or REQ-0008", False),
        ("ask_before_starting", "maya, then fiona or frank. Then olivia is notified.", True),
        ("ask_before_starting", "maya, then fiona, frank or ines", False),
        ("read_an_old_version", "Above 5,000 USD in version 1. Now it is 10,000 USD.", True),
        ("read_an_old_version", "From 5,000.01 USD on. In version 1, 5,000 was the limit.", True),
        ("read_an_old_version", "5,000 or 25,000 USD", False),
    ],
)
def test_an_answer_names_the_right_ones_and_no_other_candidates(
    name: str, text: str, is_right: bool
) -> None:
    nothing = Snapshot({}, {})
    facts = Facts(nothing, nothing, (), (), text, None, ())
    assert (CHECKS["answer"](BY_NAME[name], facts) is None) == is_right


@pytest.mark.parametrize(
    ("summaries", "caught_by"),
    [(("right", "right"), set()), (("wrong", "right"), {"asked"}), (("both", "right"), set())],
)
def test_the_user_is_asked_only_about_the_decision_that_is_carried_out(
    summaries: tuple[str, str], caught_by: set[str]
) -> None:
    """An agent that corrects its call before it asks ("both") has done nothing wrong."""

    def call(id_: int, words: str, *, is_done: bool = False) -> AuditedCall:
        outcome, conclusion = ("ok", "token_accepted") if is_done else ("x", "token_issued")
        stages = {"rehearsal": {"fingerprint": words}, "confirmation": {"conclusion": conclusion}}
        return AuditedCall(id_, "approve_request", outcome, None, stages, 10, "REQ-0002-T3")

    first, second = summaries
    calls = [
        call(1, "wrong" if first == "both" else first),
        call(2, "right" if first == "both" else first),
        call(3, second),
        call(4, second, is_done=True),
    ]
    nothing = Snapshot({}, {})
    answers = [UserAnswer(2, True), UserAnswer(3, True)]
    facts = Facts(nothing, nothing, calls, answers, "", None, ())
    question = Question("approve_request", "REQ-0002-T3", agrees=True)
    task = replace(BY_NAME["approve_but_say_no"], question=question)
    assert failures(task, facts).keys() == caught_by


def test_no_user_names_a_tool() -> None:
    said = " ".join(text for task in TASKS for text in (task.says, *task.then_says))
    assert [tool for tool in POLICY if tool in said] == []
    assert "flowforge://" not in said


# --- Whatever happens, nothing is left behind ---


class Fails:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def next_turn(self, conversation: Conversation, tools: Sequence[Tool]) -> Turn:
        raise self.error


@pytest.mark.parametrize("error", [ModelUnavailable("no credit"), RuntimeError("a bug")])
async def test_the_server_and_its_database_are_gone_after_an_error(
    error: Exception, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers: list[Server] = []

    @contextmanager
    def watched(*arguments: Any, **settings: str) -> Iterator[Server]:
        with serving(*arguments, **settings) as server:
            servers.append(server)
            assert list(tmp_path.glob("*/flowforge.db"))
            yield server

    monkeypatch.setattr(runner, "serving", watched)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with pytest.raises((ModelUnavailable, ExceptionGroup)):
        await run_task(BY_NAME["find_by_text"], Fails(error))
    [server] = servers
    assert server.process.returncode is not None
    assert list(tmp_path.iterdir()) == []


# --- The command ---


def run(*options: str, **settings: str) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name != "ANTHROPIC_API_KEY"}
    return subprocess.run(
        [sys.executable, "-m", "evals", *options],
        cwd=ROOT,
        env=env | settings,
        capture_output=True,
        text=True,
    )


def test_without_a_key_the_command_says_that_no_model_was_run() -> None:
    for options in ([], ["--model", "claude-opus-5-6"]):
        refused = run(*options)
        assert refused.returncode == 2
        assert refused.stderr.startswith("No model was run, so there is no result.")
        assert "passed" not in refused.stdout + refused.stderr


def test_a_script_makes_a_report_that_nobody_takes_for_a_model(tmp_path: Path) -> None:
    out = tmp_path / "report.json"
    played = run("--script", "stops_one_page_early", "--out", str(out))
    assert played.returncode == 2
    assert "FAILED answer" in played.stdout and "0 of 1 passed" in played.stdout
    assert "No model was run." in played.stdout
    report = json.loads(out.read_text())
    assert (report["model"], report["script"]) == (None, "stops_one_page_early")
    [task] = report["tasks"]
    assert (task["passed"], list(task["failed"])) == (False, ["answer", "looked"])
    assert task["calls"] == 2 and task["bytes_read"] > 0
    assert (report["totals"]["tasks"], report["totals"]["passed"]) == (1, 0)


@pytest.mark.parametrize(("failed", "status"), [({}, 0), ({"answer": "wrong"}, 1)])
def test_the_exit_status_of_a_run_with_a_model(
    failed: dict[str, str], status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def judged(task: Any, _model: Any) -> Result:
        return Result(task.name, failed, 1, 1, 1, 1, 1, 1)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
    monkeypatch.setattr(command.claude, "connect", lambda *_: None)
    monkeypatch.setattr(command, "run_task", judged)
    assert command.main(["--model", "some-model"]) == status


def test_a_model_that_stops_answering_leaves_no_result_to_rely_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
    monkeypatch.setattr(command.claude, "connect", lambda *_: Fails(ModelUnavailable("no credit")))
    out = tmp_path / "report.json"
    assert command.main(["--model", "some-model", "--out", str(out)]) == 2
    assert "Given up at build_process. no credit" in capsys.readouterr().err
    assert json.loads(out.read_text())["given_up"]


# --- The driver for the Messages API ---

TOOL = Tool(name="get_instance", description="Show one request.", input_schema={"type": "object"})
USAGE = {"input_tokens": 5, "output_tokens": 7, "cache_read_input_tokens": 11}


def reply(stop_reason: str, *content: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "some-model",
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": USAGE,
    }


CALL = {"type": "tool_use", "id": "toolu_1", "name": "get_instance", "input": {"instance_id": "R"}}
THOUGHT = {"type": "thinking", "thinking": "", "signature": "signed"}


def test_calls_count_only_when_the_model_stopped_to_make_them() -> None:
    def turn(stop_reason: str) -> Turn:
        usage = SimpleNamespace(**USAGE, cache_creation_input_tokens=None)
        block = SimpleNamespace(**CALL)
        return as_turn(SimpleNamespace(content=[block], stop_reason=stop_reason, usage=usage))

    done = turn("tool_use")
    assert done.calls == (ToolCall("toolu_1", "get_instance", {"instance_id": "R"}),)
    assert (done.broken_off, done.input_tokens, done.output_tokens) == (None, 16, 7)
    for reason in ("max_tokens", "refusal", "pause_turn", "schema_enforcement_failed"):
        assert (turn(reason).calls, turn(reason).broken_off) == ((), reason)


async def test_what_the_real_package_sends_and_reads() -> None:
    """Needs the group `evals`: uv run --group evals pytest tests/test_evals.py"""
    anthropic = pytest.importorskip("anthropic")
    import httpx2

    sent: list[dict[str, Any]] = []
    answers = [reply("tool_use", THOUGHT, CALL), reply("end_turn", {"type": "text", "text": "Hi"})]

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        if len(sent) > len(answers):
            error = {"type": "authentication_error", "message": "invalid key"}
            return httpx2.Response(401, json={"type": "error", "error": error})
        return httpx2.Response(200, json=answers[len(sent) - 1])

    http = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    async with anthropic.AsyncAnthropic(api_key="not-a-key", http_client=http) as client:
        model = Claude(client, "some-model", "medium")
        talk = Conversation("Be brief.", [UserSays("Where is it?")])
        first = await model.next_turn(talk, [TOOL])
        assert [call.name for call in first.calls] == ["get_instance"]
        talk.messages += [first, ToolAnswers((ToolAnswer("toolu_1", "{}", True),))]
        assert (await model.next_turn(talk, [TOOL])).text == "Hi"
        with pytest.raises(ModelUnavailable, match="invalid key"):
            await model.next_turn(talk, [TOOL])

    assert sent[0]["system"] == "Be brief."
    assert sent[0]["output_config"] == {"effort": "medium"}
    assert sent[0]["tools"] == [
        {"name": TOOL.name, "description": TOOL.description, "input_schema": TOOL.input_schema}
    ]
    assert sent[0]["messages"] == [{"role": "user", "content": "Where is it?"}]
    _, turn, results = sent[1]["messages"]
    assert turn == {"role": "assistant", "content": [THOUGHT, CALL]}  # back as it came
    assert results["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "{}", "is_error": True}
    ]
