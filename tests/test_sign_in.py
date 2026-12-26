"""Sign-in through a real server, with the OAuth client of the SDK and with requests by hand."""

import base64
import hashlib
import json
import re
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx2
import pytest
from databases import Location, NewDatabase, connected, dump, environment, execute, held
from definitions import PURCHASE
from mcp import Client
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from office import agree
from pydantic import AnyUrl
from sqlalchemy import text
from test_cli import call, data, flowforge
from test_web_server import DANA, FORM, INITIALIZE, OPEN_TO_ALL, post, publish, serving

from flowforge.core.directory import UserId
from flowforge.examples import load_example
from flowforge.seed import DEMO_PASSWORD
from flowforge.signin import SignIn
from flowforge.signin.memory import Tries
from flowforge.signin.provider import MAX_REQUESTS, MAX_WAITING_CHECKS, Refused
from flowforge.store import (
    ClientRecord,
    SignInEvent,
    Store,
    StoreBusy,
    insert_client,
    insert_sign_in_event,
    list_audit,
    newest_sign_in_events,
)
from flowforge.store.sign_ins import MAX_FAILED_EVENTS, MAX_UNUSED_CLIENTS

CALLBACK = "http://127.0.0.1:33418/callback"
VERIFIER = "a-verifier-that-only-the-client-knows-0123456789"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode()[:43]
OWN_PASSWORD = "correct horse battery"
IN_A_CONTAINER = (*OPEN_TO_ALL, "--public-url", "http://127.0.0.1:8322")


class Visitor:
    """A client that sends every request by hand, and the browser of the person who uses it."""

    def __init__(self, url: str, name: str = "Test client", callback: str = CALLBACK) -> None:
        self.url = url
        self.http = httpx2.Client(base_url=url, timeout=20)
        self.callback = callback
        registered = self.register(client_name=name)
        assert registered.status_code == 201, registered.text
        self.client_id = registered.json()["client_id"]

    def register(self, **metadata: Any) -> httpx2.Response:
        return self.http.post("/register", json={"redirect_uris": [self.callback]} | metadata)

    def ask(self, **more: str) -> httpx2.Response:
        asked = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.callback,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "the state",
        }
        return self.http.get("/authorize", params=asked | more)

    def request(self) -> str:
        """The id of a new sign-in request that waits for the person."""
        location = self.ask().headers["location"]
        assert urlsplit(location).path == "/sign-in"
        return answer_in(location)["request"]

    def submit(
        self,
        user: str = "dana",
        password: str = DEMO_PASSWORD,
        answer: str = "allow",
        request: str | None = None,
    ) -> httpx2.Response:
        form = {"user": user, "password": password, "answer": answer, "language": "en"}
        return self.http.post("/sign-in", data=form | {"request": request or self.request()})

    def code(self, user: str = "dana", password: str = DEMO_PASSWORD) -> str:
        sent_back = self.submit(user, password)
        assert sent_back.status_code == 303, sent_back.text
        return answer_in(sent_back.headers["location"])["code"]

    def token(self, **form: str) -> httpx2.Response:
        return self.http.post("/token", data={"client_id": self.client_id} | form)

    def exchange(self, code: str, verifier: str = VERIFIER) -> httpx2.Response:
        return self.token(
            grant_type="authorization_code",
            code=code,
            redirect_uri=self.callback,
            code_verifier=verifier,
        )

    def sign_in(self, user: str = "dana", password: str = DEMO_PASSWORD) -> dict[str, Any]:
        tokens = self.exchange(self.code(user, password))
        assert tokens.status_code == 200, tokens.text
        return dict(tokens.json())

    def refresh(self, tokens: dict[str, Any]) -> httpx2.Response:
        return self.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])

    def works(self, tokens: dict[str, Any]) -> bool:
        status, _ = post(self.url, INITIALIZE, Authorization=f"Bearer {tokens['access_token']}")
        assert status in (200, 401)
        return status == 200


def answer_in(location: str) -> dict[str, str]:
    return {name: value for name, [value] in parse_qs(urlsplit(location).query).items()}


def events(path: Location) -> list[tuple[str | None, str]]:
    """Newest first."""
    with Store(path).read() as tx:
        return [(event.user_id, event.event) for event in newest_sign_in_events(tx, 100)]


@pytest.fixture(scope="module")
def shared(
    tmp_path_factory: pytest.TempPathFactory, new_database: NewDatabase
) -> Iterator[tuple[str, Location]]:
    """One server without FLOWFORGE_TOKENS for every test that needs nothing special."""
    path = new_database(tmp_path_factory.mktemp("shared"))
    with serving(path, tokens="") as (url, _):
        yield url, path


@pytest.fixture
def path(shared: tuple[str, Location]) -> Location:
    return shared[1]


@pytest.fixture
def visitor(shared: tuple[str, Location]) -> Iterator[Visitor]:
    yield Visitor(shared[0])


# --- The whole way, with the client of the SDK ---


