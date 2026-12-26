"""Who is told that a resource has changed, by which calls, and what it costs to find out.

To see that a notice does not come, a last change makes one that has to come. Whatever should not
have been told is missing before it.
"""

import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any

import anyio
import pytest
from anyio import to_thread
from databases import Location, NewDatabase, execute
from definitions import PURCHASE, purchase
from mcp import Client, MCPError, types
from mcp.client.subscriptions import ListenNotSupportedError, Subscription, SubscriptionLost
from mcp.server.subscriptions import ResourceUpdated
from office import Office, signed_in
from test_cli import data, server
from test_query_plans import statements
from test_resources import (
    ADMIN,
    APPLICANT,
    APPROVER,
    HIDDEN,
    INBOX,
    PROCESSES,
    PUBLISHED,
    READERS,
    REQUEST,
    SCHEMA,
    TIMELINE,
    TRANSPORTS,
    UNRELATED,
    USERS,
    clients,
    filled,
)
from test_sign_in import Visitor, expire
from test_web_server import FORM, connect, serving

from flowforge import subscriptions
from flowforge.seed import USERS as EVERYBODY
from flowforge.store import Store, Tx, feed

__all__ = ["filled"]  # a fixture

pytestmark = pytest.mark.anyio

PATIENCE = 10  # seconds, for a notice that has to come
INBOXES = {user.id: INBOX.replace("maya", user.id) for user in EVERYBODY}


def inboxes(*users: str) -> set[str]:
    return {INBOXES[user] for user in users}


@asynccontextmanager
async def following(client: Client, *uris: str) -> AsyncIterator[Subscription]:
    async with client.listen(resource_subscriptions=uris) as subscription:
        yield subscription


async def act(change: Callable[..., Any], *arguments: Any, **more: Any) -> Any:
    """People act through servers of their own, so every notice is about a change by another one."""
    return await to_thread.run_sync(partial(change, *arguments, **more))


async def next_uri(subscription: Subscription) -> str:
    with anyio.fail_after(PATIENCE):
        event = await anext(subscription)
    assert isinstance(event, ResourceUpdated)
    return event.uri


async def told_until(subscription: Subscription, last: str) -> set[str]:
    told: set[str] = set()
    while (uri := await next_uri(subscription)) != last:
        told.add(uri)
    return told


async def told(office: Office, subscription: Subscription) -> set[str]:
    """What came before the notice of a new process, which everyone may see."""
    await act(office.publish, purchase() | {"key": "last_change"})
    return await told_until(subscription, PROCESSES)


# --- Who may follow what ---


@TRANSPORTS
async def test_a_user_can_follow_what_they_can_read_and_nothing_else(
    filled: Office, transport: str
) -> None:
    missing = [uri for _, uri in HIDDEN]
    odd = [f"{REQUEST}/", REQUEST.replace("-", "%2D"), REQUEST.lower(), "flowforge://", "no uri"]
    async with clients(filled.store, transport, "auto") as desk:
        for user, client in desk.items():
            async with following(client, *READERS, *missing, *odd) as subscription:
                honored = subscription.honored.resource_subscriptions
            assert honored == [uri for uri, readers in READERS.items() if user in readers]


async def test_every_resource_can_be_followed(store: Store) -> None:
    async with clients(store, "in process", "auto", (APPLICANT,)) as one:
        fixed = (await one[APPLICANT].list_resources()).resources
        templates = (await one[APPLICANT].list_resource_templates()).resource_templates
    listed = {str(resource.uri) for resource in fixed}
    listed |= {template.uri_template for template in templates}
    assert listed == subscriptions.CHECKS.keys()


@TRANSPORTS
async def test_following_does_not_tell_what_is_hidden_from_what_does_not_exist(
    filled: Office, transport: str
) -> None:
    async with clients(filled.store, transport, "auto") as desk:
        for hidden, missing in HIDDEN:
            for user in set(USERS) - READERS[hidden]:
                async with (
                    following(desk[user], hidden) as one,
                    following(desk[user], missing) as two,
                ):
                    assert one.honored == two.honored == types.SubscriptionFilter()


