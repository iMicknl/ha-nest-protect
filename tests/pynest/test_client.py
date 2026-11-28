"""Tests for NestClient."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession, ClientTimeout, web
from aiohttp.test_utils import TestServer

from custom_components.nest_protect.pynest.client import (
    REQUEST_TIMEOUT,
    NestClient,
    collect_set_cookies,
    merge_cookies,
    parse_retry_after,
)
from custom_components.nest_protect.pynest.const import (
    NEST_REQUEST,
    SUBSCRIBE_CONNECT_TIMEOUT,
)
from custom_components.nest_protect.pynest.exceptions import (
    BadCredentialsException,
    BadGatewayException,
    GatewayTimeoutException,
    GoogleThrottledException,
    NestServiceException,
    PynestException,
)


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_success(socket_enabled):
    """Test getting an access token."""

    async def make_token_response(request):
        return web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        auth = await nest_client.get_access_token_from_cookies(str(url), "cookies")
        assert auth.access_token == "new-access-token"


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_error(socket_enabled):
    """Test failure while getting an access token."""

    async def make_token_response(request):
        return web.json_response(
            {"error": "invalid_grant"}, headers=None, content_type="application/json"
        )

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(BadCredentialsException, match="invalid_grant"):
            await nest_client.get_access_token_from_cookies(str(url), "cookies")


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (400, {"error": "USER_LOGGED_OUT"}, BadCredentialsException),
        (400, {"error": "consent_required", "detail": "x"}, BadCredentialsException),
        (403, {"error": "access_denied"}, BadCredentialsException),
        (500, {"error": "internal_failure"}, NestServiceException),
        (503, "Service Unavailable", NestServiceException),
        (429, {"error": "rate_limited"}, GoogleThrottledException),
        (200, "<html>not json</html>", GoogleThrottledException),
        (200, ["unexpected"], PynestException),
        (200, {"access_token": "token"}, PynestException),
    ],
)
async def test_get_access_token_from_cookies_classifies_failures(
    socket_enabled, status, body, expected
):
    """Google failures map to pynest exceptions so callers can tell them apart."""

    async def make_token_response(request):
        if isinstance(body, str):
            return web.Response(status=status, text=body, content_type="text/html")
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(expected) as exc_info:
            await nest_client.get_access_token_from_cookies(str(url), "cookies")

    assert type(exc_info.value) is expected


@pytest.mark.enable_socket
async def test_authenticate_unexpected_jwt_response(socket_enabled):
    """An unexpected JWT response shape raises a pynest exception."""

    async def make_jwt_response(request):
        return web.json_response(["not", "an", "object"])

    app = web.Application()
    app.router.add_post("/jwt", make_jwt_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        with (
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                str(server.make_url("/jwt")),
            ),
            pytest.raises(PynestException),
        ):
            await nest_client.authenticate("access-token")


@pytest.mark.enable_socket
async def test_get_first_data_success(socket_enabled):
    """Test getting initial data from the API."""

    async def api_response(request):
        json = await request.json()
        request.app["request"].append((request.headers, json))
        return web.json_response(
            {
                "updated_buckets": [],
                "service_urls": {
                    "urls": {
                        "rubyapi_url": "https://home.nest.com/",
                        "czfe_url": "https://xxxx.transport.home.nest.com",
                        "log_upload_url": "https://logsink.home.nest.com/upload/user",
                        "transport_url": "https://xxxx.transport.home.nest.com",
                        "weather_url": "https://apps-weather.nest.com/weather/v1?query=",
                        "support_url": "https://nest.secure.force.com/support/webapp?",
                        "direct_transport_url": "https://xxx.transport.home.nest.com:443",
                    },
                    "limits": {
                        "thermostats_per_structure": 20,
                        "structures": 5,
                        "smoke_detectors_per_structure": 18,
                        "smoke_detectors": 54,
                        "thermostats": 60,
                    },
                    "weave": {
                        "service_config": "xxxx",
                        "pairing_token": "xxxx",
                        "access_token": "xxxx",
                    },
                },
                "weather_for_structures": {},
                "2fa_enabled": False,
            }
        )

    app = web.Application()
    app.router.add_post("/api/0.1/user/example-user/app_launch", api_response)
    app["request"] = []

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.APP_LAUNCH_URL_FORMAT",
                "{host}/api/0.1/user/{user_id}/app_launch",
            ),
        ):
            result = await nest_client.get_first_data("access-token", "example-user")

    assert len(app["request"]) == 1
    (headers, json_request) = app["request"][0]
    assert headers.get("Authorization") == "Basic access-token"
    assert headers.get("X-nl-user-id") == "example-user"
    assert json_request == NEST_REQUEST
    assert result.updated_buckets == []
    assert (
        result.service_urls["urls"]["transport_url"]
        == "https://xxxx.transport.home.nest.com"
    )


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_captures_refreshed_cookies(socket_enabled):
    """Test that Set-Cookie headers from Google are captured."""

    async def make_token_response(request):
        response = web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )
        response.set_cookie("SID", "new-sid-value")
        response.set_cookie("HSID", "new-hsid-value")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        auth = await nest_client.get_access_token_from_cookies(
            str(url), "SID=old-sid; HSID=old-hsid; APISID=keep-me"
        )
        assert auth.access_token == "new-access-token"
        # Refreshed cookies should be stored on the client
        assert nest_client.refreshed_cookies is not None
        assert "SID=new-sid-value" in nest_client.refreshed_cookies
        assert "HSID=new-hsid-value" in nest_client.refreshed_cookies
        assert "APISID=keep-me" in nest_client.refreshed_cookies
        assert nest_client.cookies == nest_client.refreshed_cookies


@pytest.mark.enable_socket
async def test_get_access_token_no_set_cookie_headers(socket_enabled):
    """Test that refreshed_cookies is None when no Set-Cookie headers present."""

    async def make_token_response(request):
        return web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        await nest_client.get_access_token_from_cookies(str(url), "SID=old-sid")
        assert nest_client.refreshed_cookies is None


@pytest.mark.enable_socket
async def test_authenticate_updates_transport_url(socket_enabled):
    """A new Nest session's transport URL replaces the one from setup."""

    async def issue_jwt(request):
        return web.json_response({"jwt": "nest-jwt"})

    async def session_response(request):
        return web.json_response(
            {
                "access_token": "nest-token",
                "email": "user@example.com",
                "expires_in": "Fri, 01-Jan-2100 00:00:00 GMT",
                "userid": "example-user",
                "is_superuser": False,
                "language": "en_US",
                "weave": {},
                "user": "user.example-user",
                "is_staff": False,
                "urls": {"transport_url": "https://new.transport.home.nest.com"},
            }
        )

    app = web.Application()
    app.router.add_post("/issue_jwt", issue_jwt)
    app.router.add_get("/session", session_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        nest_client.transport_url = "https://old.transport.home.nest.com"
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                f"{base}/issue_jwt",
            ),
        ):
            await nest_client.authenticate("google-token")

    assert nest_client.transport_url == "https://new.transport.home.nest.com"