class Keyring:
    """Where the client keeps its tokens."""

    tokens: OAuthToken | None = None
    client: OAuthClientInformationFull | None = None
    auth: OAuthClientProvider

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client = client_info


@asynccontextmanager
async def signed_in(url: str, user: str, keyring: Keyring, **options: Any) -> AsyncIterator[Client]:
    """A person who signs in on the page that the client opens."""
    seen: list[str] = []

    async def open_browser(address: str) -> None:
        async with httpx2.AsyncClient() as browser:
            page = await browser.get(address, follow_redirects=True)
            [request] = re.findall(r'name="request" value="([^"]+)"', page.text)
            form = {"request": request, "user": user, "password": DEMO_PASSWORD, "answer": "allow"}
            seen.append((await browser.post(f"{url}/sign-in", data=form)).headers["location"])

    async def callback() -> AuthorizationCodeResult:
        return AuthorizationCodeResult.model_validate(answer_in(seen[-1]))

    metadata = OAuthClientMetadata(client_name="SDK client", redirect_uris=[AnyUrl(CALLBACK)])
    auth = OAuthClientProvider(f"{url}/mcp", metadata, keyring, open_browser, callback)
    keyring.auth = auth
    async with create_mcp_http_client(auth=auth) as http:
        transport = streamable_http_client(f"{url}/mcp", http_client=http)
        async with Client(transport, **options) as client:
            yield client


@pytest.mark.anyio
async def test_each_session_acts_as_the_person_who_signed_in(shared: tuple[str, Location]) -> None:
    """The part of docs/demo.md with two people."""
    url, path = shared
    async with (
        signed_in(url, "alice", Keyring()) as alice,
        signed_in(url, "dana", Keyring()) as dana,
        signed_in(url, "maya", Keyring(), elicitation_callback=agree) as maya,
    ):
        await publish(alice)
        started = await data(dana, "start_process_instance", process_key=PURCHASE, form=FORM)
        assert started["applicant_id"] == "dana"
        [item] = (await data(maya, "list_pending_approvals"))["items"]
        refused = await call(dana, "approve_request", task_id=item["task_id"])
        assert refused["error"]["code"] == "NOT_ASSIGNEE"
        approved = await data(maya, "approve_request", task_id=item["task_id"])
        assert approved["instance"]["tasks"][0]["acted_by"] == "maya"
    with Store(path).read() as tx:
        rows = [(entry.actor_id, entry.tool, entry.outcome) for entry in list_audit(tx)]
    assert rows[-4:] == [
        ("dana", "start_process_instance", "ok"),
        ("maya", "list_pending_approvals", "ok"),
        ("dana", "approve_request", "denied"),
        ("maya", "approve_request", "ok"),
    ]
    assert [("maya", "signed_in"), ("dana", "signed_in"), ("alice", "signed_in")] == events(path)[
        :3
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_client_refreshes_its_token_and_goes_on_without_a_person(
    shared: tuple[str, Location], mode: Any
) -> None:
    url, path = shared
    keyring = Keyring()
    async with signed_in(url, "evan", keyring, mode=mode) as evan:
        await data(evan, "list_pending_approvals")
        assert keyring.tokens is not None
        first = keyring.tokens.access_token
        before = events(path)
        expire(path, "evan", "access")
        keyring.auth.context.token_expiry_time = 1  # an hour later, by the clock of the client
        await data(evan, "list_pending_approvals")
        assert keyring.tokens.access_token != first
        assert events(path) == before, "nobody had to sign in again"


def expire(path: Location, user: str, kind: str) -> None:
    execute(
        path,
        "UPDATE sign_in_tokens SET expires_at = '2026-01-01 00:00:00' "
        f"WHERE kind = '{kind}' AND sign_in_id IN "
        f"(SELECT id FROM sign_ins WHERE user_id = '{user}')",
    )


def test_a_refresh_keeps_the_mcp_session(visitor: Visitor) -> None:
    tokens = visitor.sign_in()
    _, session = post(visitor.url, INITIALIZE, Authorization=f"Bearer {tokens['access_token']}")
    renewed = visitor.refresh(tokens).json()
    assert renewed["access_token"] != tokens["access_token"]
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}

    def status(access_token: str) -> int:
        authorization = f"Bearer {access_token}"
        return post(visitor.url, ping, Authorization=authorization, Mcp_Session_Id=session)[0]

    assert status(renewed["access_token"]) == 200
    assert status(visitor.sign_in("maya")["access_token"]) == 404


@pytest.mark.anyio
async def test_a_changed_role_counts_on_the_next_call(shared: tuple[str, Location]) -> None:
    url, path = shared
    async with signed_in(url, "marcus", Keyring()) as marcus:
        arguments = {"definition": load_example("equipment_request")}
        refused = await call(marcus, "create_process", **arguments)
        assert refused["error"]["code"] == "PERMISSION_DENIED"
        execute(path, "UPDATE users SET roles = '[\"admin\"]' WHERE id = 'marcus'")
        await data(marcus, "create_process", **arguments)
        execute(path, "UPDATE users SET roles = '[\"manager\"]' WHERE id = 'marcus'")
        refused = await call(marcus, "validate_process", process_key="equipment_request")
        assert refused["error"]["code"] == "PERMISSION_DENIED"


