"""Confirmation tokens. Only their hashes are stored."""

from dataclasses import asdict, dataclass
from datetime import datetime

from sqlalchemy import insert, select, update

from flowforge.core.directory import UserId
from flowforge.core.errors import DomainError, ErrorCode
from flowforge.store.database import Tx
from flowforge.store.schema import confirmation_tokens


@dataclass(frozen=True)
class ConfirmationToken:
    token_hash: str
    user_id: UserId
    fingerprint: str
    expires_at: datetime
    used_at: datetime | None = None


def insert_confirmation(tx: Tx, token: ConfirmationToken) -> None:
    tx.execute(insert(confirmation_tokens).values(asdict(token)))


def find_confirmation(tx: Tx, token_hash: str) -> ConfirmationToken | None:
    row = tx.execute(
        select(confirmation_tokens).where(confirmation_tokens.c.token_hash == token_hash)
    ).one_or_none()
    return ConfirmationToken(**row._asdict()) if row else None


def mark_confirmation_used(tx: Tx, token_hash: str, at: datetime) -> None:
    """Raises CONFIRMATION_INVALID when the token is unknown, expired or already used.

    Read `at` inside this transaction, because a token can expire while it waits for the lock.
    """
    marked = tx.scalar(
        update(confirmation_tokens)
        .where(
            confirmation_tokens.c.token_hash == token_hash,
            confirmation_tokens.c.used_at.is_(None),
            confirmation_tokens.c.expires_at > at,
        )
        .values(used_at=at)
        .returning(confirmation_tokens.c.token_hash)
    )
    if marked is None:
        raise DomainError(
            ErrorCode.CONFIRMATION_INVALID,
            "The confirmation token is unknown, expired or already used. Nothing was changed. "
            "Call this tool again without confirmation_token to get a new summary.",
        )