async def test_subscribe_for_data_sets_connect_timeout():
    """The long poll may idle for minutes, but connecting must fail fast."""
    response = MagicMock(status=200, content_type="application/json")
    response.json = AsyncMock(return_value={"objects": []})
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = response

    nest_client = NestClient(session)
    await nest_client.subscribe_for_data(
        "nest-token", "example-user", "https://transport.example.com", []
    )

    timeout = session.post.call_args.kwargs["timeout"]
    assert timeout.total == 600
    assert timeout.connect == SUBSCRIBE_CONNECT_TIMEOUT
    assert timeout.total > SUBSCRIBE_CONNECT_TIMEOUT


def test_merge_cookies_overrides_existing():
    """Test that merge_cookies replaces existing cookie values."""
    original = "SID=old; HSID=keep; OTHER=val"
    new_cookies = {"SID": "new"}
    result = merge_cookies(original, new_cookies)
    assert "SID=new" in result
    assert "HSID=keep" in result
    assert "OTHER=val" in result


def test_merge_cookies_adds_new():
    """Test that merge_cookies adds new cookies."""
    original = "SID=old"
    new_cookies = {"NEWSID": "fresh"}
    result = merge_cookies(original, new_cookies)
    assert "SID=old" in result
    assert "NEWSID=fresh" in result


def test_merge_cookies_empty_new():
    """Test that merge_cookies returns original when no new cookies."""
    original = "SID=old; HSID=val"
    result = merge_cookies(original, {})
    assert result == original