# --- Passwords ---


def test_an_unknown_user_gets_the_same_answer_as_a_wrong_password(
    visitor: Visitor, path: Location
) -> None:
    def answer(user: str) -> tuple[int, str]:
        request = visitor.request()
        page = visitor.submit(user, "wrong password", request=request)
        return page.status_code, page.text.replace(user, "USER").replace(request, "REQUEST")

    assert answer("frank") == answer("mallory-typed-this")
    status, text = answer("frank")
    assert status == 403 and "The user id or the password is wrong." in text
    assert events(path)[:3] == [("frank", "failed"), (None, "failed"), ("frank", "failed")]
    assert "mallory-typed-this" not in "".join(dump(path))


@pytest.mark.parametrize("user", ["ines", "nobody-by-this-name"])
def test_after_five_wrong_passwords_even_the_right_one_has_to_wait(
    visitor: Visitor, user: str
) -> None:
    # Each try has a request of its own, because the tries on one request wait for each other.
    requests = [visitor.request() for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        pages = pool.map(lambda request: visitor.submit(user, "wrong", request=request), requests)
        assert sorted(page.status_code for page in pages) == [403] * 5 + [429] * 3
    page = visitor.submit(user)
    assert page.status_code == 429 and "Wait 30 seconds" in page.text
    assert visitor.submit("olivia").status_code == 303, "somebody else does not have to wait"


async def waiting_for_dana(store: Store, **options: Any) -> tuple[SignIn, Callable[..., Any]]:
    """The authorization server without its endpoints, and a function that makes a request."""
    store.initialize()
    sign_in = SignIn(store, "http://127.0.0.1:1", demo_passwords=True, **options)
    client = OAuthClientInformationFull(client_id="one", redirect_uris=[AnyUrl(CALLBACK)])
    await sign_in.register_client(client)
    params = AuthorizationParams(
        state=None,
        scopes=None,
        code_challenge=CHALLENGE,
        redirect_uri=AnyUrl(CALLBACK),
        redirect_uri_provided_explicitly=True,
    )

    async def request() -> str:
        return answer_in(await sign_in.authorize(client, params))["request"]

    return sign_in, request


async def reason(sign_in: SignIn, request: str, password: str) -> str:
    with pytest.raises(Refused) as refused:
        await sign_in.allow(request, "dana", password)
    return refused.value.reason


@pytest.mark.anyio
async def test_a_person_can_try_again_after_the_wait(own_path: Location) -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    store = Store(own_path)
    sign_in, new_request = await waiting_for_dana(store, now=lambda: now)
    request = await new_request()
    answers = [await reason(sign_in, request, "wrong") for _ in range(6)]
    assert answers == ["wrong"] * 5 + ["wait"]
    now += timedelta(seconds=31)
    assert await reason(sign_in, request, "wrong") == "wrong"
    assert await reason(sign_in, request, DEMO_PASSWORD) == "wait"
    now += timedelta(seconds=31)
    assert "code=" in await sign_in.allow(request, "dana", DEMO_PASSWORD)


@pytest.mark.anyio
async def test_requests_that_nobody_answers_make_room_and_expire(own_path: Location) -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    store = Store(own_path)
    sign_in, new_request = await waiting_for_dana(store, now=lambda: now)
    first = await new_request()
    last = [await new_request() for _ in range(MAX_REQUESTS)][-1]
    assert sign_in.request(first) is None and sign_in.request(last) is not None
    now += timedelta(minutes=11)
    assert await reason(sign_in, last, DEMO_PASSWORD) == "expired"


@pytest.mark.anyio
async def test_a_busy_database_does_not_use_up_the_request(own_path: Location) -> None:
    sign_in, new_request = await waiting_for_dana(Store(own_path, busy_timeout=0.05))
    request = await new_request()
    with held(own_path):
        assert await reason(sign_in, request, DEMO_PASSWORD) == "busy"
    assert "code=" in await sign_in.allow(request, "dana", DEMO_PASSWORD)


@pytest.mark.anyio
async def test_a_busy_database_does_not_use_up_the_code(own_path: Location) -> None:
    sign_in, new_request = await waiting_for_dana(Store(own_path, busy_timeout=0.05))
    address = await sign_in.allow(await new_request(), "dana", DEMO_PASSWORD)
    client = OAuthClientInformationFull(client_id="one", redirect_uris=[AnyUrl(CALLBACK)])
    code = await sign_in.load_authorization_code(client, answer_in(address)["code"])
    assert code is not None
    with held(own_path), pytest.raises(StoreBusy):
        await sign_in.exchange_authorization_code(client, code)
    again = await sign_in.load_authorization_code(client, code.code)
    assert again is not None, "the client was told to try again"
    tokens = await sign_in.exchange_authorization_code(client, again)
    assert await sign_in.load_access_token(tokens.access_token) is not None


@pytest.mark.anyio
async def test_a_flood_of_invented_names_does_not_tell_who_exists(tmp_path: Path) -> None:
    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    tries = Tries(lambda: now)
    names = ["frank", "nobody-by-this-name"]
    assert all(tries.admit(name) for name in names for _ in range(4))
    for number in range(1500):
        tries.admit(f"invented-{number}")
    answers = {name: [tries.admit(name) for _ in range(2)] for name in names}
    assert answers == dict.fromkeys(names, [True, False])


@pytest.mark.anyio
async def test_a_flood_of_tries_is_turned_away_and_not_queued(own_path: Location) -> None:
    sign_in, new_request = await waiting_for_dana(Store(own_path))
    answers: list[str] = []

    async def attempt(number: int) -> None:
        with pytest.raises(Refused) as refused:
            await sign_in.allow(await new_request(), f"invented-{number}", "wrong")
        answers.append(refused.value.reason)

    async with anyio.create_task_group() as group:
        for number in range(3 * MAX_WAITING_CHECKS):
            group.start_soon(attempt, number)
    assert set(answers) == {"wrong", "busy"}
    assert "code=" in await sign_in.allow(await new_request(), "dana", DEMO_PASSWORD)


def set_password(path: Location, user: str, password: str) -> subprocess.CompletedProcess[str]:
    here = Path(__file__).parent
    return flowforge(here, "set-password", user, typed=f"{password}\n", **environment(path))


def test_a_new_password_ends_the_sign_ins_and_replaces_the_demo_password(
    own_path: Location,
) -> None:
    with serving(own_path, tokens="") as (url, _):
        visitor = Visitor(url)
        dana, maya, unused_code = visitor.sign_in(), visitor.sign_in("maya"), visitor.code()
        changed = set_password(own_path, "dana", OWN_PASSWORD)
        assert changed.returncode == 0, changed.stderr
        assert not visitor.works(dana) and visitor.works(maya)
        assert visitor.refresh(dana).json()["error"] == "invalid_grant"
        assert visitor.exchange(unused_code).json()["error"] == "invalid_grant"
        assert events(own_path)[:2] == [("dana", "password_changed")] * 2
        assert visitor.submit().status_code == 403
        assert visitor.works(visitor.sign_in(password=OWN_PASSWORD))
    assert OWN_PASSWORD not in "".join(dump(own_path)) + changed.stdout + changed.stderr


@pytest.mark.parametrize(
    ("user", "password", "complaint"),
    [
        ("dana", "short", "too short"),
        ("dana", "", "too short"),
        ("dana", DEMO_PASSWORD, "public demo password"),
        ("mallory", OWN_PASSWORD, "no such user"),
    ],
)
def test_an_unfit_password_is_refused(
    own_path: Location, user: str, password: str, complaint: str
) -> None:
    result = set_password(own_path, user, password)
    assert result.returncode != 0
    assert complaint in result.stderr and "Traceback" not in result.stderr
    assert OWN_PASSWORD not in result.stderr


@pytest.mark.parametrize(
    ("options", "accepted"),
    [
        (("--public-url", "https://flow.test"), False),
        (("--allow-host", "flow.test"), False),
        (IN_A_CONTAINER, False),
        ((*IN_A_CONTAINER, "--demo-passwords"), True),
        (("--public-url", "https://flow.test", "--demo-passwords"), True),
    ],
)
def test_the_demo_password_counts_only_on_this_machine_or_when_the_operator_says_so(
    own_path: Location, options: tuple[str, ...], accepted: bool
) -> None:
    set_password(own_path, "maya", OWN_PASSWORD)
    with serving(own_path, *options, tokens="") as (url, _):
        visitor = Visitor(url)
        page = visitor.submit()
        assert page.status_code == (303 if accepted else 403)
        if not accepted:
            assert "The user id or the password is wrong." in page.text
        assert visitor.submit("maya", OWN_PASSWORD).status_code == 303


# --- The page ---


def test_the_page_names_the_client_and_where_it_returns_to(visitor: Visitor) -> None:
    address = visitor.ask().headers["location"]
    page = visitor.http.get(address)
    assert '<html lang="zh-CN">' in page.text
    assert "Test client" in page.text and CALLBACK in page.text
    [other] = re.findall(r'<a href="([^"]+)" lang="en">', page.text)
    english = visitor.http.get(unescape(other))
    assert "Let this client act for you?" in english.text and CALLBACK in english.text

    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in page.headers
    policy = page.headers["content-security-policy"]
    assert "default-src 'none'" in policy and "frame-ancestors 'none'" in policy
    assert "script-src" not in policy and "<script" not in page.text
    [style] = re.findall(r"<style>(.*?)</style>", page.text, re.DOTALL)
    digest = base64.b64encode(hashlib.sha256(style.encode()).digest()).decode()
    assert f"style-src 'sha256-{digest}'" in policy


def test_nothing_on_the_page_keeps_the_browser_from_returning_to_the_client(
    visitor: Visitor,
) -> None:
    """Browsers apply form-action to the redirect after the form too, and default-src does not."""
    page = visitor.http.get(visitor.ask().headers["location"])
    sent_back = visitor.submit()
    assert sent_back.status_code == 303
    assert sent_back.headers["location"].startswith(f"{CALLBACK}?")
    for answer in (page, sent_back):
        assert "form-action" not in answer.headers["content-security-policy"]


def test_html_in_the_name_of_a_client_is_text(shared: tuple[str, Location]) -> None:
    visitor = Visitor(shared[0], name='<script>alert("1")</script>\u202e\n<b>Good')
    page = visitor.http.get(visitor.ask().headers["location"]).text
    assert "<script" not in page and "<b>" not in page and "\u202e" not in page
    assert "&lt;script&gt;alert(&quot;1&quot;)&lt;/script&gt; &lt;b&gt;Good" in page
    typed = visitor.submit('"><img src=x>', "wrong").text
    assert "<img" not in typed


def test_deny_gives_no_code(visitor: Visitor) -> None:
    request = visitor.request()
    sent_back = visitor.submit("", "", answer="deny", request=request)
    assert sent_back.status_code == 303
    assert answer_in(sent_back.headers["location"]) == {
        "error": "access_denied",
        "state": "the state",
    }
    assert visitor.submit(request=request).status_code == 400


def test_a_double_click_leads_to_the_same_place_and_nobody_else_can_answer_again(
    visitor: Visitor, path: Location
) -> None:
    request = visitor.request()
    before = events(path).count(("dana", "signed_in"))
    with ThreadPoolExecutor(2) as pool:
        both = list(pool.map(lambda _: visitor.submit(request=request), range(2)))
    assert len({answer.headers["location"] for answer in both}) == 1
    assert events(path).count(("dana", "signed_in")) == before + 1
    assert visitor.submit("maya", request=request).status_code == 400
    assert visitor.http.get("/sign-in", params={"request": request}).status_code == 400
    assert visitor.exchange(answer_in(both[0].headers["location"])["code"]).status_code == 200


@pytest.mark.parametrize("request_id", ["", "unknown"])
def test_a_request_that_is_not_open_sends_the_person_back(
    visitor: Visitor, request_id: str
) -> None:
    shown = visitor.http.get("/sign-in", params={"request": request_id, "language": "en"})
    form = {"request": request_id, "language": "en", "user": "dana", "password": DEMO_PASSWORD}
    for page in (shown, visitor.http.post("/sign-in", data=form | {"answer": "allow"})):
        assert page.status_code == 400
        assert "Go back to the client and start the sign-in again." in page.text


def test_a_form_that_is_too_large_is_refused(visitor: Visitor) -> None:
    assert visitor.submit(password="x" * 20_000).status_code == 413


@pytest.mark.parametrize(
    "address",
    [
        "sign-in",
        "authorize",
        "token",
        "register",
        "revoke",
        ".well-known/oauth-authorization-server",
        ".well-known/oauth-protected-resource/mcp",
    ],
)
def test_a_foreign_host_is_refused(visitor: Visitor, address: str) -> None:
    for method in ("GET", "POST"):
        refused = visitor.http.request(method, address, headers={"Host": "example.com"})
        assert refused.status_code == 400 and "host" in refused.text.lower()


# --- Clients ---


def test_a_client_that_asks_for_a_secret_is_told_that_it_gets_none(visitor: Visitor) -> None:
    for asked in ("client_secret_post", "client_secret_basic", "none", None):
        answer = visitor.register(token_endpoint_auth_method=asked, scope="everything")
        assert answer.status_code == 201
        registered = {name: value for name, value in answer.json().items() if value is not None}
        assert registered["token_endpoint_auth_method"] == "none"
        assert not {"client_secret", "client_secret_expires_at", "scope"} & registered.keys()


@pytest.mark.parametrize(
    "address",
    [
        "http://example.com/callback",
        "http://localhost.example.com/callback",
        "http://192.168.1.20/callback",
        "https://good.example@evil.example/callback",
        "https://example.com/callback#fragment",
        "javascript:alert(1)",
        "app.example:/callback",
        "https://example.com/" + "x" * 500,
    ],
)
def test_an_unsafe_redirect_address_is_refused(visitor: Visitor, address: str) -> None:
    refused = visitor.register(redirect_uris=[CALLBACK, address])
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_redirect_uri"


def test_a_client_without_a_redirect_address_is_refused(visitor: Visitor) -> None:
    refused = visitor.register(redirect_uris=None)
    assert refused.status_code == 400
    assert refused.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "address",
    [
        "https://client.example/callback",
        "http://localhost:1/callback",
        "http://127.0.0.1/callback",
        "http://[::1]:5000/callback?kind=mcp",
    ],
)
def test_a_safe_redirect_address_is_used(shared: tuple[str, Location], address: str) -> None:
    visitor = Visitor(shared[0], callback=address)
    location = visitor.submit().headers["location"]
    assert location.startswith(address) and answer_in(location)["state"] == "the state"


