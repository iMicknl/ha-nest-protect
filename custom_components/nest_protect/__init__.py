"""Nest Protect integration."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from aiohttp import (
    ClientConnectorError,
    ClientError,
    ClientOSError,
    ConnectionTimeoutError,
    ServerDisconnectedError,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import (
    BACKOFF_INTERVALS,
    CONF_ACCOUNT_TYPE,
    CONF_ANDROID_ID,
    CONF_COOKIES,
    CONF_FOYER_TOKEN,
    CONF_GOOGLE_EMAIL,
    CONF_HOMES,
    CONF_ISSUE_TOKEN,
    CONF_MASTER_TOKEN,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    FOYER_STALE_AFTER_SECONDS,
    LOCK_AUTH_SETTLE_SECONDS,
    LOGGER,
    MAX_AUTH_FAILURES,
    PLATFORMS,
    PYNEST_ERROR_MIN_SECONDS,
    RECONNECT_INTERVALS,
    SERVICE_ERROR_MIN_SECONDS,
    STORAGE_KEY_FORMAT,
    STORAGE_VERSION,
    STREAM_STALE_AFTER_SECONDS,
    SUBSCRIBE_FAST_RESPONSE_WARNING,
    SUBSCRIBE_HEALTHY_SECONDS,
    SUBSCRIBE_MIN_INTERVAL_SECONDS,
)
from .foyer import FoyerCoordinator
from .homes import (
    DEVICE_BUCKET_TYPES,
    account_homes,
    excluded_bucket_keys,
    is_excluded_resource,
)
from .lock import discovery_signal, lock_signal
from .pynest.client import NestClient
from .pynest.const import NEST_ENVIRONMENTS
from .pynest.enums import BucketType, Environment
from .pynest.exceptions import (
    BadCredentialsException,
    EmptyResponseException,
    NestLockAuthException,
    NestServiceException,
    NotAuthenticatedException,
    PynestException,
)
from .pynest.grpc_client import GrpcLockClient
from .pynest.lock_models import LockState
from .pynest.models import (
    Bucket,
    FirstDataAPIResponse,
    TopazBucket,
    WhereBucketValue,
    from_api,
)
from .session import NestSessionManager
from .stream_health import StreamHealth


@dataclass
class HomeAssistantNestProtectData:
    """Nest Protect data stored in the Home Assistant data object."""

    devices: dict[str, Bucket]
    areas: dict[str, str]
    # These three are None for an entry that reads from Foyer instead of Nest.
    client: NestClient | None
    session_manager: NestSessionManager | None
    grpc_lock_client: GrpcLockClient | None
    stream_health: StreamHealth
    subscription_task: asyncio.Task | None = None
    lock_observe_task: asyncio.Task | None = None
    lock_state_cache: dict[str, LockState] = field(default_factory=dict)
    connection_failures: int = 0
    # Consecutive subscribes Nest answered with data almost immediately.
    fast_data_responses: int = 0
    widget_tracks: dict[str, Bucket] = field(default_factory=dict)
    safety_summaries: dict[str, Bucket] = field(default_factory=dict)
    structure_names: dict[str, str] = field(default_factory=dict)
    # Device keys from the account's bucket list at setup; None if not returned.
    listed_device_keys: set[str] | None = None
    # Protect keys a home lists but Nest sent no topaz bucket for, by structure id.
    protects_without_data: dict[str, set[str]] = field(default_factory=dict)
    # Every home on the account, selected or not, as structure ID to name.
    homes: dict[str, str] = field(default_factory=dict)
    # Bucket keys, including swarm device keys, of homes that aren't selected.
    excluded_keys: set[str] = field(default_factory=set)
    # Where the data comes from, if not from Nest.
    foyer: FoyerCoordinator | None = None


type NestProtectConfigEntry = ConfigEntry[HomeAssistantNestProtectData]


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Migrate old Config entries."""
    LOGGER.debug("Migrating from version %s", config_entry.version)

    if config_entry.version == 1:
        hass.config_entries.async_update_entry(
            config_entry,
            data={**config_entry.data, CONF_ACCOUNT_TYPE: Environment.PRODUCTION},
            version=2,
        )

    if config_entry.version == 2:  # noqa: PLR2004
        # v3 introduced cookie authentication; refresh-token entries keep working.
        hass.config_entries.async_update_entry(config_entry, version=3)

    LOGGER.debug("Migration to version %s successful", config_entry.version)


