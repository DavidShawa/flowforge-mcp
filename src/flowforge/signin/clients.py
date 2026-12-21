"""What a client may register, and where it may send people back to."""

from ipaddress import ip_address

from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from flowforge.core.text import is_blank, is_readable
from flowforge.store import ClientRecord

MAX_NAME = 100
MAX_ADDRESSES = 10
MAX_ADDRESS_LENGTH = 500


class PublicClient(OAuthClientInformationFull):
    """As the SDK needs it. It has no secret, because PKCE protects the code."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        """A program on this machine may listen on another port each time (RFC 8252, 7.3)."""
        if redirect_uri is None:
            return super().validate_redirect_uri(None)
        if _compared(redirect_uri) not in map(_compared, self.redirect_uris or []):
            raise InvalidRedirectUriError(f"'{redirect_uri}' is not registered for this client.")
        return redirect_uri

    def validate_scope(self, requested_scope: str | None) -> list[str]:
        """There are no scopes: a client can do what its user can do. So none is ever refused."""
        return []


def public_client(record: ClientRecord) -> PublicClient:
    return PublicClient(
        client_id=record.id,
        client_name=record.name,
        redirect_uris=[AnyUrl(address) for address in record.redirect_uris],
        token_endpoint_auth_method="none",
    )


def check_addresses(addresses: list[AnyUrl]) -> list[str]:
    """Raises RegistrationError, which the client gets as its answer."""
    if not addresses:
        raise RegistrationError("invalid_redirect_uri", "Register at least one address.")
    if len(addresses) > MAX_ADDRESSES or any(len(str(a)) > MAX_ADDRESS_LENGTH for a in addresses):
        problem = f"Register at most {MAX_ADDRESSES} addresses of {MAX_ADDRESS_LENGTH} characters."
        raise RegistrationError("invalid_redirect_uri", problem)
    for address in addresses:
        safe = address.scheme == "https" and address.host or is_on_this_machine(address)
        if not safe or address.username or address.password or address.fragment is not None:
            problem = (
                "A redirect address has to be https, or http on localhost or a loopback address, "
                "without a user name or a fragment."
            )
            raise RegistrationError("invalid_redirect_uri", problem)
    return [str(address) for address in addresses]


def readable_name(name: str | None) -> str | None:
    """The client chose it. People read it on the page and in a terminal."""
    shown = "".join(character if is_readable(character) else " " for character in name or "")
    shown = " ".join(shown.split())[:MAX_NAME]
    return None if is_blank(shown) else shown


def is_on_this_machine(address: AnyUrl) -> bool:
    host = (address.host or "").strip("[]")
    try:
        is_loopback = host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        is_loopback = False
    return address.scheme == "http" and is_loopback


def _compared(address: AnyUrl) -> tuple[object, ...]:
    port = None if is_on_this_machine(address) else address.port
    person = address.username, address.password
    path = address.path or "/"
    return address.scheme, person, address.host, port, path, address.query, address.fragment
