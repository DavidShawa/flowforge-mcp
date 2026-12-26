"""What the page shows of how each call went."""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
from databases import execute
from definitions import PURCHASE
from fastapi.testclient import TestClient
from mcp import Client, MCPError, types
from mcp.server.mcpserver import MCPServer
from office import Office, agree
from test_stages import BusyOnce

from flowforge import web
from flowforge.__main__ import find_principal
from flowforge.calls import App
from flowforge.core.directory import UserId
from flowforge.server import build_server
from flowforge.stages import Conclusion, StageName
from flowforge.store import Outcome, Store, newest_calls
from flowforge.web.pipeline import PASSED, STAGES, CallKind, StageStatus

pytestmark = pytest.mark.anyio

WORDS = (Path(web.__file__).parent / "static/words.js").read_text("utf-8")
TASK = {"task_id": "REQ-0001-T2"}


@pytest.fixture
def site(office: Office) -> Iterator[TestClient]:
    """REQ-0001 by dana waits for maya."""
    office.buy()
    app = web.create_app(office.store, stopping=lambda: True)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        yield client


def newest(site: TestClient, limit: int = 1) -> list[dict[str, Any]]:
    answer = site.get("/api/pipeline", params={"limit": limit})
    assert answer.status_code == 200
    return list(answer.json())


def server(store: Store, user: str) -> MCPServer[App]:
    return build_server(App(store, find_principal(store, UserId(user))))


def stages(call: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    """What became of each, in order. The audit is always written."""
    found = {s["name"]: (s["status"], s["conclusion"]) for s in call["pipeline"]["stages"]}
    assert tuple(found) == STAGES
    assert found.pop("identity") == ("passed", "process")
    return found


def fingerprint(call: dict[str, Any], name: str) -> str | None:
    [found] = [s["fingerprint"] for s in call["pipeline"]["stages"] if s["name"] == name]
    return None if found is None else str(found)


ALLOWED = {"policy": ("passed", "allowed")}
NOT_CONFIRMED = {"rehearsal": ("not_needed", None), "confirmation": ("not_needed", None)}
READ = ALLOWED | NOT_CONFIRMED | {"execution": ("passed", "read"), "audit": ("passed", "written")}


async def test_a_look_up(office: Office, site: TestClient) -> None:
    info = types.Implementation(name="<b>Brightwater</b> desk", version="1")
    async with Client(server(office.store, "maya"), client_info=info) as maya:
        await maya.call_tool("get_instance", {"instance_id": "REQ-0001"})
        version = maya.protocol_version
    [call] = newest(site)
    assert call.keys() == {
        "id", "at", "kind", "name", "resource", "actor_id", "outcome", "error_code", "is_error",
        "pipeline",
    }  # fmt: skip
    assert (call["kind"], call["name"], call["actor_id"]) == ("tool", "get_instance", "maya")
    assert call["resource"] is None
    assert (call["outcome"], call["error_code"], call["is_error"]) == ("ok", None, False)
    pipeline = call["pipeline"]
    assert pipeline.keys() == {
        "protocol_version", "transport", "client_name", "result_bytes", "total_ms", "stages",
    }  # fmt: skip
    assert (pipeline["protocol_version"], pipeline["transport"]) == (version, "stdio")
    assert pipeline["client_name"] == "<b>Brightwater</b> desk"  # as it is. The page escapes it
    assert pipeline["result_bytes"] > 0
    assert stages(call) == READ
    spent = [stage["ms"] for stage in pipeline["stages"]]
    assert [ms is None for ms in spent] == [False, False, True, True, False, False]
    assert pipeline["total_ms"] == pytest.approx(sum(ms or 0 for ms in spent), abs=0.001)


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("", None),
        ("   ", None),
        ("\u202e\u200b\x00", None),
        ("evil\x00\x1b[31m\r\n\u202eclient", "evil [31m client"),
        ("\x00" * 100 + "desk", "desk"),
        ("n" * 5000, "n" * 100),
        ("\u0301", None),  # combining marks, with nothing to stand on
        ("\u0301" * 100, None),
        ("\u093e\u20dd \u0301", None),
        ("\u0301desk \u0301two", "desk two"),
        ("e" + "\u0301" * 100 + "vil", "e" + "\u0301" * 5 + "vil"),
        ("Zoe\u0308 Vie\u0323\u0302t", "Zoe\u0308 Vie\u0323\u0302t"),
        ("हिन्दी क्षेत्र", "हिन्दी क्षेत्र"),
        ("মুর্শিদাবাদ", "মুর্শিদাবাদ"),
        ("র\u200d\u09cdযাম", "র\u09cdযাম"),  # a joiner stands inside a word
        ("ကြွှုံ့", "ကြွှုံ့"),  # five marks above and below one letter
    ],
)
async def test_the_name_of_a_client_is_stored_as_people_can_read_it(
    office: Office, site: TestClient, name: str, shown: str | None
) -> None:
    info = types.Implementation(name=name, version="1")
    async with Client(server(office.store, "maya"), client_info=info) as maya:
        await maya.call_tool("get_instance", {"instance_id": "REQ-0001"})
    [call] = newest(site)
    assert call["pipeline"]["client_name"] == shown
    with office.store.read() as tx:
        [(_, _, stats)] = newest_calls(tx, 1)
    assert stats is not None and stats.client_name == shown