def test_merge_cookies_drops_expired():
    """Test that merge_cookies removes cookies the server expired."""
    original = "SID=old; SIDCC=old-cc; HSID=keep"
    result = merge_cookies(original, {"SID": "new"}, expired={"SIDCC"})
    assert result == "SID=new; HSID=keep"


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_drops_expired_cookies(socket_enabled):
    """Test that cookies expired via Max-Age=0 or a past Expires are removed."""

    async def make_token_response(request):
        response = web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )
        response.set_cookie("SID", "new-sid", max_age=63072000)
        response.set_cookie("SIDCC", "", max_age=0)
        response.set_cookie("OSID", "EXPIRED", expires="Thu, 01-Jan-1970 00:00:01 GMT")
        response.set_cookie("HSID", "new-hsid", expires="Fri, 01-Jan-2100 00:00:00 GMT")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        await nest_client.get_access_token_from_cookies(
            str(url), "SID=old-sid; SIDCC=old-cc; OSID=old-osid; APISID=keep-me"
        )
        assert nest_client.refreshed_cookies == (
            "SID=new-sid; APISID=keep-me; HSID=new-hsid"
        )


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_all_expired(socket_enabled):
    """Test that Google expiring every cookie is a sign-out, not an empty rotation."""

    async def make_token_response(request):
        response = web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )
        response.set_cookie("SID", "", max_age=0)
        response.set_cookie("HSID", "", expires="Thu, 01-Jan-1970 00:00:01 GMT")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(BadCredentialsException):
            await nest_client.get_access_token_from_cookies(
                str(url), "SID=old-sid; HSID=old-hsid"
            )
        assert nest_client.refreshed_cookies is None
        assert nest_client.cookies == "SID=old-sid; HSID=old-hsid"
        assert nest_client.auth is None


async def test_get_access_token_falls_back_to_refresh_token():
    """Entries with only a refresh token keep using it."""
    nest_client = NestClient(session=MagicMock())
    nest_client.issue_token = None
    nest_client.cookies = None
    nest_client.refresh_token = "legacy-token"

    with (
        patch.object(NestClient, "get_access_token_from_cookies") as mock_cookie_auth,
        patch.object(
            NestClient, "get_access_token_from_refresh_token"
        ) as mock_token_auth,
    ):
        await nest_client.get_access_token()

    mock_cookie_auth.assert_not_called()
    mock_token_auth.assert_called_once()


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_keeps_cookies_on_error(socket_enabled):
    """A logged-out response must leave the working cookies untouched."""

    async def make_token_response(request):
        response = web.json_response(
            {"error": "USER_LOGGED_OUT", "detail": "No active session found."}
        )
        response.del_cookie("SID")
        response.del_cookie("__Secure-1PSIDTS")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    original = "SID=old-sid; __Secure-1PSIDTS=stale; APISID=keep-me"

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(BadCredentialsException):
            await nest_client.get_access_token_from_cookies(str(url), original)

        assert nest_client.refreshed_cookies is None
        assert nest_client.cookies == original


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_rate_limited(socket_enabled):
    """A 429 raises a throttling error carrying Retry-After, keeping rotations."""

    async def make_token_response(request):
        response = web.Response(status=429, text="Too Many Requests")
        response.headers["Retry-After"] = "120"
        response.set_cookie("SIDCC", "rotated")
        response.del_cookie("SID")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(GoogleThrottledException) as err:
            await nest_client.get_access_token_from_cookies(str(url), "SID=old")

        assert err.value.retry_after == 120
        assert nest_client.cookies == "SID=old; SIDCC=rotated"


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_html_response(socket_enabled):
    """An HTML page instead of JSON is treated as throttling."""

    async def make_token_response(request):
        # 5xx is classified as a service error before the body is read.
        return web.Response(
            status=200, text="<html>unusual traffic</html>", content_type="text/html"
        )

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(GoogleThrottledException):
            await nest_client.get_access_token_from_cookies(str(url), "SID=old")


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_error_keeps_rotation_not_deletion(
    socket_enabled,
):
    """On an error response, rotated values apply but deletions don't."""

    async def make_token_response(request):
        response = web.json_response({"error": "internal_failure"})
        response.set_cookie("SIDCC", "rotated")
        response.del_cookie("SID")
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(BadCredentialsException, match="internal_failure"):
            await nest_client.get_access_token_from_cookies(
                str(url), "SID=keep; SIDCC=old"
            )

        assert nest_client.cookies == "SID=keep; SIDCC=rotated"


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("90", 90.0), ("not-a-date", None)],
)
def test_parse_retry_after(value, expected):
    """Retry-After is parsed from seconds; garbage is ignored."""
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date():
    """Retry-After also accepts an HTTP date."""
    future = datetime.now(UTC) + timedelta(minutes=10)
    seconds = parse_retry_after(format_datetime(future, usegmt=True))
    assert 590 <= seconds <= 600


