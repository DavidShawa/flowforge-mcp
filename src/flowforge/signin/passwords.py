"""Passwords. Only a salted scrypt hash is stored, with the numbers it was made with."""

import hashlib
import hmac
import secrets
from datetime import datetime

from flowforge.core.directory import UserId
from flowforge.seed import DEMO_PASSWORD
from flowforge.store import Store, end_sign_ins, lock_sign_ins, replace_password

MIN_LENGTH = 8
COST, BLOCK, PARALLEL = 2**14, 8, 5  # 16 MB and roughly a tenth of a second


class UnfitPassword(Exception):
    """The message says why, and never contains the password."""


def _scrypt(password: str, salt: bytes, cost: int, block: int, parallel: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=cost, r=block, p=parallel, maxmem=2**26, dklen=32
    )


def _write(salt: bytes, digest: bytes) -> str:
    return f"{COST}${BLOCK}${PARALLEL}${salt.hex()}${digest.hex()}"


NOBODY = _write(secrets.token_bytes(16), bytes(32))


def is_right(password: str, stored: str | None, *, demo_counts: bool) -> bool:
    """`stored` is None for a user without a password of their own, and for an unknown user.

    Runs scrypt once in every case, so the time does not tell which users exist.
    """
    *numbers, salt, digest = (stored or NOBODY).split("$")
    made = _scrypt(password, bytes.fromhex(salt), *map(int, numbers))
    matches = hmac.compare_digest(made, bytes.fromhex(digest))
    is_demo = hmac.compare_digest(password.encode(), DEMO_PASSWORD.encode())
    return matches if stored else demo_counts and is_demo


def set_password(store: Store, user_id: UserId, password: str, at: datetime) -> None:
    """Ends the sign-ins of the user. Raises UnfitPassword."""
    if password == DEMO_PASSWORD:
        raise UnfitPassword("that is the public demo password. Choose another one.")
    if len(password) < MIN_LENGTH:
        raise UnfitPassword(f"the password is too short. Use at least {MIN_LENGTH} characters.")
    salt = secrets.token_bytes(16)
    scrypt = _write(salt, _scrypt(password, salt, COST, BLOCK, PARALLEL))
    with store.write() as tx:
        lock_sign_ins(tx)
        replace_password(tx, user_id, scrypt, at)
        end_sign_ins(tx, "password_changed", at, user_id=user_id)
