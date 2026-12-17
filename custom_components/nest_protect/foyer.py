"""Read Protects from Google Home's Foyer API, in the format that Nest uses.

The entities are built from Nest's buckets. Turning what Foyer sends into the same
buckets means that the entities don't need to know where their data comes from.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .aiofoyer import (
    AlarmState,
    FoyerAuthError,
    FoyerClient,
    FoyerError,
    Home,
    Protect,
    ProtectState,
)
from .const import (
    BACKOFF_INTERVALS,
    CONF_FOYER_TOKEN,
    CONF_HOMES,
    DOMAIN,
    FOYER_HOMES_SECONDS,
    FOYER_MISSED_REPLIES,
    FOYER_POLL_SECONDS,
    LOGGER,
    MAX_AUTH_FAILURES,
    RECONNECT_INTERVALS,
)
from .pynest.enums import BucketType
from .pynest.models import Bucket, FirstDataAPIResponse

if TYPE_CHECKING:
    from . import NestProtectConfigEntry

TOPAZ_PREFIX = f"{BucketType.TOPAZ}."

# Nest's status codes. An unknown state has none, so that it never looks like OK.
ALARM_STATUS = {AlarmState.OK: 0, AlarmState.ALARM: 3}
BATTERY_IS_LOW = {
    "full": False,
    "high": False,
    "medium": False,
    "low": True,
    "critically_low": True,
}


@callback
def async_registered_protects(hass: HomeAssistant, entry_id: str) -> dict[str, str]:
    """Return the Protects that an entry already has, as Nest ID to device identifier.

    Nest gives a Protect's serial number, which identifies its device. Foyer doesn't, but
    the entities' unique IDs start with the Nest ID, which Foyer does give.
    """
    entities = er.async_get(hass)
    return {
        entity.unique_id.partition("-")[0].removeprefix(TOPAZ_PREFIX): identifier
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        for entity in er.async_entries_for_device(
            entities, device.id, include_disabled_entities=True
        )
        if entity.unique_id.startswith(TOPAZ_PREFIX)
        for domain, identifier in device.identifiers
        if domain == DOMAIN
    }


def nest_id(protect: Protect) -> str:
    """Return the ID that a Protect's entities use."""
    # A dash separates the ID from the rest of an entity's unique ID.
    return protect.nest_id or protect.id.replace("-", "")