def test_a_program_on_this_machine_may_use_another_port_and_nothing_else(visitor: Visitor) -> None:
    other_port = CALLBACK.replace("33418", "40000")
    assert visitor.ask(redirect_uri=other_port).status_code == 302
    for address in ("http://127.0.0.1:33418/other", "http://localhost:33418/callback"):
        assert visitor.ask(redirect_uri=address).status_code == 400
    remote = Visitor(visitor.url, callback="https://client.example/callback")
    assert remote.ask(redirect_uri="https://client.example:444/callback").status_code == 400


def test_registrations_and_invented_names_cannot_fill_the_file(own_path: Location) -> None:
    store = Store(own_path)
    store.initialize()
    start = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    count = MAX_UNUSED_CLIENTS + 5
    assert MAX_FAILED_EVENTS == MAX_UNUSED_CLIENTS
    with store.write() as tx:
        for number in range(count):
            at = start + timedelta(seconds=number)
            insert_client(tx, ClientRecord(f"{number}", None, [CALLBACK], at))
            if number == 0:
                execute_in = "INSERT INTO sign_ins VALUES ('s', 'dana', '0', 'r', :at, NULL)"
                tx.execute(text(execute_in), {"at": "2026-12-21 12:00:00"})
            for user in (None, UserId("dana")):
                insert_sign_in_event(tx, SignInEvent(at, user, None, "failed"))
    with connected(own_path) as conn:
        clients = {row[0] for row in conn.execute("SELECT id FROM oauth_clients")}
        [[failures]] = conn.execute("SELECT count(*) FROM sign_in_events")
    assert "0" in clients, "it has led to a sign-in"
    assert len(clients) == MAX_UNUSED_CLIENTS + 1 and "1" not in clients
    assert failures == 2 * MAX_FAILED_EVENTS