@TRANSPORTS
async def test_a_uri_that_is_sent_many_times_is_followed_once(
    filled: Office, transport: str
) -> None:
    async with clients(filled.store, transport, "auto", (APPROVER,)) as one:
        repeated = [REQUEST, INBOX, REQUEST] * subscriptions.MOST_URIS
        async with following(one[APPROVER], *repeated, PROCESSES) as subscription:
            assert subscription.honored.resource_subscriptions == [REQUEST, INBOX, PROCESSES]
            await act(filled.ok, "dana", "remind_approvers", instance_id="REQ-0001")
            assert {await next_uri(subscription) for _ in range(2)} == {REQUEST, INBOX}
            assert await told(filled, subscription) == set()


@TRANSPORTS
async def test_a_stream_follows_only_so_many_uris(filled: Office, transport: str) -> None:
    """Those that the user may not read count too, so the refusal tells nothing about them."""
    most = subscriptions.MOST_URIS
    missing = [f"flowforge://requests/REQ-{number}" for number in range(5000, 5000 + most)]
    async with clients(filled.store, transport, "auto", (APPROVER,)) as one:
        async with following(one[APPROVER], REQUEST, *missing[1:]) as subscription:
            assert subscription.honored.resource_subscriptions == [REQUEST]
        with pytest.raises(MCPError) as caught:
            async with following(one[APPROVER], REQUEST, *missing):
                pass
        assert caught.value.error.code == types.INVALID_PARAMS
        assert f"at most {most} URIs" in caught.value.error.message
        assert f"has {most + 1}" in caught.value.error.message
        async with following(one[APPROVER], REQUEST) as subscription:  # nothing else is lost
            assert subscription.honored.resource_subscriptions == [REQUEST]


# --- What a change tells ---


async def test_every_step_of_a_request_tells_those_whom_it_concerns(countersigned: Office) -> None:
    """REQ-0001 waits for both fiona and frank, and REQ-0002 for maya."""
    office = countersigned
    await act(office.buy)
    second = {uri.replace("0001", "0002") for uri in (REQUEST, TIMELINE)}
    first = {REQUEST, TIMELINE}
    remind = partial(office.ok, "dana", "remind_approvers", instance_id="REQ-0001")
    steps: list[tuple[Callable[[], object], set[str]]] = [
        (partial(office.transfer, "fiona", "marcus"), first | inboxes("fiona", "marcus")),
        (remind, first | inboxes("frank", "marcus")),
        (partial(office.reject, "frank", "Too much"), first | inboxes("frank", "marcus")),
        (office.resubmit, first | inboxes("frank", "marcus")),
        (partial(office.approve, "marcus"), first | inboxes("marcus")),
        (partial(office.approve, "frank"), first | inboxes("frank")),
        (partial(office.approve, "maya", "REQ-0002"), second | inboxes("maya", "fiona", "frank")),
        (office.buy, inboxes("maya")),  # nobody could follow REQ-0003 yet
    ]
    async with clients(office.store, "in process", "auto", (ADMIN,)) as one:
        async with following(one[ADMIN], *first, *second, *INBOXES.values()) as subscription:
            for step, expected in steps:
                await act(step)
                seen: set[str] = set()
                while seen != expected:
                    seen.add(await next_uri(subscription))
                    assert seen <= expected


async def test_whoever_could_have_decided_is_told_that_a_task_is_gone(office: Office) -> None:
    """One approval of two is enough here, and the event names only the one who gave it."""
    await act(office.buy)
    await act(office.approve, "maya")
    async with clients(office.store, "in process", "auto", ("fiona",)) as one:
        async with following(one["fiona"], INBOXES["fiona"], PROCESSES) as subscription:
            await act(office.approve, "frank")
            assert await told(office, subscription) == inboxes("fiona")


