"""Read homes and Protects from Foyer.

In what it returns, `None` and `UNKNOWN` both mean that Google didn't say.

Google sends each message as a list, where the first item is field 1 and so on. The
field numbers come from homebridge-nest-accfactory (Apache License 2.0):
https://github.com/n0rt0nthec4t/homebridge-nest-accfactory
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from .auth import (
    AccessToken,
    FoyerAuthError,
    FoyerRefusedError,
    FoyerResponseError,
    post,
    refresh_access_token,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from aiohttp import ClientSession

_LOGGER = logging.getLogger(__name__)

FOYER_URL = (
    "https://googlehomefoyer-pa.googleapis.com/$rpc/google.internal.home.foyer.v1."
)
_CONTENT_TYPE = "application/json+protobuf"

# Google leaves Nest Protects out of the list of devices unless it's asked for them.
_UNHIDE_PROTECTS = [1]

_SMOKE = "sensorState.currentSensorStateData.SmokeLevel"
_CO = "sensorState.currentSensorStateData.CarbonMonoxideLevel"
_NEST_ID_PREFIX = "DEVICE_"
_BATTERY = "charging.capacityRemainingPercentage"
_LOWEST_VOLTS, _HIGHEST_VOLTS = 3, 6

type RawValue = str | float | bool

# Raw values that say nothing personal. Others could be anything that Google adds.
SHAREABLE = ("sensorState.", "deviceStatus.", "charging.")


class AlarmState(StrEnum):
    """The state of a smoke or carbon monoxide sensor."""

    OK = "ok"
    ALARM = "alarm"
    UNKNOWN = "unknown"


# Any other value is UNKNOWN. Never guess that an alarm is OK.
_SMOKE_STATES = {
    "no smoke detected": AlarmState.OK,
    "smoke detected": AlarmState.ALARM,
    "high": AlarmState.ALARM,
}
_CO_STATES = {
    "no carbon monoxide detected": AlarmState.OK,
    "carbon monoxide detected": AlarmState.ALARM,
    "high": AlarmState.ALARM,
    "medium": AlarmState.ALARM,
}


@dataclass(frozen=True, slots=True)
class Protect:
    """A Nest Protect, and the details of it that rarely change."""

    id: str
    name: str
    room: str | None
    model: str | None
    software_version: str | None
    wired: bool | None
    replace_by: datetime | None
    nest_id: str | None
    """The ID that Nest's own app and website use."""

    @classmethod
    def from_reply(cls, device: list[Any], room: str | None) -> Protect:
        """Read a device from a GetHomeGraph reply."""
        attributes = {_get(item, 1): _get(item, 2) for item in _items(device, 20, 1)}
        energy = attributes.get("supportedEnergySources")
        sources = {_get(source, 3) for source in _items(energy, 6, 1)}
        ids = [_get(other, 2) for other in _items(device, 39, 1)]
        nest_ids = [
            other.removeprefix(_NEST_ID_PREFIX)
            for other in (*ids, _get(device, 1, 2, 2))
            if other and other.startswith(_NEST_ID_PREFIX)
        ]
        return cls(
            id=_get(device, 1, 1),
            name=_get(device, 4) or "",
            room=room,
            model=_get(device, 17, 2) or None,
            software_version=_get(device, 17, 4) or None,
            wired="WIRE" in sources if sources & {"WIRE", "BATTERY"} else None,
            replace_by=_timestamp(_get(attributes.get("expiryDate"), 3) or ""),
            nest_id=nest_ids[0] if nest_ids else None,
        )


@dataclass(frozen=True, slots=True)
class Home:
    """A home, and the Protects in it."""

    id: str
    name: str
    protects: tuple[Protect, ...]


