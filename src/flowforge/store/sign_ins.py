"""Sign-in over HTTP: passwords, clients, sign-ins and their tokens. Secrets are only hashes."""

from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Literal

from sqlalchemy import and_, delete, insert, or_, select, update

from flowforge.core.directory import UserId
from flowforge.store.database import Tx
from flowforge.store.schema import (
    oauth_clients,
    passwords,
    sign_in_events,
    sign_in_tokens,
    sign_ins,
)

MAX_UNUSED_CLIENTS = 1000
MAX_FAILED_EVENTS = 1000

TokenKind = Literal["access", "refresh"]
SignInEventName = Literal["signed_in", "failed", "signed_out", "reused", "password_changed"]


@dataclass(frozen=True)
class ClientRecord:
    id: str
    name: str | None
    redirect_uris: list[str]
    registered_at: datetime


@dataclass(frozen=True)
class SignInRecord:
    id: str
    user_id: UserId
    client_id: str
    resource: str
    started_at: datetime
    ended_at: datetime | None = None


@dataclass(frozen=True)
class SignInToken:
    token_hash: str
    sign_in_id: str
    kind: TokenKind
    expires_at: datetime
    used_at: datetime | None = None


@dataclass(frozen=True)
class SignInEvent:
    at: datetime
    user_id: UserId | None
    client_name: str | None
    event: SignInEventName


# --- Passwords ---


def load_passwords(tx: Tx) -> dict[UserId, str]:
    """Only users with a password of their own."""
    return {row.user_id: row.scrypt for row in tx.execute(select(passwords))}


def replace_password(tx: Tx, user_id: UserId, scrypt: str, at: datetime) -> None:
    tx.execute(delete(passwords).where(passwords.c.user_id == user_id))
    tx.execute(insert(passwords).values(user_id=user_id, scrypt=scrypt, set_at=at))


# --- Clients ---


def insert_client(tx: Tx, client: ClientRecord) -> None:
    """Anyone can register a client, so only the newest of those without a sign-in are kept."""
    tx.execute(insert(oauth_clients).values(asdict(client)))
    unused = (
        select(oauth_clients.c.id)
        .where(oauth_clients.c.id.not_in(select(sign_ins.c.client_id)))
        .order_by(oauth_clients.c.registered_at.desc(), oauth_clients.c.id)
        .offset(MAX_UNUSED_CLIENTS)
    )
    tx.execute(delete(oauth_clients).where(oauth_clients.c.id.in_(unused)))


def find_client(tx: Tx, client_id: str) -> ClientRecord | None:
    row = tx.execute(select(oauth_clients).where(oauth_clients.c.id == client_id)).one_or_none()
    return ClientRecord(**row._asdict()) if row else None


# --- Sign-ins and their tokens ---


def insert_sign_in(tx: Tx, sign_in: SignInRecord) -> None:
    tx.execute(insert(sign_ins).values(asdict(sign_in)))


def is_open(tx: Tx, sign_in_id: str) -> bool:
    found = select(sign_ins.c.id).where(sign_ins.c.id == sign_in_id, sign_ins.c.ended_at.is_(None))
    return tx.scalar(found) is not None


def end_sign_ins(
    tx: Tx,
    event: SignInEventName,
    at: datetime,
    *,
    sign_in_id: str | None = None,
    user_id: UserId | None = None,
) -> None:
    """Of one sign-in or of one user. Those that have ended already stay as they are."""
    which = sign_ins.c.id == sign_in_id if user_id is None else sign_ins.c.user_id == user_id
    ended = tx.execute(
        update(sign_ins)
        .where(which, sign_ins.c.ended_at.is_(None))
        .values(ended_at=at)
        .returning(sign_ins.c.user_id, sign_ins.c.client_id)
    ).all()
    for row in ended:
        client = find_client(tx, row.client_id)
        name = client.name if client else None
        insert_sign_in_event(tx, SignInEvent(at, row.user_id, name, event))


def insert_tokens(tx: Tx, new: Sequence[SignInToken], at: datetime) -> None:
    """Also deletes the tokens that cannot matter any more.

    A used refresh token stays until its sign-in ends, because its second use has to be noticed.
    """
    ended = select(sign_ins.c.id).where(sign_ins.c.ended_at.is_not(None))
    expired = and_(sign_in_tokens.c.kind == "access", sign_in_tokens.c.expires_at <= at)
    tx.execute(delete(sign_in_tokens).where(or_(sign_in_tokens.c.sign_in_id.in_(ended), expired)))
    tx.execute(insert(sign_in_tokens), [asdict(token) for token in new])


def find_token(tx: Tx, token_hash: str, kind: TokenKind) -> tuple[SignInToken, SignInRecord] | None:
    """Not when the sign-in has ended. The caller checks the other times."""
    token = tx.execute(
        select(sign_in_tokens).where(
            sign_in_tokens.c.token_hash == token_hash, sign_in_tokens.c.kind == kind
        )
    ).one_or_none()
    if token is None:
        return None
    sign_in = tx.execute(select(sign_ins).where(sign_ins.c.id == token.sign_in_id)).one()
    if sign_in.ended_at is not None:
        return None
    return SignInToken(**token._asdict()), SignInRecord(**sign_in._asdict())


def mark_token_used(tx: Tx, token_hash: str, at: datetime) -> bool:
    """Whether this is its first use. One statement looks and marks, so of two uses at once only one
    is the first."""
    marked = tx.scalar(
        update(sign_in_tokens)
        .where(sign_in_tokens.c.token_hash == token_hash, sign_in_tokens.c.used_at.is_(None))
        .values(used_at=at)
        .returning(sign_in_tokens.c.token_hash)
    )
    return marked is not None


# --- The record of what happened ---


def insert_sign_in_event(tx: Tx, event: SignInEvent) -> None:
    """Anyone can fail, so only the newest failures are kept. Those with a name that does not exist
    are counted apart, because there is no limit to such names."""
    tx.execute(insert(sign_in_events).values(asdict(event)))
    if event.event == "failed":
        user_id = sign_in_events.c.user_id
        alike = user_id.is_(None) if event.user_id is None else user_id.is_not(None)
        failed = and_(sign_in_events.c.event == "failed", alike)
        newest = select(sign_in_events.c.id).where(failed).order_by(sign_in_events.c.id.desc())
        older = newest.offset(MAX_FAILED_EVENTS)
        tx.execute(delete(sign_in_events).where(sign_in_events.c.id.in_(older)))


def newest_sign_in_events(tx: Tx, limit: int) -> list[SignInEvent]:
    columns = [sign_in_events.c[field.name] for field in fields(SignInEvent)]
    rows = tx.execute(select(*columns).order_by(sign_in_events.c.id.desc()).limit(limit))
    return [SignInEvent(**row._asdict()) for row in rows]