# --- Codes and tokens ---


def test_a_code_used_twice_ends_the_sign_in(visitor: Visitor, path: Location) -> None:
    code = visitor.code()
    tokens = visitor.exchange(code).json()
    assert visitor.works(tokens)
    assert visitor.exchange(code).json()["error"] == "invalid_grant"
    assert not visitor.works(tokens)
    assert visitor.refresh(tokens).json()["error"] == "invalid_grant"
    assert events(path)[0] == ("dana", "reused")


def test_a_code_needs_the_verifier_and_the_client_it_was_made_for(visitor: Visitor) -> None:
    code = visitor.code()
    assert visitor.exchange(code, "a-guess-" * 6).json()["error"] == "invalid_grant"
    assert Visitor(visitor.url).exchange(code).json()["error"] == "invalid_grant"
    assert visitor.exchange(code).status_code == 200


def test_an_expired_access_token_is_refused_until_it_is_refreshed(
    visitor: Visitor, path: Location
) -> None:
    tokens = visitor.sign_in("fiona")
    assert visitor.works(tokens) and tokens["expires_in"] == 3600
    expire(path, "fiona", "access")
    assert not visitor.works(tokens)
    renewed = visitor.refresh(tokens).json()
    assert visitor.works(renewed)
    expire(path, "fiona", "refresh")
    assert visitor.refresh(renewed).json()["error"] == "invalid_grant"
    assert visitor.works(renewed), "an expired refresh token is no reason to end the sign-in"


