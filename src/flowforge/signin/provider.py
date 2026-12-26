"""The authorization server that the endpoints of the SDK call, and what the sign-in page does."""

import hashlib
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode

from anyio import CapacityLimiter, Lock
from anyio.to_thread import run_sync
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, ValidationError

from flowforge.core.directory import UserId
from flowforge.core.text import readable_name
from flowforge.identity import FixedTokens
from flowforge.signin.clients import PublicClient, check_addresses, public_client
from flowforge.signin.memory import Expiring, Tries
from flowforge.signin.passwords import is_right
from flowforge.store import (
    ClientRecord,
    SignInEvent,
    SignInRecord,
    SignInToken,
    Store,
    StoreBusy,
    Tx,
    end_sign_ins,
    find_client,
    find_token,
    insert_client,
    insert_sign_in,
    insert_sign_in_event,
    insert_tokens,
    is_open,
    load_directory,
    load_passwords,
    lock_sign_ins,
    mark_token_used,
)

ACCESS_LIFETIME = timedelta(hours=1)
REFRESH_LIFETIME = timedelta(days=30)
CODE_LIFETIME = timedelta(minutes=1)
SPENT_CODE_LIFETIME = timedelta(hours=1)  # a spent code is remembered, to notice its second use
REQUEST_LIFETIME = timedelta(minutes=10)
MAX_REQUESTS = 1000
MAX_CODES = 1000
MAX_WAITING_CHECKS = 32
MAX_STATE_LENGTH = 4000
CHALLENGE_LENGTH = 43  # of a SHA-256 in base64url

Reason = Literal["wrong", "wait", "busy", "expired"]