async def test_a_process_tells_when_a_version_changes(filled: Office) -> None:
    draft = PUBLISHED.replace("/1", "/2")
    async with clients(filled.store, "in process", "auto", (ADMIN, APPLICANT)) as desk:
        async with (
            following(desk[ADMIN], draft, PUBLISHED, PROCESSES, SCHEMA) as admin,
            following(desk[APPLICANT], draft, PUBLISHED, PROCESSES, SCHEMA) as applicant,
        ):
            change = {"process_key": PURCHASE, "definition": purchase(9000)}
            await act(filled.ok, "alice", "update_process_draft", **change)
            assert await next_uri(admin) == draft
            await act(filled.ok, "alice", "publish_process", process_key=PURCHASE)
            assert await told_until(admin, PROCESSES) == {draft}
            assert await told_until(applicant, PROCESSES) == set()


async def test_what_changes_nothing_tells_nothing(filled: Office) -> None:
    form = {"process_key": PURCHASE, "form": FORM}
    start = partial(filled.ok, "dana", "start_process_instance", **form, idempotency_key="k")
    await act(start)
    task_id = await act(filled.task, "maya", "REQ-0001")
    async with clients(filled.store, "in process", "auto", (ADMIN,)) as one:
        everything = (REQUEST, TIMELINE, *INBOXES.values(), PUBLISHED, PROCESSES)
        async with following(one[ADMIN], *everything) as subscription:
            # A rehearsal that is rolled back. The token and the audit row are stored.
            asked = partial(filled.call, "maya", "approve_request", tokens=True, task_id=task_id)
            await act(asked)
            await act(filled.refused, "dana", "approve_request", "NOT_ASSIGNEE", task_id=task_id)
            await act(filled.show, "dana")
            await act(filled.ok, "dana", "simulate_request", **form)
            await act(start)
            assert await told(filled, subscription) == set()


# --- Who has lost sight of it since ---


async def test_the_giver_of_a_task_still_follows_the_request_but_has_an_empty_inbox(
    filled: Office,
) -> None:
    """Whoever had a task on a request can read it for good, so a transfer hides nothing."""
    async with clients(filled.store, "in process", "auto", (APPROVER,)) as one:
        async with following(one[APPROVER], REQUEST, INBOX, PROCESSES) as subscription:
            await act(filled.transfer, "maya", "marcus")
            assert {await next_uri(subscription) for _ in range(2)} == {REQUEST, INBOX}
            await act(filled.approve, "marcus")
            assert await told(filled, subscription) == {REQUEST}


async def test_who_may_no_longer_read_a_request_is_not_told_that_it_changes(
    filled: Office,
) -> None:
    def set_role(role: str) -> None:
        execute(filled.path, f"UPDATE users SET roles = '[\"{role}\"]' WHERE id = '{UNRELATED}'")

    followed = (REQUEST, TIMELINE, INBOX, PROCESSES)
    set_role("admin")
    async with clients(filled.store, "http", "auto", (UNRELATED,)) as one:
        async with following(one[UNRELATED], *followed) as subscription:
            assert subscription.honored.resource_subscriptions == list(followed)
            await act(filled.ok, "dana", "remind_approvers", instance_id="REQ-0001")
            assert {await next_uri(subscription) for _ in range(3)} == {REQUEST, TIMELINE, INBOX}
            set_role("it")
            await act(filled.approve, "maya")
            assert await told(filled, subscription) == set()


@pytest.fixture(scope="module")
def signing_in(
    tmp_path_factory: pytest.TempPathFactory, new_database: NewDatabase
) -> Iterator[tuple[str, Location]]:
    path = new_database(tmp_path_factory.mktemp("signing-in"))
    with serving(path) as (url, _):
        Office(path).publish(purchase())
        yield url, path