async def _async_sign_in_to_nest(
    hass: HomeAssistant, entry: NestProtectConfigEntry, store: Store
) -> tuple[NestClient, NestSessionManager, FirstDataAPIResponse]:
    """Sign in to Nest and read every bucket."""
    issue_token = entry.data.get(CONF_ISSUE_TOKEN)
    cookies = entry.data.get(CONF_COOKIES)
    refresh_token = entry.data.get(CONF_REFRESH_TOKEN)
    master_token = entry.data.get(CONF_MASTER_TOKEN)
    google_email = entry.data.get(CONF_GOOGLE_EMAIL)
    android_id = entry.data.get(CONF_ANDROID_ID)

    session = async_create_clientsession(hass)
    account_type = entry.data.get(CONF_ACCOUNT_TYPE, Environment.PRODUCTION)
    client = NestClient(session=session, environment=NEST_ENVIRONMENTS[account_type])

    client.issue_token = issue_token
    client.cookies = cookies
    client.refresh_token = refresh_token
    client.master_token = master_token
    client.google_email = google_email
    client.android_id = android_id

    session_manager = NestSessionManager(
        client=client,
        store=store,
        on_cookies_refreshed=_cookie_persister(hass, entry),
    )

    try:
        data = await session_manager.async_setup()
    except (TimeoutError, ClientError) as exception:
        raise ConfigEntryNotReady from exception
    except NestServiceException as exception:
        raise ConfigEntryNotReady(
            f"Nest service temporarily unavailable: {exception}"
        ) from exception
    except BadCredentialsException as exception:
        raise ConfigEntryAuthFailed from exception
    except Exception as exception:  # pylint: disable=broad-except
        LOGGER.exception("Unknown exception.")
        raise ConfigEntryNotReady from exception

    if data is None:
        raise ConfigEntryAuthFailed("No credentials available")

    return client, session_manager, data


async def async_setup_entry(hass: HomeAssistant, entry: NestProtectConfigEntry) -> None:
    """Set up Nest Protect from a config entry."""
    store = Store(
        hass, STORAGE_VERSION, STORAGE_KEY_FORMAT.format(entry_id=entry.entry_id)
    )
    foyer: FoyerCoordinator | None = None
    client: NestClient | None = None
    session_manager: NestSessionManager | None = None

    if CONF_FOYER_TOKEN in entry.data:
        foyer = FoyerCoordinator(hass, entry)
        await foyer.async_config_entry_first_refresh()
        # An entry that used to sign in to Nest has a session stored.
        await store.async_remove()
        data = foyer.first_data()
    else:
        client, session_manager, data = await _async_sign_in_to_nest(hass, entry, store)

    homes = account_homes(data.updated_buckets)
    excluded_keys: set[str] = set()
    if (selected_homes := entry.options.get(CONF_HOMES)) is not None:
        excluded_keys = excluded_bucket_keys(data.updated_buckets, selected_homes)
        # Also keeps the subscription from waking up for the other homes.
        data.updated_buckets = [
            b for b in data.updated_buckets if b.object_key not in excluded_keys
        ]

    device_buckets: list[Bucket] = []
    widget_tracks: dict[str, Bucket] = {}
    safety_summary_buckets: list[Bucket] = []
    areas: dict[str, str] = {}
    structure_names: dict[str, str] = {}
    listed_device_keys: set[str] | None = None

    for bucket in data.updated_buckets:
        if bucket.type in DEVICE_BUCKET_TYPES:
            device_buckets.append(bucket)

        if bucket.type == BucketType.WIDGET_TRACK:
            widget_tracks[bucket.object_key] = bucket
        if bucket.type == BucketType.SAFETY_SUMMARY:
            safety_summary_buckets.append(bucket)

        if bucket.type == BucketType.STRUCTURE and (name := bucket.value.get("name")):
            structure_names[bucket.object_key.removeprefix("structure.")] = name
        if bucket.type == BucketType.BUCKETS:
            listed_device_keys = _listed_device_keys(bucket.value)

        if bucket.type == BucketType.WHERE and isinstance(
            bucket.value, WhereBucketValue
        ):
            bucket_value = bucket.value
            for area in bucket_value.wheres:
                areas[area.where_id] = area.name

    devices: dict[str, Bucket] = {b.object_key: b for b in device_buckets}

    # Nest returns a safety summary for every home, including homes without a
    # Protect, where it would only ever report zeros.
    protect_structure_ids = {
        b.value.get("structure_id")
        for b in device_buckets
        if b.type == BucketType.TOPAZ
    }
    safety_summaries: dict[str, Bucket] = {
        b.object_key: b
        for b in safety_summary_buckets
        if b.object_key.removeprefix("safety_summary.") in protect_structure_ids
    }

    entry_data = HomeAssistantNestProtectData(
        devices=devices,
        areas=areas,
        client=client,
        session_manager=session_manager,
        grpc_lock_client=GrpcLockClient(client) if client else None,
        widget_tracks=widget_tracks,
        safety_summaries=safety_summaries,
        structure_names=structure_names,
        stream_health=StreamHealth(
            hass,
            entry.entry_id,
            FOYER_STALE_AFTER_SECONDS if foyer else STREAM_STALE_AFTER_SECONDS,
        ),
        listed_device_keys=listed_device_keys,
        protects_without_data=_protects_without_data(data.updated_buckets),
        homes=homes,
        excluded_keys=excluded_keys,
        foyer=foyer,
    )
    entry.runtime_data = entry_data
    # The first data fetch above counts as a response and starts the deadline.
    entry_data.stream_health.async_record_response()
    entry.async_on_unload(entry_data.stream_health.async_stop)

    _async_remove_stale_devices(hass, entry, entry_data)
    _async_report_protects_without_data(hass, entry, entry_data)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if foyer:
        # Listening is also what keeps the coordinator polling.
        entry.async_on_unload(foyer.async_add_listener(foyer.async_publish))
        return

    _register_subscribe_task(hass, entry, data)

    entry_data.lock_observe_task = entry.async_create_background_task(
        hass,
        _async_observe_locks_loop(hass, entry),
        name=f"{DOMAIN}_lock_observe_{entry.entry_id}",
    )