@dataclass(frozen=True, slots=True)
class ProtectState:
    """What a Protect is reporting now."""

    online: bool | None
    smoke: AlarmState
    co: AlarmState
    hushed: bool | None
    battery: str | None
    """Google's description: full, high, medium, low or critically_low."""
    battery_volts: float | None = None
    """To the nearest 0.05 V."""
    raw: Mapping[str, RawValue] = field(default_factory=dict, compare=False, repr=False)
    """Everything Google sent, to work out a state that isn't recognised."""

    @property
    def shareable(self) -> dict[str, RawValue]:
        """Return the raw values that are safe to put in a log or a report."""
        return {k: v for k, v in self.raw.items() if k.startswith(SHAREABLE)}

    @classmethod
    def from_reply(cls, state: list[Any]) -> ProtectState:
        """Read a device from a GetTraits reply."""
        raw = {
            name: value
            for category in _items(state, 2)
            for trait in _items(category, 2)
            for name, value in _flatten(
                f"{_get(category, 1)}.{_get(trait, 1)}", _get(trait, 2)
            )
        }
        online = raw.get("deviceStatus.online")
        battery = raw.get("charging.descriptiveCapacityRemaining")
        return cls(
            online=online if isinstance(online, bool) else None,
            smoke=_alarm_state("smoke", raw, _SMOKE, _SMOKE_STATES),
            co=_alarm_state("CO", raw, _CO, _CO_STATES),
            hushed=_hushed(raw),
            battery=battery if isinstance(battery, str) and battery else None,
            battery_volts=_battery_volts(raw),
            raw=raw,
        )


def _get(message: Any, *path: int) -> Any:
    """Return the field at a path of field numbers, or None if Google left it out."""
    for number in path:
        if not isinstance(message, list) or len(message) < number:
            return None
        message = message[number - 1]
    return message


def _items(message: Any, *path: int) -> list[Any]:
    """Return a repeated field, which Google leaves out when it's empty."""
    return _get(message, *path) or []


def _flatten(name: str, value: Any) -> Iterator[tuple[str, RawValue]]:
    """Turn a nested value into plain ones, each with a dotted name."""
    if (number := _get(value, 2)) is not None:
        yield name, float(number)
    elif (text := _get(value, 3)) is not None:
        yield name, text
    elif (boolean := _get(value, 4)) is not None:
        yield name, bool(boolean)  # Google sends 1 or 0.
    for item in _items(value, 5, 1):
        yield from _flatten(f"{name}.{_get(item, 1)}", _get(item, 2))
    for index, item in enumerate(_items(value, 6, 1)):
        # A Protect's sensors are a list, where each one has a name.
        names = [_get(i, 2, 3) for i in _items(item, 5, 1) if _get(i, 1) == "name"]
        yield from _flatten(f"{name}.{names[0] if names else index}", item)


def _alarm_state(
    label: str,
    raw: Mapping[str, RawValue],
    sensor: str,
    states: Mapping[str, AlarmState],
) -> AlarmState:
    """Translate a sensor's state."""
    value = raw.get(f"{sensor}.currentSensorState")
    if value not in states:
        _LOGGER.debug("Unrecognised %s state: %r", label, value)
        return AlarmState.UNKNOWN
    return states[value]


def _battery_volts(raw: Mapping[str, RawValue]) -> float | None:
    """Return the voltage of a Protect's batteries.

    Google sends it as a percentage, but it's the voltage times ten, rounded down. That
    fits all 13 Protects of one account. For example, Google sent 47 where Nest's voltage
    was about 4.72 V, and 52 where it was about 5.22 V.
    """
    value = raw.get(_BATTERY)
    if not isinstance(value, float):
        return None
    # The middle of what it could be.
    volts = (value + 0.5) / 10
    return volts if _LOWEST_VOLTS < volts < _HIGHEST_VOLTS else None


def _hushed(raw: Mapping[str, RawValue]) -> bool | None:
    """Return whether an alarm has been silenced."""
    silences = {raw.get(f"{sensor}.alarmSilenceState") for sensor in (_SMOKE, _CO)}
    if "SILENCED" in silences:
        return True
    # Nothing is sounding, so there is nothing to silence.
    return False if silences == {"DISALLOWED"} else None