TRANSIENT_STATUSES = [
    (500, NestServiceException),
    (502, BadGatewayException),
    (503, NestServiceException),
    (504, GatewayTimeoutException),
    (408, NestServiceException),
    (429, NestServiceException),
]


def _html_error(status: int) -> web.Response:
    return web.Response(
        status=status, text="<html>Server Error</html>", content_type="text/html"
    )


@pytest.mark.enable_socket
@pytest.mark.parametrize(("status", "expected"), TRANSIENT_STATUSES)
async def test_refresh_token_transient_status(socket_enabled, status, expected):
    """Transient token endpoint errors must not look like bad credentials."""

    async def token_response(request):
        return _html_error(status)

    app = web.Application()
    app.router.add_post("/token", token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        with (
            patch(
                "custom_components.nest_protect.pynest.client.TOKEN_URL",
                str(server.make_url("/token")),
            ),
            pytest.raises(expected, match=str(status)),
        ):
            await nest_client.get_access_token_from_refresh_token("refresh-token")


@pytest.mark.enable_socket
@pytest.mark.parametrize(("status", "expected"), TRANSIENT_STATUSES)
@pytest.mark.parametrize("json_body", [False, True])
async def test_issue_token_transient_status(
    socket_enabled, status, expected, json_body
):
    """Transient issueToken errors must not look like bad credentials."""

    async def token_response(request):
        if json_body:
            return web.json_response({"error": "internal_failure"}, status=status)
        return _html_error(status)

    app = web.Application()
    app.router.add_get("/issue-token", token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with pytest.raises(expected, match=str(status)):
            await nest_client.get_access_token_from_cookies(str(url), "cookies")


@pytest.mark.enable_socket
@pytest.mark.parametrize(("status", "expected"), TRANSIENT_STATUSES)
async def test_issue_jwt_transient_status(socket_enabled, status, expected):
    """Transient issue_jwt errors must be raised as service errors."""

    async def jwt_response(request):
        return _html_error(status)

    app = web.Application()
    app.router.add_post("/issue_jwt", jwt_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        with (
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                str(server.make_url("/issue_jwt")),
            ),
            pytest.raises(expected, match=str(status)),
        ):
            await nest_client.authenticate("access-token")


def _session_app(session_handler) -> web.Application:
    async def jwt_response(request):
        return web.json_response({"jwt": "nest-jwt"})

    app = web.Application()
    app.router.add_post("/issue_jwt", jwt_response)
    app.router.add_get("/session", session_handler)
    return app


@pytest.mark.enable_socket
@pytest.mark.parametrize(("status", "expected"), TRANSIENT_STATUSES)
@pytest.mark.parametrize("json_body", [False, True])
async def test_session_transient_status(socket_enabled, status, expected, json_body):
    """Transient /session errors must be raised as service errors."""

    async def session_response(request):
        if json_body:
            return web.json_response({"error": "unavailable"}, status=status)
        return _html_error(status)

    async with (
        TestServer(_session_app(session_response)) as server,
        ClientSession() as session,
    ):
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                f"{base}/issue_jwt",
            ),
            pytest.raises(expected, match=str(status)),
        ):
            await nest_client.authenticate("access-token")


@pytest.mark.enable_socket
async def test_session_client_error_is_not_transient(socket_enabled):
    """Non-transient /session errors keep the generic pynest exception."""

    async def session_response(request):
        return web.json_response({"error": "unauthorized"}, status=401)

    async with (
        TestServer(_session_app(session_response)) as server,
        ClientSession() as session,
    ):
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                f"{base}/issue_jwt",
            ),
            pytest.raises(PynestException) as exc_info,
        ):
            await nest_client.authenticate("access-token")

    assert not isinstance(exc_info.value, NestServiceException)