def _listed_device_keys(value: Any) -> set[str] | None:
    """Return the Protect and temperature sensor keys from a bucket list."""
    keys = value.get("buckets") if isinstance(value, dict) else None
    if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
        return None
    return {key for key in keys if key.partition(".")[0] in DEVICE_BUCKET_TYPES}


def _string_list(value: Any) -> list[str]:
    """Return the strings in a list value, or nothing if it isn't a list."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _protects_without_data(buckets: list[Bucket]) -> dict[str, set[str]]:
    """Return, per home, the Protects the home lists but Nest sent no bucket for.

    Without a topaz bucket there is nothing to build entities from, so these
    Protects would otherwise go missing without a trace (#579, #604). The swarm
    and the self-test participants don't always agree, so both are checked.
    """
    received = {b.object_key for b in buckets if b.type == BucketType.TOPAZ}
    listed: dict[str, set[str]] = {}
    for bucket in buckets:
        if not isinstance(bucket.value, dict):
            continue
        if bucket.type == BucketType.STRUCTURE:
            keys = {
                key
                for key in _string_list(bucket.value.get("swarm"))
                if key.startswith(f"{BucketType.TOPAZ}.")
            }
        elif bucket.type == BucketType.SAFETY:
            # Participants are bare device ids rather than bucket keys.
            keys = {
                f"{BucketType.TOPAZ}.{device_id}"
                for device_id in _string_list(
                    bucket.value.get("audio_self_test_participants")
                )
            }
        else:
            continue
        listed.setdefault(bucket.object_key.partition(".")[2], set()).update(keys)

    return {
        structure_id: missing
        for structure_id, keys in listed.items()
        if (missing := keys - received)
    }


def _protects_without_data_issue_id(entry: ConfigEntry) -> str:
    return f"protects_without_data_{entry.entry_id}"


@callback
def _async_report_protects_without_data(
    hass: HomeAssistant, entry: ConfigEntry, entry_data: HomeAssistantNestProtectData
) -> None:
    """Raise a repair issue for Protects Nest sends no data for, or clear it."""
    issue_id = _protects_without_data_issue_id(entry)
    missing = entry_data.protects_without_data
    if not missing:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return

    device_ids = sorted(
        key.removeprefix(f"{BucketType.TOPAZ}.")
        for key in set().union(*missing.values())
    )
    homes = ", ".join(
        sorted(entry_data.structure_names.get(sid, sid) for sid in missing)
    )
    LOGGER.warning(
        "Nest sends no data for %d Protect(s) listed in %s, so they can't be added: %s",
        len(device_ids),
        homes,
        ", ".join(device_ids),
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="protects_without_data",
        translation_placeholders={
            "count": str(len(device_ids)),
            "homes": homes,
            "devices": ", ".join(device_ids),
        },
    )


def _device_bucket_keys(hass: HomeAssistant, device_id: str) -> set[str]:
    """Return the bucket keys of a device's entities, which prefix their unique IDs."""
    return {
        entity.unique_id.partition("-")[0]
        for entity in er.async_entries_for_device(
            er.async_get(hass), device_id, include_disabled_entities=True
        )
    }


def _is_reported_device(
    hass: HomeAssistant, entry_data: HomeAssistantNestProtectData, device: DeviceEntry
) -> bool:
    """Return whether the account still reports this device."""
    reported = {lock.serial_number for lock in entry_data.lock_state_cache.values()}
    for key, bucket in entry_data.devices.items():
        reported.add(key)
        if serial_number := bucket.value.get("serial_number"):
            reported.add(serial_number)

    if any(
        domain == DOMAIN and identifier in reported
        for domain, identifier in device.identifiers
    ):
        return True

    # Sparse responses can omit the serial number the device was registered with.
    # Homes are devices too, keyed by their safety summary bucket.
    return not _device_bucket_keys(hass, device.id).isdisjoint(
        entry_data.devices.keys() | entry_data.safety_summaries.keys()
    )


@callback
def _async_remove_stale_devices(
    hass: HomeAssistant, entry: ConfigEntry, entry_data: HomeAssistantNestProtectData
) -> None:
    """Remove Protects and temperature sensors that left the account or its homes."""
    device_registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        if _is_reported_device(hass, entry_data, device):
            continue

        # Only Protect and temperature sensor devices are known at this point;
        # locks are discovered later over gRPC, so anything else is kept unless
        # it is a home that is no longer selected.
        bucket_keys = _device_bucket_keys(hass, device.id)
        if entry_data.foyer and bucket_keys.isdisjoint(entry_data.excluded_keys):
            # Foyer lists no temperature sensors, and a Protect that it leaves out
            # once might be back the next time, so missing doesn't mean removed.
            continue
        if not any(
            domain == DOMAIN and identifier in entry_data.excluded_keys
            for domain, identifier in device.identifiers
        ) and (
            not bucket_keys
            or any(
                key.partition(".")[0] not in DEVICE_BUCKET_TYPES for key in bucket_keys
            )
        ):
            continue

        LOGGER.debug("Removing device %s that is no longer on the account", device.id)
        device_registry.async_remove_device(device.id)


async def _async_observe_locks_loop(
    hass: HomeAssistant, entry: NestProtectConfigEntry
) -> None:
    """Consume the gRPC observe stream and dispatch lock updates.

    Returns — ending the background task — when the observer reports that this
    account has no locks, so accounts without a Nest x Yale lock stop talking to
    the gateway after the first stream. Auth failures are retried with a session
    refresh, and escalate to re-auth after MAX_AUTH_FAILURES.

    Auth health is tracked on the shared NestSessionManager rather than locally,
    so this loop and the REST subscriber can't each sit below the threshold
    while the session is thoroughly broken.
    """
    entry_data = entry.runtime_data
    cache = entry_data.lock_state_cache
    sm = entry_data.session_manager

    # Every new stream starts by sending the current lock state, so a batch alone
    # doesn't prove the session works: a stream rejected right after it would
    # otherwise reset the streak and refresh the session forever.
    auth_failures = 0
    last_auth_failure = 0.0

    while True:
        try:
            async for batch in entry_data.grpc_lock_client.observe_locks():
                if (
                    not auth_failures
                    or time.monotonic() - last_auth_failure >= LOCK_AUTH_SETTLE_SECONDS
                ):
                    auth_failures = 0
                    # REST parse errors are the subscriber's own concern.
                    sm.record_auth_success()
                new_locks: dict[str, LockState] = {}
                for resource_id, lock_state in batch.items():
                    if is_excluded_resource(resource_id, entry_data.excluded_keys):
                        _async_remove_lock_device(hass, entry, lock_state)
                        continue
                    previous = cache.get(resource_id)
                    cache[resource_id] = lock_state
                    if previous is None:
                        new_locks[resource_id] = lock_state
                    else:
                        async_dispatcher_send(
                            hass, lock_signal(resource_id), lock_state
                        )
                if new_locks:
                    async_dispatcher_send(
                        hass, discovery_signal(entry.entry_id), new_locks
                    )
        except asyncio.CancelledError:
            raise
        except NestLockAuthException as err:
            now = time.monotonic()
            # A refreshed session is rejected within seconds if it is bad. One
            # that outlived the settle window expired normally: Nest sessions
            # last about an hour, and a quiet lock sends no batch in between.
            if auth_failures and now - last_auth_failure >= LOCK_AUTH_SETTLE_SECONDS:
                auth_failures = 0
                sm.record_auth_success()
            auth_failures += 1
            last_auth_failure = now
            sm.record_auth_failure()
            if auth_failures >= MAX_AUTH_FAILURES or sm.should_trigger_reauth:
                LOGGER.warning(
                    "Lock observer: %d consecutive auth failures, triggering "
                    "re-authentication",
                    max(auth_failures, sm.consecutive_auth_failures),
                )
                entry.async_start_reauth(hass)
                return

            delay = BACKOFF_INTERVALS[min(auth_failures, len(BACKOFF_INTERVALS)) - 1]
            LOGGER.debug(
                "Lock observer: credentials rejected (%r), refreshing session in %ds",
                err,
                delay,
            )
            await asyncio.sleep(delay)
            if not await _async_recover_session(hass, entry, entry_data):
                return
            if sm.last_refresh_unreachable:
                # Not a verdict on the credentials; see async_refresh_session.
                auth_failures = max(0, auth_failures - 1)
        except Exception:
            LOGGER.exception("Lock observe loop failed unexpectedly")
            return
        else:
            # observe_locks() only ends the iteration when it has concluded
            # there is nothing to watch on this account.
            LOGGER.debug("Lock observer: no locks on this account, stopping")
            return


@callback
def _async_remove_lock_device(
    hass: HomeAssistant, entry: ConfigEntry, lock_state: LockState
) -> None:
    """Remove the device of a lock in a home that is no longer selected."""
    device_registry = dr.async_get(hass)
    device = device_registry.async_get_device_by_identifier(
        (DOMAIN, lock_state.serial_number), entry.entry_id
    )
    if device is not None:
        LOGGER.debug("Removing lock %s of a home that is not selected", device.id)
        device_registry.async_remove_device(device.id)


async def async_unload_entry(
    hass: HomeAssistant, entry: NestProtectConfigEntry
) -> None:
    """Unload a config entry."""
    # Raises when a platform fails to unload, so the tasks keep running then.
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)

    entry_data = entry.runtime_data
    if entry_data.subscription_task:
        entry_data.subscription_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await entry_data.subscription_task
    if entry_data.lock_observe_task:
        entry_data.lock_observe_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await entry_data.lock_observe_task


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up persisted session data when the config entry is removed."""
    store = Store(
        hass, STORAGE_VERSION, STORAGE_KEY_FORMAT.format(entry_id=entry.entry_id)
    )
    await store.async_remove()
    # Kept over unloads on purpose: deleting it would forget that the user
    # ignored it, and a stale participant list would raise it on every restart.
    ir.async_delete_issue(hass, DOMAIN, _protects_without_data_issue_id(entry))


def _cookie_persister(
    hass: HomeAssistant, entry: NestProtectConfigEntry
) -> Callable[[str], None]:
    """Return a callback that persists Google-rotated cookies to the entry.

    Google may rotate OAuth cookies during ``get_access_token_from_cookies``.
    Without writing them back, a setup retry or HA restart would use stale
    cookies and eventually force re-authentication.
    """
    # Cookies this session manager loaded or last wrote. Anything else in the
    # entry came from a reauth or reconfigure; the old manager must not write
    # its own over them, e.g. from an exchange cancelled by the reload.
    owned_cookies = entry.data.get(CONF_COOKIES)

    @callback
    def _persist(new_cookies: str) -> None:
        nonlocal owned_cookies
        current_cookies = entry.data.get(CONF_COOKIES)
        if new_cookies == current_cookies:
            return
        if current_cookies != owned_cookies:
            LOGGER.debug("Not persisting rotated cookies over replaced credentials")
            return

        LOGGER.debug("Persisting refreshed Nest cookies")
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_COOKIES: new_cookies},
        )
        owned_cookies = new_cookies

    return _persist


async def _async_recover_session(
    hass: HomeAssistant,
    entry: NestProtectConfigEntry,
    entry_data: HomeAssistantNestProtectData,
) -> bool:
    """Refresh rejected credentials and report whether background work can resume."""
    if not _is_loaded(entry):
        return False

    # Exceptions raised inside a transport's except block bypass its other handlers.
    try:
        await entry_data.session_manager.async_refresh_session()
    except BadCredentialsException as err:
        _log_rejected_credentials(entry, err)
        _async_start_reauth(hass, entry, entry_data)
        return False
    except (
        TimeoutError,
        ClientError,
        NestServiceException,
        NotAuthenticatedException,
        PynestException,
    ) as err:
        LOGGER.debug("Session recovery failed; retrying background updates: %s", err)
    except Exception:
        # Escaping here would end the background task with nothing to restart it.
        LOGGER.exception("Unexpected error during session recovery; retrying later")

    return _is_loaded(entry)


def _log_rejected_credentials(
    entry: NestProtectConfigEntry, err: BadCredentialsException
) -> None:
    """Warn that Google rejected the credentials, with a hint for cookie users."""
    hint = ""
    if not entry.data.get(CONF_MASTER_TOKEN) and entry.data.get(CONF_COOKIES):
        # Browser cookies end when the browser they came from rotates or signs
        # out its own Google session, often within hours if it stays in use.
        hint = (
            ". If browser cookies keep expiring within hours, re-authenticate "
            "with a master token instead (see the README)"
        )
    LOGGER.warning(
        "Google rejected the stored credentials (%s). Please re-authenticate "
        "the Nest Protect integration%s",
        err,
        hint,
    )


@callback
def _async_start_reauth(
    hass: HomeAssistant,
    entry: NestProtectConfigEntry,
    entry_data: HomeAssistantNestProtectData,
) -> None:
    """Start re-authentication and mark entities unavailable until it completes."""
    # The entry stays loaded during reauth, so without this the last values keep
    # passing for live ones until the stale deadline runs out.
    entry_data.stream_health.async_mark_unavailable("Re-authentication required")
    entry.async_start_reauth(hass)


def _is_loaded(entry: NestProtectConfigEntry) -> bool:
    """Return whether the entry's runtime data is still in place."""
    # HA deletes runtime_data once the entry has been unloaded.
    return hasattr(entry, "runtime_data")