def _timestamp(seconds: str) -> datetime | None:
    """Translate Unix seconds, which Google sends as text."""
    try:
        timestamp = datetime.fromtimestamp(int(seconds), UTC)
    except ValueError:
        return None
    return timestamp if timestamp.timestamp() > 0 else None


class FoyerClient:
    """Read homes and Protects from Foyer."""

    def __init__(self, session: ClientSession, refresh_token: str) -> None:
        """Initialize with the refresh token from signing in."""
        self._session = session
        self._refresh_token = refresh_token
        self._access_token: AccessToken | None = None
        self.access_tokens_issued = 0

    async def get_homes(self) -> list[Home]:
        """Return every home on the account, with its Protects."""
        reply = await self._call(
            "StructuresService/GetHomeGraph",
            # Fields 3 and 10
            [None, None, str(uuid.uuid4()), *[None] * 6, _UNHIDE_PROTECTS],
        )
        # The reply also has each home's street address, which must never be logged.
        return [
            Home(_get(home, 1), _get(home, 2) or "", _protects(home))
            for home in _items(reply, 2)
        ]

    async def get_states(self, homes: Iterable[Home]) -> dict[str, ProtectState]:
        """Return the state of each Protect by its ID.

        A Protect that Google leaves out of the reply is left out of the result too.
        Treat it as unavailable, rather than as still being in its last state.
        """
        wanted = sorted({protect.id for home in homes for protect in home.protects})
        if not wanted:
            return {}
        reply = await self._call(
            "HomeControlService/GetTraits", [[[device_id] for device_id in wanted]]
        )
        return {
            device_id: ProtectState.from_reply(state)
            for state in _items(reply, 1)
            if (device_id := _get(state, 1, 1)) in wanted
        }

    async def _call(self, method: str, request: list[Any]) -> Any:
        """Call a Foyer method."""
        status, content = await self._post(method, request)
        if status == HTTPStatus.UNAUTHORIZED:
            # Google can end an access token early, so try once with a new one.
            self._access_token = None
            status, content = await self._post(method, request)

        if status != HTTPStatus.OK:
            reason = f"HTTP {status} {_get(content, 2) or ''}".strip()
            if status == HTTPStatus.UNAUTHORIZED:
                raise FoyerAuthError(f"{method} rejected the sign-in: {reason}")
            raise FoyerRefusedError(f"{method} was refused: {reason}")
        if content is None:
            raise FoyerResponseError(f"{method} sent an unreadable reply")
        return content

    async def _post(self, method: str, request: list[Any]) -> tuple[int, Any]:
        """Send a request with a valid access token."""
        if self._access_token is None or not self._access_token.is_usable:
            self._access_token = await refresh_access_token(
                self._session, self._refresh_token
            )
            self.access_tokens_issued += 1
        return await post(
            self._session,
            FOYER_URL + method,
            json.dumps(request),
            {
                "Authorization": f"Bearer {self._access_token.value}",
                "Content-Type": _CONTENT_TYPE,
            },
        )


def _is_protect(device: list[Any]) -> bool:
    """Return whether a device is a Nest Protect, not another brand's smoke alarm."""
    return _get(device, 6) == "action.devices.types.SMOKE_DETECTOR" and (
        _get(device, 1, 2, 1) or ""
    ).startswith("nest")


def _protects(home: list[Any]) -> tuple[Protect, ...]:
    """Return the Protects of a home."""
    # Google lists a device in full under the home, and often only by its ID in a room.
    in_rooms = [
        (device, _get(room, 3))
        for room in _items(home, 6)
        for device in _items(room, 5)
    ]
    rooms = {_get(device, 1, 1): room for device, room in in_rooms}

    protects: dict[str, Protect] = {}
    for device in (*_items(home, 7), *(device for device, _ in in_rooms)):
        if not _is_protect(device):
            continue
        if not (device_id := _get(device, 1, 1)):
            raise FoyerResponseError("Google listed a Protect without an ID")
        protect = Protect.from_reply(device, rooms.get(device_id))
        protects.setdefault(device_id, protect)
    return tuple(protects.values())