@pytest.mark.parametrize(("end", "user"), [("sign out", "dana"), ("expire", "maya")])
async def test_a_subscription_ends_with_the_sign_in_that_opened_it(
    signing_in: tuple[str, Location], end: str, user: str
) -> None:
    url, path = signing_in

    def leave(visitor: Visitor, tokens: dict[str, Any]) -> None:
        if end == "expire":
            expire(path, user, "access")
        else:
            form = {"client_id": visitor.client_id, "token": tokens["access_token"]}
            assert visitor.http.post("/revoke", data=form).status_code == 200

    visitor = await to_thread.run_sync(Visitor, url)
    tokens = await to_thread.run_sync(visitor.sign_in, user)
    async with signed_in(f"{url}/mcp", tokens["access_token"]) as client:
        async with following(client, PROCESSES) as subscription:
            await act(leave, visitor, tokens)
            office = await to_thread.run_sync(Office, path)
            await act(office.publish, purchase() | {"key": f"after_{user}"})
            with pytest.raises(SubscriptionLost) as lost:
                await next_uri(subscription)
    assert isinstance(lost.value.__cause__, MCPError)
    assert "Subscribe again with a new token" in lost.value.__cause__.error.message


@pytest.mark.parametrize("is_signed_in", [True, False])
@pytest.mark.parametrize("may_read", [True, False])
async def test_a_change_of_something_hidden_is_not_told_whatever_became_of_the_token(
    signing_in: tuple[str, Location], may_read: bool, is_signed_in: bool
) -> None:
    """Not by a notice, and not by the error that ends a subscription either."""
    url, path = signing_in
    office = await to_thread.run_sync(Office, path)
    request = REQUEST.replace("REQ-0001", await act(office.buy))
    execute(path, f"UPDATE users SET roles = '[\"admin\"]' WHERE id = '{UNRELATED}'")
    visitor = await to_thread.run_sync(Visitor, url)
    ines, dana = [
        (await to_thread.run_sync(visitor.sign_in, user))["access_token"]
        for user in (UNRELATED, APPLICANT)
    ]
    async with (
        signed_in(f"{url}/mcp", ines) as client,
        signed_in(f"{url}/mcp", dana) as witness,
        following(client, request) as subscription,
        following(witness, request) as seen_by_dana,
    ):
        assert subscription.honored.resource_subscriptions == [request]
        if not may_read:
            execute(path, f"UPDATE users SET roles = '[\"it\"]' WHERE id = '{UNRELATED}'")
        if not is_signed_in:
            expire(path, UNRELATED, "access")
        await act(office.ok, "dana", "remind_approvers", instance_id=request.split("/")[-1])
        assert await next_uri(seen_by_dana) == request
        if not may_read:
            with pytest.raises(TimeoutError), anyio.fail_after(0.3):
                await anext(subscription)
        elif is_signed_in:
            assert await next_uri(subscription) == request
        else:
            with pytest.raises(SubscriptionLost):
                await next_uri(subscription)


# --- How changes are found ---


class WatchedStore(Store):
    """Counts the watchers, and how often they look. While it is blind, they see no change, as
    between two looks. While it is broken, nothing can be read."""

    opened = closed = looks = 0
    is_blind = is_broken = False

    @contextmanager
    def read(self) -> Iterator[Tx]:
        if self.is_broken:
            raise OSError("disk trouble")
        with super().read() as tx:
            yield tx

    @contextmanager
    def watch(self) -> Iterator[Callable[[], bool]]:
        self.opened += 1
        with super().watch() as changed:

            def look() -> bool:
                self.looks += 1
                return not self.is_blind and changed()

            try:
                yield look
            finally:
                self.closed += 1

    async def looked(self, times: int) -> None:
        enough = self.looks + times
        with anyio.fail_after(PATIENCE):
            while self.looks < enough:
                await anyio.sleep(0.001)

    async def left_alone(self) -> None:
        with anyio.fail_after(PATIENCE):
            while self.closed < self.opened:
                await anyio.sleep(0.001)


@pytest.fixture
def watched(filled: Office, monkeypatch: pytest.MonkeyPatch) -> WatchedStore:
    monkeypatch.setattr(feed, "POLL_SECONDS", 0.005)
    return WatchedStore(filled.path)