def _register_subscribe_task(
    hass: HomeAssistant, entry: NestProtectConfigEntry, data: FirstDataAPIResponse
) -> asyncio.Task | None:
    """Create a new subscription task and update the reference."""
    if not _is_loaded(entry):
        return None

    entry_data = entry.runtime_data
    task = entry.async_create_background_task(
        hass,
        _async_subscribe_for_data(hass, entry, data),
        name=f"{DOMAIN}_subscribe_{entry.entry_id}",
    )
    entry_data.subscription_task = task
    return task


async def _async_resubscribe(
    hass: HomeAssistant,
    entry: ConfigEntry,
    entry_data: HomeAssistantNestProtectData,
    data: FirstDataAPIResponse,
    started: float,
) -> None:
    """Re-subscribe after a connection error, backing off when errors come fast.

    A long-poll ending in a timeout or disconnect is the normal cycle and
    re-subscribes straight away. An attempt that fails quickly (offline, DNS,
    connection reset, a failing Google refresh) would otherwise retry in a
    tight loop, spinning the CPU and hammering Google or Nest.
    """
    if time.monotonic() - started >= SUBSCRIBE_HEALTHY_SECONDS:
        entry_data.connection_failures = 0
        # A long-poll that ran its course breaks any run of instant answers.
        entry_data.fast_data_responses = 0
    else:
        entry_data.connection_failures += 1
        idx = min(entry_data.connection_failures, len(RECONNECT_INTERVALS)) - 1
        # Jitter keeps installs that lost connectivity together from
        # reconnecting in lockstep.
        delay = RECONNECT_INTERVALS[idx] * random.uniform(0.8, 1.2)  # noqa: S311
        LOGGER.debug(
            "Subscriber: connection failing, retrying in %.0fs (attempt %d)",
            delay,
            entry_data.connection_failures,
        )
        await asyncio.sleep(delay)

    _register_subscribe_task(hass, entry, data)


