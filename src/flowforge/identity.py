"""Bearer tokens. Over HTTP, the token of a request says which user it acts for."""

import hashlib
import hmac
from collections.abc import Mapping

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken

from flowforge.core.directory import Principal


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


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()