@pytest.mark.sqlite(reason="there, a commit in any other database of the server counts too")
async def test_an_idle_server_asks_no_table(watched: WatchedStore) -> None:
    async with clients(watched, "in process", "auto", (APPROVER,)) as one:
        maya = one[APPROVER]
        await maya.list_tools()
        nothing_readable = REQUEST.replace("0001", "0777")
        async with maya.listen(tools_list_changed=True), following(maya, nothing_readable):
            await maya.list_tools()
        assert watched.opened == 0, "nobody follows anything"

        async with following(maya, REQUEST):
            await watched.looked(3)  # the first look reads the log once
            with statements() as seen:
                await watched.looked(20)
            assert seen == []
        await watched.left_alone()
        assert watched.opened == 1


async def test_the_streams_of_a_server_share_one_watcher(
    filled: Office, watched: WatchedStore
) -> None:
    async with clients(watched, "http", "auto", (APPROVER, APPLICANT)) as desk:
        async with (
            following(desk[APPLICANT], REQUEST) as one,
            following(desk[APPROVER], REQUEST) as two,
        ):
            await act(filled.approve, "maya")
            assert [await next_uri(one), await next_uri(two)] == [REQUEST, REQUEST]
            assert watched.opened == 1


async def test_the_next_stream_takes_over_the_watcher_and_misses_nothing(
    filled: Office, watched: WatchedStore
) -> None:
    async with clients(watched, "in process", "auto", (APPROVER,)) as one:
        first, second = (following(one[APPROVER], REQUEST) for _ in range(2))
        await first.__aenter__()
        async with second as subscription:
            await watched.looked(3)
            await first.__aexit__(None, None, None)
            await act(filled.approve, "maya")
            assert await next_uri(subscription) == REQUEST
            assert watched.opened == 2


async def test_a_stream_that_follows_nothing_does_not_keep_old_changes_for_the_next_one(
    filled: Office, watched: WatchedStore
) -> None:
    async with clients(watched, "http", "auto", (UNRELATED, APPROVER, APPLICANT)) as desk:
        async with following(desk[UNRELATED], REQUEST.replace("0001", "9999")) as nothing:
            assert nothing.honored == types.SubscriptionFilter()
            async with following(desk[APPROVER], REQUEST):
                await watched.looked(3)
            await watched.left_alone()
            await act(filled.approve, "maya")
            async with following(desk[APPLICANT], REQUEST, PROCESSES) as subscription:
                assert await told(filled, subscription) == set()


async def test_who_joins_others_is_not_told_what_changed_before(
    filled: Office, watched: WatchedStore
) -> None:
    async with clients(watched, "http", "auto", (APPROVER, APPLICANT)) as desk:
        async with following(desk[APPROVER], REQUEST, PROCESSES) as first:
            await watched.looked(3)
            watched.is_blind = True
            await act(filled.approve, "maya")
            async with following(desk[APPLICANT], REQUEST, PROCESSES) as second:
                watched.is_blind = False
                assert await told(filled, second) == set()
                assert await told_until(first, PROCESSES) == {REQUEST}


async def test_nothing_is_told_before_the_commit(filled: Office, watched: WatchedStore) -> None:
    async with clients(watched, "in process", "auto", (ADMIN,)) as one:
        async with following(one[ADMIN], REQUEST) as subscription:
            with filled.store.write() as tx:
                tx.connection().exec_driver_sql(
                    "INSERT INTO audit_log (at, actor_id, tool, target_type, target_id, outcome) "
                    "SELECT at, actor_id, 'remind_approvers', target_type, target_id, outcome "
                    "FROM audit_log WHERE tool = 'start_process_instance'"
                )
                await watched.looked(20)
                with pytest.raises(TimeoutError), anyio.fail_after(0.05):
                    await anext(subscription)
            assert await next_uri(subscription) == REQUEST