async def _async_subscribe_for_data(
    hass: HomeAssistant, entry: NestProtectConfigEntry, data: FirstDataAPIResponse
):
    """Subscribe for new data."""
    if not _is_loaded(entry):
        return

    entry_data = entry.runtime_data
    sm = entry_data.session_manager
    started = time.monotonic()

    try:
        await asyncio.sleep(0)

        try:
            await sm.ensure_session()
        except ConnectionTimeoutError:
            raise
        except TimeoutError as err:
            # Not the long-poll timeout handled below: a hung refresh takes just
            # as long, and would otherwise reset the counters and retry at once.
            raise NestServiceException("Timed out refreshing the Nest session") from err

        try:
            result = await entry_data.client.subscribe_for_data(
                entry_data.client.nest_session.access_token,
                entry_data.client.nest_session.userid,
                entry_data.client.transport_url,
                data.updated_buckets,
            )
        except ConnectionTimeoutError:
            # Subclass of TimeoutError, but an unreachable host proves nothing.
            raise
        except TimeoutError:
            # Only a long-poll running out its timeout proves Nest is reachable;
            # a timed-out session refresh above must not reset the deadline.
            entry_data.stream_health.async_record_response()
            raise

        sm.record_auth_success()
        entry_data.connection_failures = 0
        entry_data.stream_health.async_record_response()

        devices_changed = False

        # TODO write this data away in a better way, best would be to directly model API responses in client
        for bucket in result["objects"]:
            key = bucket["object_key"]
            if key in entry_data.excluded_keys:
                continue

            # Bucket list, used to detect devices added to or removed from the account
            if key.startswith(f"{BucketType.BUCKETS}."):
                listed = _listed_device_keys(bucket["value"])
                if listed is not None and listed != entry_data.listed_device_keys:
                    devices_changed = True

            # Nest Protect
            if key.startswith("topaz."):
                topaz = from_api(TopazBucket, bucket)
                entry_data.devices[key] = topaz

                # TODO investigate if we want to use dispatcher, or get data from entry data in sensors
                async_dispatcher_send(hass, key, topaz)

            # Areas
            if key.startswith("where."):
                bucket_value = from_api(Bucket, bucket).value
                for area in bucket_value.wheres:
                    entry_data.areas[area.where_id] = area.name

            # Temperature Sensors
            if key.startswith("kryptonite."):
                kryptonite = from_api(Bucket, bucket)
                entry_data.devices[key] = kryptonite

                async_dispatcher_send(hass, key, kryptonite)

            # Nest Protect connectivity
            if key.startswith("widget_track."):
                widget_track = from_api(Bucket, bucket)
                entry_data.widget_tracks[key] = widget_track

                async_dispatcher_send(hass, key, widget_track)
            # Home safety summaries
            if key in entry_data.safety_summaries:
                safety_summary = from_api(Bucket, bucket)
                entry_data.safety_summaries[key] = safety_summary

                async_dispatcher_send(hass, key, safety_summary)
        if devices_changed:
            # Setup rebuilds the device list and records the new bucket list,
            # so the reload only repeats if the account changes again.
            LOGGER.debug("Subscriber: devices changed on the account, reloading")
            hass.config_entries.async_schedule_reload(entry.entry_id)
            return

        # Update buckets with new data, to only receive new updates
        buckets = {d["object_key"]: d for d in result["objects"]}

        LOGGER.debug(buckets)

        objects = [
            dict(vars(b), **buckets.get(b.object_key, {})) for b in data.updated_buckets
        ]

        data.updated_buckets = [
            Bucket(
                object_key=bucket["object_key"],
                object_revision=bucket["object_revision"],
                object_timestamp=bucket["object_timestamp"],
                value=bucket["value"],
                type=bucket["type"],
            )
            for bucket in objects
        ]

        if time.monotonic() - started < SUBSCRIBE_MIN_INTERVAL_SECONDS:
            entry_data.fast_data_responses += 1
        else:
            entry_data.fast_data_responses = 0

        sm.record_success()

        if entry_data.fast_data_responses > 1:
            if entry_data.fast_data_responses == SUBSCRIBE_FAST_RESPONSE_WARNING:
                LOGGER.warning(
                    "Subscriber: Nest answered %d subscribes in a row immediately; "
                    "spacing re-subscribes %ds apart to protect the Nest API",
                    entry_data.fast_data_responses,
                    SUBSCRIBE_MIN_INTERVAL_SECONDS,
                )
            await asyncio.sleep(SUBSCRIBE_MIN_INTERVAL_SECONDS)

        _register_subscribe_task(hass, entry, data)
    except ServerDisconnectedError:
        LOGGER.debug("Subscriber: server disconnected.")
        await _async_resubscribe(hass, entry, entry_data, data, started)

    # Subclass of TimeoutError, so it must be caught before the long-poll timeout.
    # Counted apart from the session manager so an outage can't push a later
    # 401 over the reauth threshold.
    except ConnectionTimeoutError:
        entry_data.connection_failures += 1
        idx = min(entry_data.connection_failures, len(BACKOFF_INTERVALS)) - 1
        LOGGER.debug(
            "Subscriber: connection timed out, retrying in %ds (attempt %d).",
            BACKOFF_INTERVALS[idx],
            entry_data.connection_failures,
        )
        await asyncio.sleep(BACKOFF_INTERVALS[idx])
        _register_subscribe_task(hass, entry, data)

    except asyncio.exceptions.TimeoutError:
        LOGGER.debug("Subscriber: session timed out.")
        sm.record_success()
        await _async_resubscribe(hass, entry, entry_data, data, started)

    except ClientConnectorError:
        LOGGER.debug("Subscriber: cannot connect to host.")
        await _async_resubscribe(hass, entry, entry_data, data, started)

    except ClientOSError:
        LOGGER.debug("Subscriber: connection reset.")
        await _async_resubscribe(hass, entry, entry_data, data, started)

    except EmptyResponseException:
        LOGGER.debug("Subscriber: Nest Service sent empty response.")
        # A 200 without a body still proves the long-poll round trip works.
        entry_data.stream_health.async_record_response()
        await _async_resubscribe(hass, entry, entry_data, data, started)

    except NotAuthenticatedException:
        LOGGER.debug("Subscriber: 401 exception.")
        sm.record_auth_failure()

        if sm.should_trigger_reauth:
            LOGGER.warning(
                "Subscriber: %d consecutive auth failures, triggering re-authentication",
                sm.consecutive_auth_failures,
            )
            _async_start_reauth(hass, entry, entry_data)
            return

        # Network errors during recovery don't add to the auth count, so let
        # them stretch the pause instead.
        delay = max(sm.backoff_interval, sm.error_backoff_interval)
        LOGGER.debug(
            "Subscriber: retrying in %ds (attempt %d)",
            delay,
            sm.consecutive_auth_failures,
        )
        await asyncio.sleep(delay)

        if not await _async_recover_session(hass, entry, entry_data):
            return

        _register_subscribe_task(hass, entry, data)

    except BadCredentialsException as err:
        _log_rejected_credentials(entry, err)
        _async_start_reauth(hass, entry, entry_data)
        return

    except NestServiceException:
        # Also raised when Google throttles the token refresh, so keep backing
        # off rather than retrying at a fixed rate.
        sm.record_error()
        delay = max(SERVICE_ERROR_MIN_SECONDS, sm.error_backoff_interval)
        LOGGER.debug("Subscriber: Nest Service error. Updates paused for %ds.", delay)
        await asyncio.sleep(delay)
        _register_subscribe_task(hass, entry, data)

    except PynestException:
        sm.record_error()
        delay = max(PYNEST_ERROR_MIN_SECONDS, sm.error_backoff_interval)
        LOGGER.exception(
            "Unknown pynest exception. Please create an issue on GitHub with your logfile. Updates paused for %ds.",
            delay,
        )
        await asyncio.sleep(delay)
        _register_subscribe_task(hass, entry, data)

    except asyncio.CancelledError:
        LOGGER.debug("Subscriber: task cancelled, stopping subscription.")
        raise

    except Exception:  # pylint: disable=broad-except
        sm.record_error()
        LOGGER.exception(
            "Unknown exception. Please create an issue on GitHub with your logfile. Updates paused for %ds.",
            sm.error_backoff_interval,
        )
        await asyncio.sleep(sm.error_backoff_interval)
        _register_subscribe_task(hass, entry, data)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: NestProtectConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Only allow removing devices that the account no longer reports."""
    entry_data: HomeAssistantNestProtectData | None = getattr(
        config_entry, "runtime_data", None
    )
    if entry_data is None:
        return True

    return not _is_reported_device(hass, entry_data, device_entry)