def test_a_refresh_token_used_twice_ends_the_sign_in(visitor: Visitor, path: Location) -> None:
    tokens = visitor.sign_in()
    renewed = visitor.refresh(tokens).json()
    assert visitor.works(renewed)
    assert visitor.refresh(tokens).json()["error"] == "invalid_grant"
    assert not visitor.works(renewed)
    assert visitor.refresh(renewed).json()["error"] == "invalid_grant"
    assert events(path)[0] == ("dana", "reused")


def at_once(path: Location, use: Callable[[], httpx2.Response]) -> list[int]:
    """Holds the lock until every request has gone as far as it can without writing."""
    with ThreadPoolExecutor(5) as pool:
        with held(path):
            answers = [pool.submit(use) for _ in range(5)]
            time.sleep(0.5)
        return sorted(answer.result().status_code for answer in answers)


def test_only_one_of_many_simultaneous_refreshes_succeeds(visitor: Visitor, path: Location) -> None:
    tokens = visitor.sign_in()
    assert at_once(path, lambda: visitor.refresh(tokens)) == [200] + [400] * 4


def test_simultaneous_uses_of_one_code_leave_no_sign_in(visitor: Visitor, path: Location) -> None:
    code = visitor.code()
    assert at_once(path, lambda: visitor.exchange(code)).count(200) <= 1
    assert events(path)[0] == ("dana", "reused")