class FoyerCoordinator(DataUpdateCoordinator[dict[str, ProtectState]]):
    """Keep the Protects of a config entry up to date."""

    config_entry: NestProtectConfigEntry

    def __init__(self, hass: HomeAssistant, entry: NestProtectConfigEntry) -> None:
        """Initialize."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"Protects of {entry.entry_id}",
            update_interval=timedelta(seconds=FOYER_POLL_SECONDS),
        )
        self.client = FoyerClient(
            async_create_clientsession(hass), entry.data[CONF_FOYER_TOKEN]
        )
        self._homes: list[Home] = []
        self._homes_read_at = 0.0
        self._nest_ids: dict[str, str] = {}
        self._registered: dict[str, str] = {}
        self._missed: dict[str, int] = {}
        self._failures = 0
        self._auth_failures = 0

    async def _async_setup(self) -> None:
        """Find the Protects, and the entities that they already have."""
        try:
            homes = _with_protects(await self.client.get_homes())
        except FoyerAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except FoyerError as err:
            raise UpdateFailed(str(err)) from err
        if not homes:
            raise UpdateFailed("Google lists no Protects for this account")

        self._homes = homes
        self._homes_read_at = time.monotonic()
        self._registered = async_registered_protects(
            self.hass, self.config_entry.entry_id
        )
        protects = [protect for home in homes for protect in home.protects]
        # Keep these, so that an entity can't lose its Protect between two readings.
        self._nest_ids = {protect.id: nest_id(protect) for protect in protects}
        if missing := sum(protect.nest_id is None for protect in protects):
            LOGGER.warning(
                "Google sent no Nest ID for %d Protect(s). If they were already in Home "
                "Assistant, they now appear a second time",
                missing,
            )

    async def _async_update_data(self) -> dict[str, ProtectState]:
        """Read the state of each Protect."""
        if time.monotonic() - self._homes_read_at >= FOYER_HOMES_SECONDS:
            await self._async_refresh_homes()

        homes = self._selected_homes(self._homes)
        try:
            states = await self.client.get_states(homes)
        except FoyerAuthError as err:
            # Signing in again is a chore, so make sure that it isn't a passing fault.
            self._auth_failures += 1
            if self.data is not None:
                if self._auth_failures < MAX_AUTH_FAILURES:
                    raise UpdateFailed(
                        str(err), retry_after=BACKOFF_INTERVALS[self._auth_failures - 1]
                    ) from err
                self.config_entry.runtime_data.stream_health.async_mark_unavailable(
                    "Re-authentication required"
                )
            raise ConfigEntryAuthFailed(str(err)) from err
        except FoyerError as err:
            self._failures += 1
            index = min(self._failures, len(RECONNECT_INTERVALS)) - 1
            raise UpdateFailed(
                str(err), retry_after=RECONNECT_INTERVALS[index]
            ) from err

        self._failures = self._auth_failures = 0
        self._missed = {
            protect_id: self._missed.get(protect_id, 0) + 1
            for protect_id in _protect_ids(homes)
            if _has_no_readings(states.get(protect_id))
        }
        for protect_id, count in self._missed.items():
            if count < FOYER_MISSED_REPLIES and protect_id in (self.data or {}):
                state, last = states.get(protect_id), self.data[protect_id]
                states[protect_id] = (
                    replace(last, online=False, raw=state.raw)
                    if state and state.online is False
                    else last
                )
        return states

    async def _async_refresh_homes(self) -> None:
        """Read the details that rarely change, and look for new Protects."""
        self._homes_read_at = time.monotonic()
        try:
            homes = _with_protects(await self.client.get_homes())
        except FoyerError as err:
            # The states matter more, and reading them reports any lasting problem.
            LOGGER.debug("Could not refresh the list of Protects: %s", err)
            return

        known = _protect_ids(self._selected_homes(self._homes))
        listed = _protect_ids(self._selected_homes(homes))
        if listed - known:
            LOGGER.debug("Google lists a new Protect, reloading")
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        elif listed == known:
            self._homes = homes
        # Otherwise one is gone. Keep asking for its state, so that its entities become
        # unknown instead of staying at their last value.

    def _selected_homes(self, homes: list[Home]) -> list[Home]:
        """Return the homes that the user chose."""
        selected = self.config_entry.options.get(CONF_HOMES)
        return [home for home in homes if selected is None or home.id in selected]

    def first_data(self) -> FirstDataAPIResponse:
        """Return what Nest would send at startup, for every home on the account."""
        return FirstDataAPIResponse(
            weather_for_structures={},
            service_urls={},
            _2fa_enabled=False,
            updated_buckets=self._buckets(self._homes),
        )

    @callback
    def async_publish(self) -> None:
        """Pass what changed on to the entities."""
        if not self.last_update_success:
            return
        entry_data = self.config_entry.runtime_data
        entry_data.stream_health.async_record_response()
        for content in self._buckets(self._selected_homes(self._homes)):
            bucket = Bucket(**content)
            held = (
                entry_data.widget_tracks
                if bucket.type == BucketType.WIDGET_TRACK
                else entry_data.devices
            )
            if bucket.object_key in held and held[bucket.object_key] != bucket:
                held[bucket.object_key] = bucket
                async_dispatcher_send(self.hass, bucket.object_key, bucket)

    def _buckets(self, homes: Iterable[Home]) -> list[dict[str, Any]]:
        """Return the buckets that Nest would send for these homes."""
        buckets: list[dict[str, Any]] = []
        for home in homes:
            rooms = sorted({protect.room for protect in home.protects if protect.room})
            buckets += [
                _bucket(
                    f"{BucketType.STRUCTURE}.{home.id}",
                    {
                        "name": home.name,
                        "swarm": [
                            f"{TOPAZ_PREFIX}{self._nest_ids[protect.id]}"
                            for protect in home.protects
                        ],
                    },
                ),
                _bucket(
                    f"{BucketType.WHERE}.{home.id}",
                    {"wheres": [{"where_id": room, "name": room} for room in rooms]},
                ),
            ]
            for protect in home.protects:
                state = self.data.get(protect.id)
                protect_id = self._nest_ids[protect.id]
                identifier = self._registered.get(protect_id)
                buckets += [
                    _bucket(
                        f"{TOPAZ_PREFIX}{protect_id}",
                        _topaz(protect, identifier, state),
                    ),
                    _bucket(
                        f"{BucketType.WIDGET_TRACK}.{protect_id}",
                        {"online": state.online if state else None},
                    ),
                ]
        return buckets

    def diagnostics(self) -> dict[str, Any]:
        """Return what helps to work out a problem, without anything personal."""
        return {
            "access_tokens_issued": self.client.access_tokens_issued,
            "failures_in_a_row": self._failures,
            "auth_failures_in_a_row": self._auth_failures,
            "last_error": str(self.last_exception) if self.last_exception else None,
            "protects_without_nest_id": sum(
                protect.nest_id is None
                for home in self._homes
                for protect in home.protects
            ),
            # Shows the words that Google used for a state that isn't recognised.
            "readings": {
                f"{TOPAZ_PREFIX}{self._nest_ids[protect_id]}": state.shareable
                for protect_id, state in self.data.items()
            },
        }


def _with_protects(homes: Iterable[Home]) -> list[Home]:
    return [home for home in homes if home.protects]


def _protect_ids(homes: Iterable[Home]) -> set[str]:
    return {protect.id for home in homes for protect in home.protects}


def _has_no_readings(state: ProtectState | None) -> bool:
    """Return whether Google left a Protect out, or only said that it's offline."""
    return state is None or (
        not state.online and state.smoke is state.co is AlarmState.UNKNOWN
    )


def _bucket(object_key: str, value: dict[str, Any]) -> dict[str, Any]:
    return {
        "object_key": object_key,
        "object_revision": 0,
        "object_timestamp": 0,
        "value": value,
    }


def _topaz(
    protect: Protect, identifier: str | None, state: ProtectState | None
) -> dict[str, Any]:
    """Return the value of a Protect's bucket.

    Only what Foyer sends is included, because each key creates an entity. The home is
    left out, because it would add a link to Nest's website to the device.
    """
    return {
        # Keeps the device that a Protect already has.
        "serial_number": identifier,
        "model": protect.model,
        "software_version": protect.software_version,
        "where_id": protect.room,
        # Names the device. Several Protects can be in one room, such as a hallway.
        "description": protect.name,
        "wired_or_battery": None if protect.wired is None else int(not protect.wired),
        "replace_by_date_utc_secs": _utc_secs(protect.replace_by),
        "smoke_status": ALARM_STATUS.get(state.smoke) if state else None,
        "co_status": ALARM_STATUS.get(state.co) if state else None,
        "hushed_state": state.hushed if state else None,
        "battery_health_state": (
            BATTERY_IS_LOW.get(state.battery or "") if state else None
        ),
        # Nest sends millivolts.
        "battery_level": (
            round(state.battery_volts * 1000) if state and state.battery_volts else None
        ),
    }


def _utc_secs(value: datetime | None) -> int | None:
    return int(value.timestamp()) if value else None