@pytest.mark.enable_socket
async def test_issue_token_request_times_out(socket_enabled):
    """A Google endpoint that never answers must not hang the refresh forever."""

    async def hang(request):
        await asyncio.sleep(10)
        return web.json_response({})

    app = web.Application()
    app.router.add_get("/issue-token", hang)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        with (
            patch(
                "custom_components.nest_protect.pynest.client.REQUEST_TIMEOUT",
                ClientTimeout(total=0.1),
            ),
            pytest.raises(TimeoutError),
        ):
            await nest_client.get_access_token_from_cookies(str(url), "cookies")


async def test_short_requests_use_request_timeout():
    """Every request except the subscribe long poll is bounded by REQUEST_TIMEOUT."""
    response = MagicMock(status=200, content_type="application/json")
    response.json = AsyncMock(return_value={})
    session = MagicMock()
    session.get.return_value.__aenter__.return_value = response
    session.post.return_value.__aenter__.return_value = response

    nest_client = NestClient(session)
    nest_client.refresh_token = "refresh-token"
    calls = [
        nest_client.get_access_token_from_refresh_token,
        partial(nest_client.get_access_token_from_cookies, "https://issue", "c=1"),
        partial(nest_client.authenticate, "access-token"),
        partial(nest_client.get_first_data, "nest-token", "user"),
        partial(nest_client.update_objects, "nest-token", "user", "https://t", []),
    ]
    for call in calls:
        # Only the outgoing request matters; the empty responses fail parsing.
        with contextlib.suppress(Exception):
            await call()

    requests = session.get.call_args_list + session.post.call_args_list
    # authenticate() sends two requests: the JWT exchange and /session.
    assert len(requests) == len(calls) + 1
    assert all(r.kwargs.get("timeout") is REQUEST_TIMEOUT for r in requests)


def test_collect_set_cookies_keeps_value_set_next_to_a_deletion():
    """A deletion of a stale copy must not undo a rotation in the same response."""
    new_cookies, expired = collect_set_cookies(
        [
            (
                "__Secure-1PSIDTS=fresh; Domain=.google.com; Path=/; Secure; "
                "Expires=Fri, 01-Jan-2100 00:00:00 GMT"
            ),
            (
                "__Secure-1PSIDTS=; Domain=accounts.google.com; Path=/; "
                "Expires=Mon, 01-Jan-1990 00:00:00 GMT"
            ),
            "LSOLH=; Max-Age=0",
        ]
    )

    assert new_cookies == {"__Secure-1PSIDTS": "fresh"}
    assert expired == {"LSOLH"}


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_keeps_rotated_cookie_despite_deletion(
    socket_enabled,
):
    """Google setting and deleting the same name keeps the new value.

    aiohttp's response.cookies holds one morsel per name, so a trailing
    deletion used to drop the cookie from the header entirely.
    """

    async def make_token_response(request):
        response = web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "login_hint": "login-hint",
                "expires_in": 3600,
                "id_token": "",
                "session_state": {"prop": "value"},
            }
        )
        response.headers.add(
            "Set-Cookie",
            "__Secure-1PSIDTS=fresh; Domain=.google.com; Path=/; Secure; "
            "Max-Age=63072000",
        )
        response.headers.add(
            "Set-Cookie",
            "__Secure-1PSIDTS=; Domain=accounts.google.com; Path=/; Max-Age=0",
        )
        return response

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        await nest_client.get_access_token_from_cookies(
            str(url), "SID=sid; __Secure-1PSIDTS=old"
        )

    assert nest_client.cookies == "SID=sid; __Secure-1PSIDTS=fresh"


def test_collect_set_cookies_ignores_unknown_attributes():
    """Google's Priority attribute and unknown flags must not create or drop cookies."""
    new_cookies, expired = collect_set_cookies(
        [
            (
                "SIDCC=abc; expires=Fri, 01-Jan-2100 00:00:00 GMT; path=/; "
                "domain=.google.com; priority=high"
            ),
            (
                "__Secure-1PSIDTS=fresh; Domain=.google.com; Path=/; Secure; "
                "HttpOnly; Priority=HIGH; SameParty"
            ),
            "__Secure-3PSIDCC=; Max-Age=0; Partitioned",
            "no-equals-sign; Path=/",
        ]
    )

    assert new_cookies == {"SIDCC": "abc", "__Secure-1PSIDTS": "fresh"}
    assert expired == {"__Secure-3PSIDCC"}