def test_an_expired_token_still_signs_out(visitor: Visitor, path: Location) -> None:
    tokens = visitor.sign_in()
    execute(path, "UPDATE sign_in_tokens SET expires_at = '2026-01-01' WHERE kind = 'access'")
    assert not visitor.works(tokens)
    form = {"token": tokens["access_token"], "client_id": visitor.client_id}
    assert visitor.http.post("/revoke", data=form).status_code == 200
    assert events(path)[0] == ("dana", "signed_out")
    assert visitor.refresh(tokens).json()["error"] == "invalid_grant"


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
def test_signing_out_ends_every_token_of_the_sign_in(
    visitor: Visitor, path: Location, which: str
) -> None:
    here, elsewhere = visitor.sign_in(), visitor.sign_in()
    stranger = Visitor(visitor.url)
    form = {"token": here[which], "client_id": stranger.client_id}
    visitor.http.post("/revoke", data=form)
    assert visitor.works(here), "a client can only end its own sign-ins"
    signed_out = visitor.http.post("/revoke", data=form | {"client_id": visitor.client_id})
    assert signed_out.status_code == 200
    assert not visitor.works(here) and visitor.works(elsewhere)
    assert visitor.refresh(here).json()["error"] == "invalid_grant"
    assert events(path)[0] == ("dana", "signed_out")


def test_a_request_for_another_resource_is_refused(visitor: Visitor) -> None:
    for resource in (
        "https://example.com/mcp",
        visitor.url,
        f"{visitor.url}/mcp/other",
        "nonsense",
    ):
        sent_back = visitor.ask(resource=resource)
        assert answer_in(sent_back.headers["location"])["error"] == "invalid_target"
    for resource in (f"{visitor.url}/mcp", f"{visitor.url}/mcp/", ""):
        assert "/sign-in?" in visitor.ask(resource=resource).headers["location"]


def test_tokens_survive_a_restart_but_only_for_the_same_resource(own_path: Location) -> None:
    here = ("--public-url", "https://flow.test", "--demo-passwords")
    elsewhere = ("--public-url", "https://other.test", "--demo-passwords")
    with serving(own_path, *here, tokens="") as (url, _):
        visitor = Visitor(url)
        tokens, spare_code = visitor.sign_in(), visitor.code()
        assert visitor.works(tokens)

    def after_restart(url: str) -> Visitor:
        again = Visitor(url)
        again.client_id = visitor.client_id
        return again

    with serving(own_path, *elsewhere, tokens="") as (url, _):
        assert not after_restart(url).works(tokens)
        assert after_restart(url).refresh(tokens).json()["error"] == "invalid_grant"
    with serving(own_path, *here, tokens="") as (url, _):
        assert after_restart(url).works(tokens)
        renewed = after_restart(url).refresh(tokens).json()
        assert after_restart(url).works(renewed)

    stored = "".join(dump(own_path))
    secrets = [*tokens.values(), *renewed.values(), spare_code, DEMO_PASSWORD, VERIFIER]
    assert [secret for secret in secrets if len(str(secret)) > 10 and str(secret) in stored] == []


# --- Fixed tokens, the address and the commands ---


def test_fixed_tokens_are_off_unless_they_are_set_and_then_work_beside_sign_in(
    visitor: Visitor, own_path: Location
) -> None:
    assert post(visitor.url, INITIALIZE, **DANA)[0] == 401
    with serving(own_path) as (url, _):
        assert post(url, INITIALIZE, **DANA)[0] == 200
        other = Visitor(url)
        assert other.works(other.sign_in())


def test_a_client_finds_the_way_to_sign_in_under_the_public_address(own_path: Location) -> None:
    options = ("--public-url", "https://Flow.test:443/", "--demo-passwords")
    with serving(own_path, *options, tokens="") as (url, _):
        _, challenge = post(url, INITIALIZE, Host="flow.test", Origin="https://flow.test")
        where = "https://flow.test/.well-known/oauth-protected-resource/mcp"
        assert f'resource_metadata="{where}"' in challenge
        http = httpx2.Client(base_url=url, headers={"Host": "flow.test"})
        resource = http.get(urlsplit(where).path).json()
        assert resource["resource"] == "https://flow.test/mcp"
        assert resource["authorization_servers"] == ["https://flow.test"]
        server = http.get("/.well-known/oauth-authorization-server").json()
        assert server["issuer"] == "https://flow.test"
        assert server["authorization_endpoint"] == "https://flow.test/authorize"
        visitor = Visitor(url)
        assert visitor.ask().headers["location"].startswith("https://flow.test/sign-in?")
        token = {"Authorization": f"Bearer {visitor.sign_in()['access_token']}"}
        for origin, status in (
            ("https://flow.test", 200),
            ("http://flow.test", 403),
            ("https://example.com", 403),
        ):
            assert post(url, INITIALIZE, **token, Host="flow.test", Origin=origin)[0] == status


