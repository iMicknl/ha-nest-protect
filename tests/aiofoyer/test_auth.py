"""Tests for signing in, refreshing and revoking."""

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import ClientConnectionError

from custom_components.nest_protect.aiofoyer import (
    FoyerAuthError,
    FoyerClient,
    FoyerError,
    FoyerRefusedError,
    FoyerResponseError,
    FoyerUnavailableError,
    start_login,
)
from custom_components.nest_protect.aiofoyer.auth import REDIRECT_URI, TOKEN_URL

from .conftest import TOKEN_REPLY


def test_sign_in_link_asks_only_for_nest_access() -> None:
    """A wider permission would give Home Assistant more than it needs."""
    query = parse_qs(urlsplit(start_login().url).query)

    assert query["scope"] == [
        "openid email https://www.googleapis.com/auth/nest-account"
    ]


async def test_finish_swaps_the_code_for_tokens(google, session) -> None:
    """The code is sent with the verifier that the link's challenge was made from."""
    google.post(TOKEN_URL, json=TOKEN_REPLY)
    login = start_login()
    address = f"{REDIRECT_URI}?state={login.state}&code=4/0Acode&scope=openid"

    tokens = await login.finish(session, f"  Location: {address}  ")

    assert tokens.refresh_token == "secret-refresh-token"
    ((_, _, form, _),) = google.mock_calls
    assert form["code"] == "4/0Acode"
    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
    challenge = parse_qs(urlsplit(login.url).query)["code_challenge"][0]
    assert base64.urlsafe_b64decode(f"{challenge}=") == digest


@pytest.mark.parametrize(
    ("query", "message"),
    [
        pytest.param("state=other&code=c", "different sign-in", id="other-state"),
        pytest.param("code=c", "different sign-in", id="no-state"),
        pytest.param("state={state}&error=access_denied", "access_denied", id="denied"),
        pytest.param("state={state}", "no code", id="no-code"),
    ],
)
async def test_finish_rejects_a_bad_address(session, query, message) -> None:
    """Nothing is sent to Google for an address that can't be from this sign-in."""
    login = start_login()
    pasted = f"{REDIRECT_URI}?{query.format(state=login.state)}"

    with pytest.raises(FoyerAuthError, match=message):
        await login.finish(session, pasted)


async def test_finish_fails_when_the_user_unticked_the_permission(
    google, session
) -> None:
    """Google still issues tokens then, but they can't read anything."""
    google.post(TOKEN_URL, json={**TOKEN_REPLY, "scope": "openid"})
    login = start_login()

    with pytest.raises(FoyerAuthError, match="didn't grant"):
        await login.finish(session, f"{REDIRECT_URI}?state={login.state}&code=c")


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param(
            {"status": 400, "json": {"error": "invalid_grant"}},
            FoyerAuthError,
            id="revoked",
        ),
        pytest.param(
            {"status": 401, "json": {"error": "invalid_client"}},
            FoyerRefusedError,
            id="client-retired",
        ),
        pytest.param({"status": 429}, FoyerUnavailableError, id="rate-limited"),
        pytest.param({"status": 503}, FoyerUnavailableError, id="down"),
        pytest.param(
            {"exc": ClientConnectionError()}, FoyerUnavailableError, id="offline"
        ),
        pytest.param({"exc": TimeoutError()}, FoyerUnavailableError, id="timeout"),
        pytest.param({"text": "<html>"}, FoyerResponseError, id="not-json"),
        pytest.param({"json": {"expires_in": 1}}, FoyerResponseError, id="no-token"),
    ],
)
async def test_refresh_failures_say_what_to_do_next(
    google, session, reply, expected
) -> None:
    """Only a rejected sign-in may ask the user to sign in again."""
    google.post(TOKEN_URL, **reply)

    with pytest.raises(FoyerError) as caught:
        await FoyerClient(session, "secret-refresh-token").get_homes()

    assert type(caught.value) is expected
    assert "secret" not in str(caught.value)
