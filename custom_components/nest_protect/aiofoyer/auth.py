"""Sign in to Google for Nest access only, and send requests to it.

Signing in is the standard OAuth flow for installed apps, with PKCE. It gives a
refresh token that is limited to the permissions shown on Google's sign-in page,
unlike a master token or browser cookies, which cover the whole Google account.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlsplit

from aiohttp import ClientError, ClientTimeout

if TYPE_CHECKING:
    from aiohttp import ClientSession

_LOGGER = logging.getLogger(__name__)

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# The Nest app for iOS. Google only accepts this redirect address for it: the
# client ID reversed, which is the standard address for an iOS app.
_CLIENT = "733249279899-1gpkq9duqmdp55a7e5lft1pr2smumdla"
CLIENT_ID = f"{_CLIENT}.apps.googleusercontent.com"
REDIRECT_URI = f"com.googleusercontent.apps.{_CLIENT}:/oauth2redirect"

# A Google permission, not a nest.com one. Google blocks the sign-in if this client
# also asks for the homegraph permission ("Some requested scopes cannot be shown").
SCOPE = "https://www.googleapis.com/auth/nest-account"

# Finds the address in whatever was pasted, such as a whole header line.
_REDIRECT_PATTERN = re.compile(re.escape(REDIRECT_URI) + r"\?[^\s'\"<>]+")

# Stop using an access token this long before it expires.
_EXPIRY_MARGIN_SECONDS = 300

TIMEOUT = ClientTimeout(total=30)


class FoyerError(Exception):
    """Base class for every error raised by aiofoyer.

    Messages can include Google's own error text, but never a token or a response body.
    """


class FoyerAuthError(FoyerError):
    """The sign-in didn't work or has ended. The user has to sign in again."""


class FoyerRefusedError(FoyerError):
    """Google refused the request. Signing in the same way again won't help."""


class FoyerUnavailableError(FoyerError):
    """Google couldn't be reached, or is overloaded. Try again later."""


class FoyerResponseError(FoyerError):
    """Google sent a reply that aiofoyer doesn't understand."""


async def post(
    session: ClientSession,
    url: str,
    data: Any,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """Send a POST request, and raise FoyerUnavailableError if it's worth a retry.

    Return the status and the JSON that Google sent, or None if it isn't JSON.
    """
    try:
        # A redirect could pass a token on to another address, so don't follow one.
        async with session.post(
            url, data=data, headers=headers, timeout=TIMEOUT, allow_redirects=False
        ) as response:
            status, body = response.status, await response.read()
    except (ClientError, TimeoutError) as error:
        raise FoyerUnavailableError(
            f"Couldn't reach Google ({type(error).__name__})"
        ) from error

    if (
        status == HTTPStatus.TOO_MANY_REQUESTS
        or status >= HTTPStatus.INTERNAL_SERVER_ERROR
    ):
        raise FoyerUnavailableError(f"Google is unavailable (HTTP {status})")
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


@dataclass(frozen=True, slots=True)
class Tokens:
    """The result of signing in."""

    refresh_token: str = field(repr=False)
    account_id: str = field(repr=False)
    """Google's ID for the account, which never changes."""
    email: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class AccessToken:
    """A token for calling Foyer, which lasts about an hour."""

    value: str = field(repr=False)
    use_until: float

    @property
    def is_usable(self) -> bool:
        """Return whether the token still has enough life left to use."""
        return time.time() < self.use_until


@dataclass(frozen=True, slots=True)
class Login:
    """A sign-in that has been started, and is waiting for the user."""

    url: str
    state: str = field(repr=False)
    verifier: str = field(repr=False)

    async def finish(self, session: ClientSession, pasted: str) -> Tokens:
        """Swap the address that Google redirected the browser to for tokens."""
        match = _REDIRECT_PATTERN.search(pasted)
        if match is None:
            raise FoyerAuthError(
                "That isn't the address Google redirected to. "
                f"It starts with {REDIRECT_URI}"
            )
        query = parse_qs(urlsplit(match.group()).query)

        # Check this first, so that nothing from another sign-in is acted on.
        state = query.get("state", [""])[0]
        if not secrets.compare_digest(state.encode(), self.state.encode()):
            raise FoyerAuthError("That address is from a different sign-in link")
        if error := query.get("error"):
            raise FoyerAuthError(f"Google didn't complete the sign-in: {error[0]}")
        if not (code := query.get("code")):
            raise FoyerAuthError("That address is incomplete: it has no code")

        reply = await _request_tokens(
            session,
            {
                "grant_type": "authorization_code",
                "code": code[0],
                "code_verifier": self.verifier,
                "redirect_uri": REDIRECT_URI,
            },
        )

        # Google can let the user untick a permission on the sign-in page.
        if SCOPE not in _text(reply, "scope").split():
            raise FoyerAuthError("Google didn't grant access to Nest")
        account = _decode_id_token(_text(reply, "id_token"))
        return Tokens(
            _text(reply, "refresh_token"), _text(account, "sub"), account.get("email")
        )


def start_login() -> Login:
    """Start a sign-in. The user opens the `url` of the result in a browser."""
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    query = urlencode(
        {
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": f"openid email {SCOPE}",
            "state": state,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
    )
    return Login(f"{AUTHORIZE_URL}?{query}", state, verifier)


async def refresh_access_token(
    session: ClientSession, refresh_token: str
) -> AccessToken:
    """Get a new access token."""
    reply = await _request_tokens(
        session, {"grant_type": "refresh_token", "refresh_token": refresh_token}
    )
    lifetime = reply["expires_in"]
    _LOGGER.debug(
        "Google issued a new access token for %s seconds%s",
        lifetime,
        ", and a new refresh token" if "refresh_token" in reply else "",
    )
    return AccessToken(
        _text(reply, "access_token"), time.time() + lifetime - _EXPIRY_MARGIN_SECONDS
    )


async def _request_tokens(
    session: ClientSession, form: dict[str, str]
) -> dict[str, Any]:
    """Call Google's token endpoint."""
    status, content = await post(session, TOKEN_URL, {"client_id": CLIENT_ID, **form})
    if not isinstance(content, dict):
        raise FoyerResponseError(
            f"Google's token reply isn't a JSON object (HTTP {status})"
        )

    if status != HTTPStatus.OK:
        error = content.get("error")
        if error == "invalid_grant":
            raise FoyerAuthError(
                "Google rejected this sign-in. It has expired, been used or been revoked"
            )
        raise FoyerRefusedError(
            f"Google refused to issue a token: {error} (HTTP {status})"
        )
    return content


def _decode_id_token(token: str) -> dict[str, Any]:
    """Return who signed in.

    The signature doesn't need checking, because the token comes straight from Google
    over HTTPS.
    """
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def _text(reply: dict[str, Any], key: str) -> str:
    """Return a value that the token reply must have."""
    value = reply.get(key)
    if not isinstance(value, str) or not value:
        raise FoyerResponseError(f"Google's token reply has no {key}")
    return value