@pytest.mark.enable_socket
async def test_get_access_token_from_cookies_ignores_new_fields(socket_enabled):
    """A field Google adds to its token response must not break sign-in."""

    async def make_token_response(request):
        return web.json_response(
            {
                "token_type": "Bearer",
                "access_token": "new-access-token",
                "scope": "The scope",
                "expires_in": 3600,
                "field_google_added": True,
            }
        )

    app = web.Application()
    app.router.add_get("/issue-token", make_token_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        url = server.make_url("/issue-token")
        auth = await nest_client.get_access_token_from_cookies(str(url), "cookies")

    assert auth.access_token == "new-access-token"


@pytest.mark.enable_socket
async def test_authenticate_ignores_new_session_fields(socket_enabled):
    """A field Nest adds to its session response must not break sign-in."""

    async def issue_jwt(request):
        return web.json_response({"jwt": "nest-jwt", "field_nest_added": 1})

    async def session_response(request):
        return web.json_response(
            {
                "access_token": "nest-token",
                "email": "user@example.com",
                "expires_in": "Fri, 01-Jan-2100 00:00:00 GMT",
                "userid": "example-user",
                "is_superuser": False,
                "language": "en_US",
                "weave": {},
                "user": "user.example-user",
                "is_staff": False,
                "field_nest_added": {"some": "value"},
            }
        )

    app = web.Application()
    app.router.add_post("/issue_jwt", issue_jwt)
    app.router.add_get("/session", session_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.NEST_AUTH_URL_JWT",
                f"{base}/issue_jwt",
            ),
        ):
            nest_session = await nest_client.authenticate("google-token")

    assert nest_session.userid == "example-user"


@pytest.mark.enable_socket
async def test_get_first_data_ignores_new_fields(socket_enabled):
    """Fields Nest adds to app_launch or to a bucket must not break setup."""

    async def api_response(request):
        return web.json_response(
            {
                "updated_buckets": [
                    {
                        "object_key": "topaz.A",
                        "object_revision": 1,
                        "object_timestamp": 1,
                        "value": {"serial_number": "SERIAL_A"},
                        "field_nest_added": 1,
                    }
                ],
                "service_urls": {"urls": {"transport_url": "https://t.example.com"}},
                "weather_for_structures": {},
                "2fa_enabled": False,
                "field_nest_added": 1,
            }
        )

    app = web.Application()
    app.router.add_post("/api/0.1/user/example-user/app_launch", api_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.APP_LAUNCH_URL_FORMAT",
                "{host}/api/0.1/user/{user_id}/app_launch",
            ),
        ):
            result = await nest_client.get_first_data("access-token", "example-user")

    assert [b.object_key for b in result.updated_buckets] == ["topaz.A"]


@pytest.mark.enable_socket
@pytest.mark.parametrize(
    "make_response",
    [
        pytest.param(
            lambda: web.json_response({"error": "unavailable"}, status=503), id="json"
        ),
        pytest.param(
            lambda: web.Response(
                text="<html>Service Unavailable</html>",
                status=503,
                content_type="text/html",
            ),
            id="html",
        ),
    ],
)
async def test_get_first_data_server_error_is_transient(socket_enabled, make_response):
    """A Nest outage on app_launch must not look like a rejected session.

    Setup treats a PynestException there as a rejected persisted session and
    asks Google for a new token, which an outage doesn't call for.
    """

    async def api_response(request):
        return make_response()

    app = web.Application()
    app.router.add_post("/api/0.1/user/example-user/app_launch", api_response)

    async with TestServer(app) as server, ClientSession() as session:
        nest_client = NestClient(session)
        base = str(server.make_url("")).rstrip("/")
        with (
            patch.object(nest_client.environment, "host", base),
            patch(
                "custom_components.nest_protect.pynest.client.APP_LAUNCH_URL_FORMAT",
                "{host}/api/0.1/user/{user_id}/app_launch",
            ),
            pytest.raises(NestServiceException),
        ):
            await nest_client.get_first_data("access-token", "example-user")
