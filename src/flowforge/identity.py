"""Bearer tokens. Over HTTP, the token of a request says which user it acts for."""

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


class _Caller(AccessToken):
    principal: Principal


class BearerTokens:
    """Keeps only digests. They also make every comparison the same length."""

    def __init__(self, principals: Mapping[str, Principal]) -> None:
        self._principals = {_digest(token): user for token, user in principals.items()}

    async def verify_token(self, token: str) -> AccessToken | None:
        """The SDK calls this for every request and answers 401 when it returns None."""
        digest = _digest(token)
        # Compares with every token, so the time does not tell which one was close.
        found = [p for known, p in self._principals.items() if hmac.compare_digest(known, digest)]
        if not found:
            return None
        user_id = found[0].user_id
        # The SDK ties sessions and pending questions to the client and the subject.
        return _Caller(
            token=token, client_id=user_id, subject=user_id, scopes=[], principal=found[0]
        )

    def current_principal(self) -> Principal:
        """The user whose token came with the request that is being served."""
        caller = get_access_token()
        if not isinstance(caller, _Caller):
            raise RuntimeError("a call reached a tool without a verified token")
        return caller.principal


def read_tokens(store: Store) -> BearerTokens:
    """The tokens in FLOWFORGE_TOKENS.

    Complaints name an entry by its number, because anything in it could be a secret.
    """
    entries = os.environ.get("FLOWFORGE_TOKENS", "").strip()
    if not entries:
        sys.exit("flowforge: set FLOWFORGE_TOKENS to users and their tokens: alice=TOKEN,...")
    with store.read() as tx:
        directory = load_directory(tx)
    principals: dict[str, Principal] = {}
    for number, entry in enumerate(entries.split(","), 1):
        user_id, _, token = entry.strip().partition("=")
        where = f"flowforge: entry {number} of FLOWFORGE_TOKENS"
        if not BEARER_TOKEN.fullmatch(token):
            sys.exit(f"{where} is not a user id, '=' and a token of letters, digits and -._~+/")
        if user_id not in directory.users:
            known = ", ".join(sorted(directory.users))
            sys.exit(f"{where} is for an unknown user. The users are: {known}.")
        if token in principals:
            sys.exit(f"{where} repeats an earlier token.")
        principals[token] = directory.principal(UserId(user_id))
    return BearerTokens(principals)


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