class Refused(Exception):
    """The person stays on the page and is told why."""

    def __init__(self, reason: Reason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class SignInRequest:
    """A client that waits for a person. The browser only gets a random id for it."""

    client: OAuthClientInformationFull
    params: AuthorizationParams
    lock: Lock = field(default_factory=Lock)
    # The user, or None after a refusal, and where they were sent. A double click gets it again.
    answer: tuple[UserId | None, str] | None = None

    @property
    def return_address(self) -> str:
        return str(self.params.redirect_uri)

    def back(self, **result: str) -> str:
        return construct_redirect_uri(self.return_address, **result, state=self.params.state)


class Code(AuthorizationCode):
    sign_in_id: str
    is_spent: bool = False


def _utc_now() -> datetime:
    return datetime.now(UTC)


class SignIn(OAuthAuthorizationServerProvider[Code, RefreshToken, AccessToken]):
    """`origin` is how clients reach this server. Tokens are only good for its /mcp."""

    def __init__(
        self,
        store: Store,
        origin: str,
        *,
        demo_passwords: bool,
        fixed_tokens: FixedTokens | None = None,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.origin = origin
        self.resource = f"{origin}/mcp"
        self._store = store
        self._demo_passwords = demo_passwords
        self._fixed_tokens = fixed_tokens
        self._now = now
        self._requests = Expiring[SignInRequest](REQUEST_LIFETIME, MAX_REQUESTS, now)
        self._codes = Expiring[Code](SPENT_CODE_LIFETIME, MAX_CODES, now)
        self._tries = Tries(now)
        self._hashing = CapacityLimiter(4)  # each one takes 16 MB and a processor

    @contextmanager
    def _writing(self) -> Iterator[Tx]:
        with self._store.write() as tx:
            lock_sign_ins(tx)
            yield tx

    # --- Clients ---

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """The SDK sends `client_info` back afterwards, so the client learns what was changed."""
        addresses = check_addresses(client_info.redirect_uris or [])
        client_info.client_name = readable_name(client_info.client_name)
        client_info.token_endpoint_auth_method = "none"
        client_info.client_secret = None
        client_info.client_secret_expires_at = None
        client_info.grant_types = ["authorization_code", "refresh_token"]
        client_info.scope = None
        client = ClientRecord(
            client_info.client_id, client_info.client_name, addresses, self._now()
        )

        def save() -> None:
            with self._writing() as tx:
                insert_client(tx, client)

        await run_sync(save)

    async def get_client(self, client_id: str) -> PublicClient | None:
        def load() -> ClientRecord | None:
            with self._store.read() as tx:
                return find_client(tx, client_id)

        record = await run_sync(load)
        return public_client(record) if record else None

    # --- A person signs in ---

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource and not self._is_this_server(params.resource):
            raise AuthorizeError("invalid_target", f"This server only signs in to {self.resource}.")
        if len(params.code_challenge) != CHALLENGE_LENGTH:
            raise AuthorizeError("invalid_request", "code_challenge is not a SHA-256 in base64url.")
        if len(params.state or "") > MAX_STATE_LENGTH:
            # Without the state, because it would only make the address longer.
            raise AuthorizeError("invalid_request", "state is too long.")
        request_id = secrets.token_urlsafe(32)
        self._requests.put(request_id, SignInRequest(client, params))
        return f"{self.origin}/sign-in?{urlencode({'request': request_id})}"

    def request(self, request_id: str) -> SignInRequest | None:
        """One that still waits for an answer."""
        request = self._requests.get(request_id)
        return request if request and request.answer is None else None

    async def deny(self, request_id: str) -> str:
        """Returns where to send the browser. Raises Refused."""
        request = self._requests.get(request_id)
        if request is None:
            raise Refused("expired")
        async with request.lock:
            if request.answer is None:
                request.answer = None, request.back(error="access_denied")
            return _answer_for(None, request)

    async def allow(self, request_id: str, name: str, password: str) -> str:
        """Returns where to send the browser. Raises Refused."""
        request = self._requests.get(request_id)
        if request is None:
            raise Refused("expired")
        async with request.lock:
            try:
                user_id, stored = await self._check_password(request, name, password)
                if request.answer is None:
                    code = await self._start(request, user_id, stored)
                    request.answer = user_id, request.back(code=code)
            except StoreBusy as error:
                raise Refused("busy") from error
            return _answer_for(user_id, request)

    async def _check_password(
        self, request: SignInRequest, name: str, password: str
    ) -> tuple[UserId, str | None]:
        """The user, and the stored password that was matched."""

        def look_up() -> tuple[UserId | None, str | None]:
            with self._store.read() as tx:
                user = load_directory(tx).users.get(UserId(name))
                return (user.id, load_passwords(tx).get(user.id)) if user else (None, None)

        def check() -> bool:
            demo_counts = self._demo_passwords and user_id is not None
            return is_right(password, stored, demo_counts=demo_counts)

        user_id, stored = await run_sync(look_up)
        if self._hashing.statistics().tasks_waiting >= MAX_WAITING_CHECKS:
            raise Refused("busy")  # a flood of tries must not keep everybody else waiting
        if not self._tries.admit(name):
            raise Refused("wait")
        if not await run_sync(check, limiter=self._hashing) or user_id is None:
            await run_sync(self._record_failure, user_id, request.client.client_name)
            raise Refused("wrong")
        self._tries.clear(name)
        return user_id, stored

    def _record_failure(self, user_id: UserId | None, client_name: str | None) -> None:
        with self._writing() as tx:
            insert_sign_in_event(tx, SignInEvent(self._now(), user_id, client_name, "failed"))

    async def _start(self, request: SignInRequest, user_id: UserId, stored: str | None) -> str:
        """The sign-in begins here and not at the exchange, so a new password ends it as well."""
        client, params, now = request.client, request.params, self._now()
        sign_in_id = secrets.token_hex(16)

        def save() -> None:
            with self._writing() as tx:
                if load_passwords(tx).get(user_id) != stored:
                    raise Refused("wrong")  # it was changed while the old one was being checked
                if find_client(tx, client.client_id) is None:
                    raise Refused("expired")  # too many others have registered since
                insert_sign_in(
                    tx, SignInRecord(sign_in_id, user_id, client.client_id, self.resource, now)
                )
                insert_sign_in_event(tx, SignInEvent(now, user_id, client.client_name, "signed_in"))

        await run_sync(save)
        code = Code(
            code=secrets.token_urlsafe(32),
            scopes=[],
            expires_at=(now + CODE_LIFETIME).timestamp(),
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=self.resource,
            subject=user_id,
            sign_in_id=sign_in_id,
        )
        self._codes.put(code.code, code)
        return code.code

    # --- Codes and tokens ---

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Code | None:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id:
            return None
        if code.is_spent:
            await run_sync(self._end, code.sign_in_id)
            return None
        return code

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: Code
    ) -> OAuthToken:
        def exchange() -> OAuthToken | None:
            with self._writing() as tx:
                return self._issue(tx, authorization_code.sign_in_id)

        # Nothing is awaited between the look and the mark, so only one of two requests gets by.
        if authorization_code.is_spent:
            await run_sync(self._end, authorization_code.sign_in_id)
            raise TokenError("invalid_grant", "The code was used before. Sign in again.")
        authorization_code.is_spent = True
        try:
            tokens = await run_sync(exchange)
        except StoreBusy:
            authorization_code.is_spent = False  # nothing was issued, and the client tries again
            raise
        if tokens is None:
            raise TokenError("invalid_grant", "This sign-in has ended. Sign in again.")
        return tokens

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        """Also a used or expired one, because only the exchange can judge it safely."""

        def load() -> RefreshToken | None:
            with self._store.read() as tx:
                found = find_token(tx, _hash(refresh_token), "refresh")
            if found is None:
                return None
            _, sign_in = found
            if sign_in.client_id != client.client_id or sign_in.resource != self.resource:
                return None
            return RefreshToken(token=refresh_token, client_id=sign_in.client_id, scopes=[])

        return await run_sync(load)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        token_hash = _hash(refresh_token.token)

        def exchange() -> OAuthToken | None:
            with self._writing() as tx:
                found = find_token(tx, token_hash, "refresh")
                if found is None:
                    return None
                token, sign_in = found
                now = self._now()
                if token.used_at is None and token.expires_at <= now:
                    return None
                if not mark_token_used(tx, token_hash, now):
                    end_sign_ins(tx, "reused", now, sign_in_id=sign_in.id)
                    return None  # and not an exception, which would undo the line above
                return self._issue(tx, sign_in.id)

        tokens = await run_sync(exchange)
        if tokens is None:
            problem = "The refresh token has expired or was used before. Sign in again."
            raise TokenError("invalid_grant", problem)
        return tokens

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self._fixed_tokens and (fixed := await self._fixed_tokens.verify_token(token)):
            return fixed.model_copy(update={"resource": self.resource})

        def load() -> AccessToken | None:
            with self._store.read() as tx:
                found = find_token(tx, _hash(token), "access")
            if found is None:
                return None
            stored, sign_in = found
            # The SDK ties sessions to the client and the subject, so a refresh keeps the session.
            # It also compares the resource with the one of this server.
            return AccessToken(
                token=token,
                client_id=sign_in.client_id,
                subject=sign_in.user_id,
                scopes=[],
                resource=sign_in.resource,
                # An expired one still ends its sign-in at /revoke. The SDK refuses it elsewhere,
                # by its own clock, so this only says whether it has expired. It skips a 0.
                expires_at=1 if stored.expires_at <= self._now() else None,
            )

        return await run_sync(load)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def revoke() -> None:
            kind: Literal["access", "refresh"] = (
                "access" if isinstance(token, AccessToken) else "refresh"
            )
            with self._writing() as tx:
                if found := find_token(tx, _hash(token.token), kind):
                    end_sign_ins(tx, "signed_out", self._now(), sign_in_id=found[1].id)

        await run_sync(revoke)

    def _issue(self, tx: Tx, sign_in_id: str) -> OAuthToken | None:
        if not is_open(tx, sign_in_id):
            return None
        now = self._now()
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        new = [
            SignInToken(_hash(access), sign_in_id, "access", now + ACCESS_LIFETIME),
            SignInToken(_hash(refresh), sign_in_id, "refresh", now + REFRESH_LIFETIME),
        ]
        insert_tokens(tx, new, now)
        lifetime = int(ACCESS_LIFETIME.total_seconds())
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=lifetime)

    def _end(self, sign_in_id: str) -> None:
        with self._writing() as tx:
            end_sign_ins(tx, "reused", self._now(), sign_in_id=sign_in_id)

    def _is_this_server(self, resource: str) -> bool:
        """As the SDK compares it when the token is used."""
        try:
            asked = str(AnyHttpUrl(resource))
        except ValidationError:
            return False
        return asked.removesuffix("/") == str(AnyHttpUrl(self.resource)).removesuffix("/")


def _answer_for(user_id: UserId | None, request: SignInRequest) -> str:
    """Raises Refused when the request was already answered in another way."""
    assert request.answer is not None
    answered_by, address = request.answer
    if answered_by != user_id:
        raise Refused("expired")
    return address


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()
