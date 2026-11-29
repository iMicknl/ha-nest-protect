"""PyNest API Client."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable, Collection, Iterable
from http.cookiejar import http2time
from random import randint
from types import TracebackType
from typing import Any, cast

from aiohttp import (
    ClientResponse,
    ClientSession,
    ClientTimeout,
    ContentTypeError,
    FormData,
)

from .const import (
    APP_LAUNCH_URL_FORMAT,
    DEFAULT_NEST_ENVIRONMENT,
    GOOGLE_HOME_APP,
    GOOGLE_OAUTH_CLIENT_SIG,
    MASTER_TOKEN_CREDENTIAL_ERRORS,
    NEST_ACCOUNT_OAUTH_SERVICE,
    NEST_AUTH_URL_JWT,
    NEST_REQUEST,
    REQUEST_TIMEOUT_SECONDS,
    SUBSCRIBE_CONNECT_TIMEOUT,
    SUBSCRIBE_TIMEOUT_SECONDS,
    TOKEN_URL,
    USER_AGENT,
)
from .exceptions import (
    BadCredentialsException,
    BadGatewayException,
    EmptyResponseException,
    GatewayTimeoutException,
    GoogleThrottledException,
    NestServiceException,
    NotAuthenticatedException,
    PynestException,
)
from .models import (
    Bucket,
    FirstDataAPIResponse,
    GoogleAuthResponse,
    GoogleAuthResponseForCookies,
    NestAuthResponse,
    NestEnvironment,
    NestResponse,
    NestUrls,
    from_api,
)

_LOGGER = logging.getLogger(__package__)

TRANSIENT_CLIENT_STATUSES = {408, 429}

REQUEST_TIMEOUT = ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)


def raise_for_transient_status(response: ClientResponse, action: str) -> None:
    """Raise a NestServiceException for statuses that are worth retrying.

    Checked before the body is parsed: outages often return HTML or an error
    body that would otherwise be mistaken for an auth failure.
    """
    status = response.status

    if status == 502:
        raise BadGatewayException(f"{status} error while {action}")
    if status == 504:
        raise GatewayTimeoutException(f"{status} error while {action}")
    if status >= 500 or status in TRANSIENT_CLIENT_STATUSES:
        raise NestServiceException(f"{status} error while {action}")


def raise_for_google_throttling(response: ClientResponse, action: str) -> None:
    """Raise GoogleThrottledException, carrying Retry-After, on a 429."""
    if response.status == 429:
        raise GoogleThrottledException(
            f"429 error while {action}",
            retry_after=parse_retry_after(response.headers.get("Retry-After")),
        )


def is_cookie_expired(max_age: str | None, expires: str | None) -> bool:
    """Return True if Set-Cookie attributes tell the client to delete the cookie."""
    # Max-Age takes precedence over Expires (RFC 6265 section 5.3).
    if max_age:
        try:
            return int(max_age) <= 0
        except ValueError:
            pass

    if expires:
        expires_at = http2time(expires)
        return expires_at is not None and expires_at <= time.time()

    return False


def parse_set_cookie(header: str) -> tuple[str, str, bool] | None:
    """Parse one Set-Cookie header into its name, value and whether it deletes.

    Parsed by hand (RFC 6265 section 5.2) rather than with SimpleCookie, which
    turns attributes it doesn't know, like Google's ``Priority=HIGH``, into
    extra cookies and silently drops headers with unknown flags.
    """
    pair, _, attributes = header.partition(";")
    name, sep, value = pair.partition("=")
    name = name.strip()
    if not sep or not name:
        return None

    attrs: dict[str, str] = {}
    for attribute in attributes.split(";"):
        key, _, attr_value = attribute.partition("=")
        attrs[key.strip().lower()] = attr_value.strip()

    expired = is_cookie_expired(attrs.get("max-age"), attrs.get("expires"))
    return name, value.strip(), expired


def collect_set_cookies(
    set_cookie_headers: Iterable[str],
) -> tuple[dict[str, str], set[str]]:
    """Split raw Set-Cookie headers into rotated values and deleted names.

    Google regularly sends several Set-Cookie headers for one name in a single
    response, scoped to different domains or paths: a fresh value for
    ``.google.com`` next to a deletion of a stale host-only copy, for example.
    ``ClientResponse.cookies`` keys morsels by name only, so whichever header
    comes last wins, and a trailing deletion would throw away the fresh value
    and remove the cookie from the stored header altogether. Google then sees an
    incomplete cookie set on the next refresh and answers USER_LOGGED_OUT.

    The stored cookie header has no domain or path information, so a name only
    counts as deleted when no header in the response sets a value for it.
    """
    new_cookies: dict[str, str] = {}
    deleted: set[str] = set()

    for header in set_cookie_headers:
        if (parsed := parse_set_cookie(header)) is None:
            _LOGGER.debug("Ignoring unparsable Set-Cookie header from Google")
            continue

        name, value, expired = parsed
        if expired:
            deleted.add(name)
        else:
            new_cookies[name] = value

    return new_cookies, deleted - new_cookies.keys()


def parse_retry_after(value: str | None) -> float | None:
    """Parse a Retry-After header (seconds or HTTP date) into seconds."""
    if not value:
        return None
    if value.strip().isdigit():
        return float(value.strip())
    retry_at = http2time(value)
    if retry_at is None:
        return None
    return max(retry_at - time.time(), 0.0)


def merge_cookies(
    original: str, new_cookies: dict[str, str], expired: Collection[str] = ()
) -> str:
    """Merge new cookie values into an existing cookie header string.

    New values override existing cookies with the same name, and cookies named
    in expired are removed. Preserves all other cookies.
    We don't use aiohttp's cookie jar because the user-provided cookie string
    spans multiple Google domains/paths that the jar's scoping would break.
    """
    if not new_cookies and not expired:
        return original

    parsed: dict[str, str] = {}
    for raw_part in original.split(";"):
        cookie_part = raw_part.strip()
        if "=" in cookie_part:
            name, value = cookie_part.split("=", 1)
            parsed[name.strip()] = value.strip()

    parsed.update(new_cookies)
    for name in expired:
        parsed.pop(name, None)

    return "; ".join(f"{k}={v}" for k, v in parsed.items())


class NestClient:
    """Interface class for the Nest API."""

    nest_session: NestResponse | None = None
    auth: GoogleAuthResponseForCookies | None = None
    session: ClientSession
    transport_url: str | None = None
    environment: NestEnvironment

    # Master token Auth (durable, app-style)
    master_token: str | None = None
    google_email: str | None = None
    android_id: str | None = None
    _gpsoauth_call: asyncio.Future[dict] | None = None
    # Legacy Auth
    refresh_token: str | None = None
    # Cookie Auth
    cookies: str | None = None
    issue_token: str | None = None
    # Set after successful cookie auth if Google returned refreshed cookies.
    # Only Google OAuth cookies matter for re-auth; Nest uses Bearer tokens.
    refreshed_cookies: str | None = None

    def __init__(
        self,
        session: ClientSession | None = None,
        # refresh_token: str | None = None,
        # issue_token: str | None = None,
        # cookies: str | None = None,
        environment: NestEnvironment = DEFAULT_NEST_ENVIRONMENT,
    ) -> None:
        """Initialize NestClient."""

        self.session = session or ClientSession()
        # self.refresh_token = refresh_token
        # self.issue_token = issue_token
        # self.cookies = cookies
        self.environment = environment

    def _drop_expired_cookies(self, cookies: str, expired: Collection[str]) -> None:
        """Remove the cookies Google expired, once its response proved usable."""
        merged = merge_cookies(self.refreshed_cookies or cookies, {}, expired)
        # Keep the stored cookies rather than replacing them with an empty
        # header that later refreshes would silently skip.
        if not merged:
            raise BadCredentialsException("Google expired all session cookies")
        self.refreshed_cookies = merged
        self.cookies = merged

    async def __aenter__(self) -> NestClient:
        """__aenter__."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """__aexit__."""
        await self.session.close()

    async def get_access_token(self) -> GoogleAuthResponse | None:
        """Get a Google access token, or None without credentials."""

        if self.master_token:
            return await self.get_access_token_from_master_token()
        # Entries re-authenticated with cookies may still hold a revoked legacy
        # refresh token.
        if self.issue_token and self.cookies:
            return await self.get_access_token_from_cookies(
                self.issue_token, self.cookies
            )
        if self.refresh_token:
            return await self.get_access_token_from_refresh_token(self.refresh_token)
        return None

    async def get_access_token_from_refresh_token(
        self, refresh_token: str | None = None
    ) -> GoogleAuthResponse:
        """Get a Nest refresh token from an authorization code."""

        if refresh_token:
            self.refresh_token = refresh_token

        if not self.refresh_token:
            raise Exception("No refresh token")

        async with self.session.post(
            TOKEN_URL,
            timeout=REQUEST_TIMEOUT,
            data=FormData(
                {
                    "refresh_token": self.refresh_token,
                    "client_id": self.environment.client_id,
                    "grant_type": "refresh_token",
                }
            ),
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        ) as response:
            raise_for_transient_status(response, "refreshing Google access token")
            result = await response.json()

            if "error" in result:
                if result["error"] == "invalid_grant":
                    raise BadCredentialsException(result["error"])

                raise Exception(result["error"])

            self.auth = from_api(GoogleAuthResponse, result)

            return self.auth

    @staticmethod
    def generate_android_id() -> str:
        """Generate a random 16-hex-character Android ID for the master-token flow."""
        return secrets.token_hex(8)

    @staticmethod
    def _exchange_token_sync(oauth_token: str, email: str, android_id: str) -> dict:
        """Blocking gpsoauth call: one-time oauth_token -> durable master token."""
        import gpsoauth  # keeps the blocking import off the loop
        import requests

        try:
            return gpsoauth.exchange_token(email, oauth_token, android_id)
        except requests.RequestException as exception:
            raise NestServiceException(
                f"Could not reach Google to exchange the oauth_token: {exception}"
            ) from exception

    @staticmethod
    def _perform_oauth_sync(email: str, master_token: str, android_id: str) -> dict:
        """Blocking gpsoauth call: master token -> short-lived nest-account token."""
        import gpsoauth  # keeps the blocking import off the loop
        import requests

        try:
            return gpsoauth.perform_oauth(
                email,
                master_token,
                android_id,
                app=GOOGLE_HOME_APP,
                service=NEST_ACCOUNT_OAUTH_SERVICE,
                client_sig=GOOGLE_OAUTH_CLIENT_SIG,
            )
        except requests.RequestException as exception:
            raise NestServiceException(
                f"Could not reach Google to mint a Nest access token: {exception}"
            ) from exception

    async def _run_gpsoauth(self, func: Callable[..., dict], *args: str) -> dict:
        """Run a blocking gpsoauth call in the executor.

        gpsoauth sets no request timeout, and a hung call would hold the session
        refresh lock forever. The worker thread can't be cancelled, only abandoned,
        and it keeps an executor thread shared with all of Home Assistant. So
        no new call starts until an abandoned one finishes.
        """
        if self._gpsoauth_call and not self._gpsoauth_call.done():
            raise NestServiceException(
                "Google still hasn't answered the previous sign-in request"
            )

        self._gpsoauth_call = asyncio.get_running_loop().run_in_executor(
            None, func, *args
        )
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT_SECONDS):
                # Shielded so the timeout leaves the call running, which marks the
                # thread as still busy.
                return await asyncio.shield(self._gpsoauth_call)
        except TimeoutError as exception:
            # A plain TimeoutError reads as an ended long-poll to the subscriber,
            # which would retry without backing off.
            raise NestServiceException(
                f"Google didn't answer within {REQUEST_TIMEOUT_SECONDS}s"
            ) from exception

    async def exchange_master_token(
        self, oauth_token: str, email: str, android_id: str
    ) -> str:
        """Exchange a one-time ``oauth_token`` for a durable Google master token.

        The ``oauth_token`` (starts with ``oauth2_4/``) is captured once from
        ``accounts.google.com/EmbeddedSetup``. The resulting master token
        (``aas_et/...``) has no fixed lifetime, mirroring how the mobile apps stay
        signed in, but Google can still revoke it.
        """
        result = await self._run_gpsoauth(
            self._exchange_token_sync, oauth_token, email, android_id
        )

        master_token = result.get("Token")
        if not master_token:
            error = result.get("Error")
            if error in MASTER_TOKEN_CREDENTIAL_ERRORS:
                raise BadCredentialsException(f"Could not obtain master token: {error}")
            raise NestServiceException(
                f"Google could not exchange the oauth_token: {error or list(result)}"
            )

        self.master_token = master_token
        self.google_email = email
        self.android_id = android_id

        return master_token

    async def get_access_token_from_master_token(
        self,
        master_token: str | None = None,
        email: str | None = None,
        android_id: str | None = None,
    ) -> GoogleAuthResponse:
        """Mint a short-lived nest-account access token from a master token."""
        if master_token:
            self.master_token = master_token
        if email:
            self.google_email = email
        if android_id:
            self.android_id = android_id

        if not (self.master_token and self.google_email and self.android_id):
            raise BadCredentialsException("Master token credentials are incomplete")

        result = await self._run_gpsoauth(
            self._perform_oauth_sync,
            self.google_email,
            self.master_token,
            self.android_id,
        )

        access_token = result.get("Auth")
        if not access_token:
            error = result.get("Error")
            # Only errors that mean the master token itself is unusable warrant
            # re-authentication; anything else is retried as a service error.
            if error in MASTER_TOKEN_CREDENTIAL_ERRORS:
                raise BadCredentialsException(
                    f"Could not mint access token from master token: {error}"
                )
            raise NestServiceException(
                f"Google could not mint a Nest access token: {error or list(result)}"
            )

        expiry = int(result.get("Expiry", 0))
        expires_in = max(0, expiry - int(time.time())) if expiry else 3600

        self.auth = GoogleAuthResponse(
            access_token=access_token,
            scope=NEST_ACCOUNT_OAUTH_SERVICE,
            token_type="Bearer",  # noqa: S106
            expires_in=expires_in,
            id_token=None,
        )

        return self.auth

    async def get_access_token_from_cookies(
        self, issue_token: str, cookies: str
    ) -> GoogleAuthResponse:
        """Get a Nest refresh token from an issue token and cookies."""

        if issue_token:
            self.issue_token = issue_token

        if cookies:
            self.cookies = cookies

        self.refreshed_cookies = None

        async with self.session.get(
            issue_token,
            timeout=REQUEST_TIMEOUT,
            headers={
                "Sec-Fetch-Mode": "cors",
                "User-Agent": USER_AGENT,
                "X-Requested-With": "XmlHttpRequest",
                "Referer": "https://accounts.google.com/o/oauth2/iframe",
                "cookie": cookies,
            },
        ) as response:
            # Capture refreshed cookies from Google's response
            # Read the raw headers: response.cookies keeps one morsel per name.
            new_cookies, expired_cookies = collect_set_cookies(
                response.headers.getall("Set-Cookie", ())
            )
            if new_cookies or expired_cookies:
                # Names only: the values are credentials.
                _LOGGER.debug(
                    "Google cookie update (status %s): rotated %s, deleted %s",
                    response.status,
                    sorted(new_cookies),
                    sorted(expired_cookies),
                )

            # Rotated values apply at once: the superseded set stops working
            # even if this request then fails. Deletions wait for a successful
            # response, so an error or throttled answer can't tear down
            # cookies that still work.
            if new_cookies:
                self.refreshed_cookies = merge_cookies(cookies, new_cookies)
                self.cookies = self.refreshed_cookies

            raise_for_google_throttling(response, "retrieving Google access token")
            raise_for_transient_status(response, "retrieving Google access token")

            try:
                result = await response.json()
            except ContentTypeError as exception:
                # Google answers with an HTML page instead of JSON when it is
                # rate limiting or showing an "unusual traffic" interstitial.
                raise GoogleThrottledException(
                    f"{response.status} non-JSON Google access token response"
                ) from exception
            except ValueError as exception:
                raise PynestException(
                    f"{response.status} unexpected Google access token response"
                ) from exception

            if not isinstance(result, dict):
                raise PynestException(
                    f"{response.status} unexpected Google access token response"
                )

            # Any remaining Google error (USER_LOGGED_OUT, consent_required, ...)
            # means the cookies or issue_token can no longer be used.
            if "error" in result:
                detail = result.get("detail")
                raise BadCredentialsException(
                    f"{result['error']} - {detail}" if detail else result["error"]
                )

            try:
                auth = from_api(GoogleAuthResponseForCookies, result)
            except TypeError as exception:
                raise PynestException(
                    f"Unexpected Google access token response fields: {list(result)}"
                ) from exception

            if expired_cookies:
                self._drop_expired_cookies(cookies, expired_cookies)

            self.auth = auth
            return self.auth

    async def authenticate(self, access_token: str) -> NestResponse:
        """Start a new Nest session with an access token."""

        async with self.session.post(
            NEST_AUTH_URL_JWT,
            timeout=REQUEST_TIMEOUT,
            data=FormData(
                {
                    "embed_google_oauth_access_token": True,
                    "expire_after": "3600s",
                    "google_oauth_access_token": access_token,
                    "policy_id": "authproxy-oauth-policy",
                }
            ),
            headers={
                "Authorization": f"Bearer {access_token}",
                "User-Agent": USER_AGENT,
                "Referer": self.environment.host,
            },
        ) as response:
            raise_for_transient_status(response, "requesting Nest JWT")
            result = await response.json()
            try:
                nest_auth = from_api(NestAuthResponse, result)
            except TypeError as exception:
                raise PynestException(
                    f"{response.status} unexpected Nest JWT response"
                ) from exception

        async with self.session.get(
            self.environment.host + "/session",
            timeout=REQUEST_TIMEOUT,
            headers={
                "Authorization": f"Basic {nest_auth.jwt}",
                "cookie": "G_ENABLED_IDPS=google; eu_cookie_accepted=1; viewer-volume=0.5; cztoken="
                + (nest_auth.jwt or ""),
            },
        ) as response:
            raise_for_transient_status(response, "authenticating")
            try:
                nest_response = await response.json()
            except ContentTypeError as exception:
                nest_response = await response.text()

                raise PynestException(
                    f"{response.status} error while authenticating - {nest_response}. Please create an issue on GitHub."
                ) from exception

            # Change variable names since Python cannot handle vars that start with a number
            if nest_response.get("2fa_state"):
                nest_response["_2fa_state"] = nest_response.pop("2fa_state")
            if nest_response.get("2fa_enabled"):
                nest_response["_2fa_enabled"] = nest_response.pop("2fa_enabled")
            if nest_response.get("2fa_state_changed"):
                nest_response["_2fa_state_changed"] = nest_response.pop(
                    "2fa_state_changed"
                )

            if nest_response.get("error"):
                _LOGGER.error("Authentication error: %s", nest_response.get("error"))

                raise PynestException(
                    f"{response.status} error while authenticating - {nest_response}."
                )

            try:
                self.nest_session = from_api(NestResponse, nest_response)
            except Exception as exception:
                nest_response = await response.text()

                if result.get("error"):
                    _LOGGER.exception("Could not interpret Nest response")

                raise PynestException(
                    f"{response.status} error while authenticating - {nest_response}. Please create an issue on GitHub."
                ) from exception

            # The transport host can change between sessions.
            urls = self.nest_session.urls
            if isinstance(urls, NestUrls):
                urls = vars(urls)
            if urls and urls.get("transport_url"):
                self.transport_url = urls["transport_url"]

            return self.nest_session

    async def get_first_data(
        self, nest_access_token: str, user_id: str, request: dict = NEST_REQUEST
    ) -> FirstDataAPIResponse:
        """Get first data."""
        async with self.session.post(
            APP_LAUNCH_URL_FORMAT.format(host=self.environment.host, user_id=user_id),
            timeout=REQUEST_TIMEOUT,
            json=request,
            headers={
                "Authorization": f"Basic {nest_access_token}",
                "X-nl-user-id": user_id,
                "X-nl-protocol-version": str(1),
            },
        ) as response:
            raise_for_transient_status(response, "loading Nest data")
            result = await response.json()

            if "2fa_enabled" in result:
                result["_2fa_enabled"] = result.pop("2fa_enabled")

            if result.get("error"):
                _LOGGER.debug(
                    "Received error from Nest service: %s", await response.text()
                )

                raise PynestException(
                    f"{response.status} error while subscribing - {result}"
                )

            result = from_api(FirstDataAPIResponse, result)

            self.transport_url = result.service_urls["urls"]["transport_url"]

            return result

    async def subscribe_for_data(
        self,
        nest_access_token: str,
        user_id: str,
        transport_url: str,
        updated_buckets: dict,
    ) -> Any:
        """Subscribe for data."""
        objects = []
        for bucket in updated_buckets:
            bucket = cast(Bucket, bucket)
            objects.append(
                {
                    "object_key": bucket.object_key,
                    "object_revision": bucket.object_revision,
                    "object_timestamp": bucket.object_timestamp,
                }
            )

        # TODO throw better exceptions
        async with self.session.post(
            f"{transport_url}/v6/subscribe",
            timeout=ClientTimeout(
                total=SUBSCRIBE_TIMEOUT_SECONDS, connect=SUBSCRIBE_CONNECT_TIMEOUT
            ),
            json={
                "objects": objects,
                # "timeout": SUBSCRIBE_TIMEOUT_SECONDS,
                # "sessionID": f"ios-${user_id}.{random}.{epoch}",
            },
            headers={
                "Authorization": f"Basic {nest_access_token}",
                "X-nl-user-id": user_id,
                "X-nl-protocol-version": str(1),
            },
        ) as response:
            _LOGGER.debug("Data received via subscriber (status: %s)", response.status)

            if response.status == 401:
                raise NotAuthenticatedException(await response.text())

            if response.status == 504:
                raise GatewayTimeoutException(await response.text())

            if response.status == 502:
                raise BadGatewayException(await response.text())

            if response.status == 200 and response.content_type == "text/plain":
                raise EmptyResponseException(await response.text())

            try:
                result = await response.json()
            except ContentTypeError as error:
                result = await response.text()

                raise NestServiceException(
                    f"{response.status} error while subscribing - {result}"
                ) from error

            # TODO type object
            return result

    async def update_objects(
        self,
        nest_access_token: str,
        user_id: str,
        transport_url: str,
        objects_to_update: dict,
    ) -> Any:
        """Subscribe for data."""

        epoch = int(time.time())
        random = str(randint(100, 999))

        # TODO throw better exceptions
        async with self.session.post(
            f"{transport_url}/v6/put",
            timeout=REQUEST_TIMEOUT,
            json={
                "session": f"ios-${user_id}.{random}.{epoch}",
                "objects": objects_to_update,
            },
            headers={
                "Authorization": f"Basic {nest_access_token}",
                "X-nl-user-id": user_id,
                "X-nl-protocol-version": str(1),
            },
        ) as response:
            if response.status == 401:
                raise NotAuthenticatedException(await response.text())

            try:
                result = await response.json()
            except ContentTypeError as err:
                result = await response.text()

                raise PynestException(
                    f"{response.status} error while subscribing - {result}"
                ) from err

            # TODO type object

            return result