async def test_a_change_during_a_failure_is_told_afterwards(
    filled: Office, watched: WatchedStore, caplog: pytest.LogCaptureFixture
) -> None:
    async with clients(watched, "in process", "auto", (APPROVER,)) as one:
        async with following(one[APPROVER], REQUEST) as subscription:
            await watched.looked(3)
            watched.is_broken = True
            await act(filled.approve, "maya")
            await watched.looked(20)
            watched.is_broken = False  # and nobody commits anything from here on
            assert await next_uri(subscription) == REQUEST
    logged = [record for record in caplog.records if "Changes could not be read" in record.message]
    assert len(logged) == 1


async def test_a_reset_does_not_silence_what_comes_after_it(filled: Office) -> None:
    async with clients(filled.store, "in process", "auto", (APPLICANT,)) as one:
        async with following(one[APPLICANT], PROCESSES) as subscription:
            await act(filled.store.reset)
            await act(filled.publish, purchase())
            assert await next_uri(subscription) == PROCESSES


async def test_a_reset_is_noticed_when_new_rows_have_reached_the_old_ids(
    office: Office, watched: WatchedStore
) -> None:
    """Everything that is followed and still readable counts as changed."""
    everything = (SCHEMA, PROCESSES, PUBLISHED, REQUEST, TIMELINE, INBOX)
    await act(office.store.reset)
    await act(office.publish, purchase())
    await act(office.buy)
    async with clients(watched, "in process", "auto", (ADMIN,)) as one:
        async with following(one[ADMIN], *everything) as subscription:
            assert subscription.honored.resource_subscriptions == list(everything)
            await watched.looked(3)
            watched.is_blind = True
            await act(office.store.reset)
            await act(office.publish, purchase())
            for _ in range(2):
                await act(office.buy)
            watched.is_blind = False
            assert {await next_uri(subscription) for _ in everything} == set(everything)


async def test_a_reset_tells_nothing_about_what_is_gone(
    filled: Office, watched: WatchedStore
) -> None:
    async with clients(watched, "in process", "auto", (APPLICANT,)) as one:
        async with following(one[APPLICANT], REQUEST, TIMELINE, PROCESSES) as subscription:
            await act(filled.store.reset)
            assert await told_until(subscription, PROCESSES) == set()


# --- Real processes, and clients of the older protocol ---


async def test_a_change_in_one_process_reaches_a_client_of_another_within_a_second(
    office: Office,
) -> None:
    async with (
        Client(server(office.path, "dana")) as dana,
        Client(server(office.path, "maya")) as maya,
        following(maya, INBOX) as subscription,
    ):
        for _ in range(3):
            await data(dana, "start_process_instance", process_key=PURCHASE, form=FORM)
            answered = time.monotonic()
            assert await next_uri(subscription) == INBOX
            assert time.monotonic() - answered < 1


async def test_the_http_server_stops_while_a_client_follows_something(path: Path) -> None:
    with serving(path) as (url, process):
        with suppress(Exception):  # the client loses its server
            async with connect(url, "dana") as dana, following(dana, PROCESSES):
                process.terminate()
                await to_thread.run_sync(partial(process.wait, timeout=8))
        assert process.poll() is not None


@pytest.mark.filterwarnings("ignore:resources/subscribe is removed")
@TRANSPORTS
async def test_an_older_client_is_told_that_it_cannot_subscribe(
    filled: Office, transport: str
) -> None:
    async with clients(filled.store, transport, "legacy", (APPLICANT,)) as one:
        dana = one[APPLICANT]
        offered = dana.server_capabilities
        assert offered.resources and offered.prompts and offered.tools
        assert not offered.resources.subscribe and not offered.resources.list_changed
        assert not offered.prompts.list_changed and not offered.tools.list_changed
        with pytest.raises(MCPError) as caught:
            await dana.session.subscribe_resource(REQUEST)
        assert caught.value.error.code == types.METHOD_NOT_FOUND
        with pytest.raises(ListenNotSupportedError):
            async with following(dana, REQUEST):
                pass