def test_a_name_without_its_www_is_refused_and_not_redirected(own_path: Location) -> None:
    options = ("--public-url", "https://www.flow.test")
    with serving(own_path, *options, tokens="") as (url, _):
        http = httpx2.Client(base_url=url, headers={"Host": "flow.test"})
        assert [http.get(place).status_code for place in ("/sign-in", "/health")] == [400, 400]


@pytest.fixture
def network_address() -> str:
    """An address of this machine that others can reach. Nothing is sent to find it."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            pytest.skip("this machine is not in a network")
        address: str = probe.getsockname()[0]
    return address


def output(path: Location, *options: str, tokens: str = "") -> str:
    """What a server says when it has started, without the lines that `serving` reads."""
    with serving(path, *options, tokens=tokens) as (_, process):
        assert process.stdout is not None
        process.terminate()
        return process.stdout.read()


@pytest.mark.parametrize("every_address", [False, True])
def test_without_tls_nobody_signs_in_over_the_network(
    own_path: Location, tmp_path: Path, network_address: str, every_address: bool
) -> None:
    """Judged by the output, because a machine may not let programs connect to this address."""
    host = OPEN_TO_ALL if every_address else ("--host", network_address)
    refused = flowforge(tmp_path, "serve-http", *host, "--port", "0")
    assert refused.returncode != 0 and "Traceback" not in refused.stderr
    assert "--public-url https://" in refused.stderr and "FLOWFORGE_TOKENS" in refused.stderr

    assert "Sign-in is off" in output(own_path, *host, tokens="dana=a-token")
    behind_a_proxy = output(own_path, *host, "--public-url", "https://flow.test")
    assert "Sign-in: clients have to use https://flow.test/mcp" in behind_a_proxy


def test_the_output_says_whether_the_demo_password_is_accepted(own_path: Location) -> None:
    assert "demo password is accepted" in output(own_path)
    assert "demo password is refused" in output(own_path, *IN_A_CONTAINER)
    accepted = output(own_path, *IN_A_CONTAINER, "--demo-passwords")
    assert "demo password is accepted" in accepted and DEMO_PASSWORD not in accepted


@pytest.mark.parametrize(
    "address",
    [
        "http://flow.test",
        "https://flow.test/base",
        "https://flow.test?x=1",
        "https://user@flow.test",
        "https://[::1]",
        "https://flow.test:port",
        "https://",
        "flow.test",
    ],
)
def test_a_public_address_that_would_not_work_is_refused(tmp_path: Path, address: str) -> None:
    result = flowforge(tmp_path, "serve-http", "--public-url", address)
    assert result.returncode != 0
    assert "is not an https address without a path" in " ".join(result.stderr.split())


def test_the_commands_list_the_sign_ins_and_reset_clears_them(own_path: Location) -> None:
    def command(*words: str) -> subprocess.CompletedProcess[str]:
        return flowforge(Path(__file__).parent, *words, **environment(own_path))

    set_password(own_path, "maya", OWN_PASSWORD)
    with serving(own_path, tokens="") as (url, _):
        visitor = Visitor(url, name="Lab\x1b[31m notebook")
        tokens = visitor.sign_in()
        visitor.submit("nobody-by-this-name", "wrong")
        visitor.http.post(
            "/revoke", data={"token": tokens["access_token"], "client_id": visitor.client_id}
        )
        listed = command("sign-ins").stdout.splitlines()
        assert [re.split(r"  +", line)[1:] for line in listed] == [
            ["dana", "Lab [31m notebook", "signed out"],
            ["(no such user)", "Lab [31m notebook", "sign-in failed"],
            ["dana", "Lab [31m notebook", "signed in"],
        ]
        assert len(command("sign-ins", "--limit", "1").stdout.splitlines()) == 1

        tokens = visitor.sign_in()
        assert command("reset").returncode == 0
        assert command("sign-ins").stdout == ""
        again = Visitor(url)
        assert not again.works(tokens)
        assert again.submit("maya").status_code == 303


@pytest.mark.sqlite(reason="PostgreSQL has no files from older code")
def test_an_older_database_file_opens_and_keeps_its_requests(own_path: Location) -> None:
    schema = json.loads((Path(__file__).parent / "stored_schema.json").read_text("utf-8"))
    new = {"passwords", "oauth_clients", "sign_ins", "sign_in_tokens", "sign_in_events"}
    older = [statement for name, statement in schema.items() if name not in new]
    assert len(older) == len(schema) - 5
    older.sort(key=lambda statement: not statement.startswith("CREATE TABLE"))  # then the index
    execute(own_path, *older, "INSERT INTO processes VALUES ('kept', 'Kept', NULL)")
    with serving(own_path, tokens="") as (url, _):
        visitor = Visitor(url)
        assert visitor.works(visitor.sign_in())
    with connected(own_path) as conn:
        assert conn.execute("SELECT key FROM processes").fetchall() == [("kept",)]
