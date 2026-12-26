"""The API keys of the gateway (C133 of ``plans/milestone-12-gateway.md``): the
Secret ``gateway-api-keys`` holds one entry per client ID, with the client's key
as its value."""

import re
import secrets

# The Secret that the SecurityPolicy reads the keys from.
SECRET = "gateway-api-keys"  # noqa: S105 - the Secret's name, not a key
# What every key starts with, which .gitleaks.toml looks for.
PREFIX = "slmocr_"
# A client ID names an entry of the Secret and is sent on in a header.
_CLIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")


def new_key() -> str:
    """The prefix and 32 random bytes in base64url, 43 characters."""
    return PREFIX + secrets.token_urlsafe(32)


def client_problem(client: str) -> str | None:
    """Why ``client`` cannot be a client ID, or ``None``."""
    if _CLIENT.fullmatch(client):
        return None
    return (
        f"{client!r} is not a client ID: letters, digits, '.', '_' and '-', "
        "starting with a letter or a digit, 253 at most"
    )