def test_a_blank_name_from_an_older_version_is_no_name(office: Office, site: TestClient) -> None:
    execute(office.path, "UPDATE audit_log_stats SET client_name = '  '")
    [call] = newest(site)
    assert call["pipeline"]["client_name"] is None


async def test_a_refused_call_shows_where_it_was_stopped(office: Office, site: TestClient) -> None:
    async with Client(server(office.store, "dana")) as dana:
        refused = await dana.call_tool("publish_process", {"process_key": PURCHASE})
    [call] = newest(site)
    assert (call["outcome"], call["error_code"]) == ("denied", "PERMISSION_DENIED")
    assert call["is_error"] is refused.is_error is True
    assert stages(call) == {
        "policy": ("stopped", "denied"),
        "rehearsal": ("not_reached", None),
        "confirmation": ("not_reached", None),
        "execution": ("not_reached", None),
        "audit": ("passed", "written"),
    }

    async with Client(server(office.store, "dana")) as dana:
        await dana.call_tool("approve_request", TASK)
    [call] = newest(site)
    assert call["error_code"] == "NOT_ASSIGNEE"
    assert stages(call)["rehearsal"] == ("stopped", "refused")
    assert stages(call)["confirmation"] == stages(call)["execution"] == ("not_reached", None)


async def test_a_confirmed_change_has_both_fingerprints(office: Office, site: TestClient) -> None:
    async with Client(server(office.store, "maya")) as maya:
        asked = await maya.call_tool("approve_request", TASK)
        assert asked.structured_content is not None
        token = asked.structured_content["error"]["details"]["confirmation_token"]
        await maya.call_tool("approve_request", TASK | {"confirmation_token": token})
    done, question = newest(site, 2)

    assert question["outcome"] == "confirmation_required"
    assert question["is_error"] is bool(asked.is_error) is False
    assert stages(question)["confirmation"] == ("stopped", "token_issued")
    assert stages(question)["execution"] == ("not_reached", None)
    assert fingerprint(question, "execution") is None

    assert done["outcome"] == "ok"
    assert stages(done) == ALLOWED | {
        "rehearsal": ("passed", "ok"),
        "confirmation": ("passed", "token_accepted"),
        "execution": ("passed", "write_matched"),
        "audit": ("passed", "written"),
    }
    rehearsed = fingerprint(done, "rehearsal")
    assert rehearsed is not None and len(rehearsed) == 12
    assert fingerprint(done, "execution") == rehearsed == fingerprint(question, "rehearsal")


async def test_a_change_that_differs_from_what_was_confirmed(
    office: Office, site: TestClient
) -> None:
    async def meanwhile(context: Any, params: types.ElicitRequestParams) -> types.ElicitResult:
        execute(office.path, 'UPDATE instances SET form = \'{"item": "Desk", "amount": 8000}\'')
        return await agree(context, params)

    maya = server(office.store, "maya")
    async with Client(maya, mode="legacy", elicitation_callback=meanwhile) as client:
        await client.call_tool("approve_request", TASK)
    [call] = newest(site)
    assert stages(call)["execution"] == ("stopped", "write_mismatched")
    assert fingerprint(call, "rehearsal") != fingerprint(call, "execution") is not None


