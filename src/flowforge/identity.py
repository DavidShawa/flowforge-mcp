"""Who a request acts for. Over HTTP, its bearer token leads to a user id and to nothing else."""

import hashlib
import hmac
import os
import re
import sys
from collections.abc import Mapping

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from flowforge.core.directory import Principal, UserId
from flowforge.store import Store, load_directory

BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+=*")  # what RFC 6750 allows in the header


def current_principal(store: Store) -> Principal:
    """The user whose token came with the request that is being served, with the roles of now."""
    token = get_access_token()
    if token is None or token.subject is None:
        raise RuntimeError("a request is being served without a verified token")
    with store.read() as tx:
        return load_directory(tx).principal(UserId(token.subject))


class FixedTokens:
    """Keeps only digests. They also make every comparison the same length."""

    def __init__(self, users: Mapping[str, UserId]) -> None:
        self._users = {_digest(token): user for token, user in users.items()}

    async def verify_token(self, token: str) -> AccessToken | None:
        """The SDK calls this for every request and answers 401 when it returns None."""
        digest = _digest(token)
        # Compares with every token, so the time does not tell which one was close.
        found = [user for known, user in self._users.items() if hmac.compare_digest(known, digest)]
        if not found:
            return None
        # The SDK ties sessions and pending questions to the client and the subject.
        return AccessToken(token=token, client_id=found[0], subject=found[0], scopes=[])


def read_tokens(store: Store) -> FixedTokens | None:
    """The tokens in FLOWFORGE_TOKENS, or None when it is not set.

    Complaints name an entry by its number, because anything in it could be a secret.
    """
    entries = os.environ.get("FLOWFORGE_TOKENS", "").strip()
    if not entries:
        return None
    with store.read() as tx:
        directory = load_directory(tx)
    users: dict[str, UserId] = {}
    for number, entry in enumerate(entries.split(","), 1):
        user_id, _, token = entry.strip().partition("=")
        where = f"flowforge: entry {number} of FLOWFORGE_TOKENS"
        if not BEARER_TOKEN.fullmatch(token):
            sys.exit(f"{where} is not a user id, '=' and a token of letters, digits and -._~+/")
        if user_id not in directory.users:
            known = ", ".join(sorted(directory.users))
            sys.exit(f"{where} is for an unknown user. The users are: {known}.")
        if token in users:
            sys.exit(f"{where} repeats an earlier token.")
        users[token] = UserId(user_id)
    return FixedTokens(users)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