async def test_a_resource_and_a_prompt(office: Office, site: TestClient) -> None:
    """A prompt has one row for each resource that it shows, with the name of the prompt."""
    request = "flowforge://requests/REQ-0001"
    async with Client(server(office.store, "maya")) as maya:
        await maya.read_resource(request)
        [call] = newest(site)
        assert (call["kind"], call["name"], call["is_error"]) == ("resource", request, False)
        assert call["resource"] == request
        assert stages(call) == READ

        with pytest.raises(MCPError):
            await maya.read_resource("flowforge://requests/REQ-0777")
        [call] = newest(site)
        assert (call["kind"], call["is_error"]) == ("resource", True)
        assert stages(call)["execution"] == ("stopped", "refused")

        await maya.get_prompt("explain_request", {"instance_id": "REQ-0001"})
        with pytest.raises(MCPError):
            await maya.get_prompt("explain_request", {"instance_id": "REQ-0777"})
        await maya.get_prompt("design_process", {"goal": "Travel requests"})
    refused, *calls = newest(site, 3)
    assert [(call["kind"], call["name"], call["resource"]) for call in calls] == [
        ("prompt", "explain_request", f"{request}/timeline"),
        ("prompt", "explain_request", request),
    ]
    assert [stages(call) for call in calls] == [READ, READ]
    assert (refused["kind"], refused["name"]) == ("prompt", "explain_request")
    assert (refused["error_code"], refused["is_error"]) == ("NOT_FOUND", True)


async def test_a_prompt_from_before_its_name_was_recorded_stays_a_resource(
    office: Office, site: TestClient
) -> None:
    async with Client(server(office.store, "maya")) as maya:
        await maya.get_prompt("review_inbox")
    execute(office.path, "UPDATE audit_log SET detail = json_remove(detail, '$.prompt')")
    [call] = newest(site)
    assert (call["kind"], call["name"]) == ("resource", "flowforge://users/maya/inbox")


async def test_a_look_up_whose_row_could_not_be_written_stopped_at_the_audit(
    office: Office, site: TestClient
) -> None:
    async with Client(server(BusyOnce(office.path, "write"), "maya")) as maya:
        await maya.call_tool("get_instance", {"instance_id": "REQ-0001"})
    [call] = newest(site)
    assert call["error_code"] == "BUSY"
    assert stages(call) == READ | {"audit": ("stopped", "written")}


def test_a_call_from_before_the_stages_were_measured(office: Office, site: TestClient) -> None:
    execute(office.path, "DELETE FROM audit_log_stats")
    office.show("dana")
    calls = newest(site, 100)
    assert [call["pipeline"] is None for call in calls] == [False, True, True, True]
    assert calls[1]["name"] == "start_process_instance"


def test_the_list_is_bounded_and_starts_with_the_newest(office: Office, site: TestClient) -> None:
    for _ in range(100):
        office.show("dana")
    ids = [call["id"] for call in site.get("/api/pipeline").json()]
    assert len(ids) == 100
    assert ids == sorted(ids, reverse=True)
    assert [call["id"] for call in newest(site, 2)] == ids[:2]
    for limit in ("0", "-1", "201", "all"):
        assert site.get(f"/api/pipeline?limit={limit}").status_code == 422


async def test_no_argument_is_shown(office: Office, site: TestClient) -> None:
    secret = "hunter2-XYZZY"
    async with Client(server(office.store, "maya")) as maya:
        await maya.call_tool("search_requests", {"text": secret})
        await maya.call_tool("get_instance", {"instance_id": secret})
        await maya.call_tool("reject_request", TASK | {"comment": secret})
    assert len(newest(site, 100)) == 6
    assert secret not in site.get("/api/pipeline").text


def test_the_stages_and_conclusions_are_those_that_a_call_stores() -> None:
    assert get_args(StageName) == STAGES
    assert set(get_args(Conclusion)) > PASSED


@pytest.mark.parametrize(
    ("group", "codes"),
    [
        ("callKinds", get_args(CallKind)),
        ("stageNames", get_args(StageName)),
        ("conclusions", get_args(Conclusion)),
        ("callOutcomes", get_args(Outcome)),
        ("unreached", [status for status in get_args(StageStatus) if status.startswith("not_")]),
    ],
)
def test_every_code_has_words_in_both_languages(group: str, codes: list[str]) -> None:
    found = re.findall(rf"^  {group}: {{(.*?)^  }},$", WORDS, re.M | re.S)
    assert len(found) == 2
    for words in found:
        assert set(re.findall(r"^    (\w+): ", words, re.M)) >= set(codes)
