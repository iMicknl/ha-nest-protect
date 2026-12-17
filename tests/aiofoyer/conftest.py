"""A stand-in for the two Google services that aiofoyer calls.

Replies use the layout of real ones, captured by homebridge-nest-accfactory, with
made-up IDs, names and dates.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from aiohttp import ClientSession
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.nest_protect.aiofoyer.client import FOYER_URL

HOMES_URL = f"{FOYER_URL}StructuresService/GetHomeGraph"
STATES_URL = f"{FOYER_URL}HomeControlService/GetTraits"

# Field numbers of a device, for tests that change one
ID, TYPE, HARDWARE, ATTRIBUTES, OTHER_IDS = 1, 6, 17, 20, 39


def id_token(**claims: str) -> str:
    """Return an ID token, as Google sends when the user signs in."""
    content = {"sub": "123", "email": "secret@example.com", **claims}
    payload = base64.urlsafe_b64encode(json.dumps(content).encode()).rstrip(b"=")
    return f"header.{payload.decode()}.signature"


TOKEN_REPLY = {
    "access_token": "secret-access-token",
    "refresh_token": "secret-refresh-token",
    "expires_in": 3599,
    "scope": "openid https://www.googleapis.com/auth/nest-account",
    "id_token": id_token(),
}


def _message(fields: dict[int, Any]) -> list[Any]:
    """Return a message as Google sends it: a list, where field 1 comes first."""
    return [fields.get(number) for number in range(1, max(fields) + 1)]


def attributes(expires: str) -> list[Any]:
    """Return the attributes of a Protect that's wired and has batteries."""
    sources = [_message({3: "WIRE"}), _message({3: "BATTERY"})]
    return [
        [
            ["expiryDate", _message({3: expires})],
            ["supportedEnergySources", _message({6: [sources]})],
        ]
    ]


def device(device_id: str, changes: dict[int, Any] | None = None) -> list[Any]:
    """Return a Protect as GetHomeGraph lists it."""
    return _message(
        {
            ID: [device_id, ["nest-home-assistant-prod", "z.2.2.other"]],
            4: "Hallway Protect",
            TYPE: "action.devices.types.SMOKE_DETECTOR",
            HARDWARE: ["NEST", "Nest Protect", None, "5.0rc38"],
            ATTRIBUTES: attributes(expires="1887519600"),
            OTHER_IDS: [[["PHX", f"DEVICE_18B430000000000{device_id[-1:]}"]]],
            **(changes or {}),
        }
    )


def home(
    *devices: list[Any],
    uuid: str = "secret-home-id",
    name: str = "Secret Street",
    in_room: list[Any] | None = None,
) -> list[Any]:
    """Return a home that lists devices as Google does: by ID in a room, and in full."""
    room = _message({3: "Hallway", 5: in_room or [[item[0]] for item in devices]})
    return _message({1: uuid, 2: name, 6: [room], 7: [*devices]})


def homes_reply(*homes: list[Any]) -> bytes:
    """Return a GetHomeGraph reply."""
    return json.dumps([None, [*homes]]).encode()


def state(
    device_id: str,
    *,
    online: bool = True,
    smoke: str = "no smoke detected",
    co: str = "no carbon monoxide detected",
    smoke_silence: str = "DISALLOWED",
) -> list[Any]:
    """Return a Protect's state as GetTraits sends it."""

    def sensor(name: str, level: str, silence: str) -> list[Any]:
        values = {
            "name": name,
            "currentSensorState": level,
            "alarmState": "IDLE",
            "alarmSilenceState": silence,
        }
        return _message({5: [[[k, _message({3: v})] for k, v in values.items()]]})

    sensors = [
        sensor("SmokeLevel", smoke, smoke_silence),
        sensor("CarbonMonoxideLevel", co, "DISALLOWED"),
    ]
    traits = {
        ("deviceStatus", "online"): {4: int(online)},
        ("charging", "descriptiveCapacityRemaining"): {3: "full"},
        ("charging", "capacityRemainingPercentage"): {2: 52},
        ("sensorState", "currentSensorStateData"): {6: [sensors]},
    }
    return [
        [device_id],
        [
            [category, [[name, _message(value)]]]
            for (category, name), value in traits.items()
        ],
    ]


def offline_state(device_id: str) -> list[Any]:
    """Return the state of a Protect that dropped offline, which has no readings."""
    return [[device_id], [["deviceStatus", [["online", _message({4: 0})]]]]]


def states_reply(*states: list[Any]) -> bytes:
    """Return a GetTraits reply."""
    return json.dumps([[*states]]).encode()


def error_reply(message: str) -> bytes:
    """Return the body of a failed Foyer call."""
    return json.dumps([7, message]).encode()


@pytest.fixture
def google() -> AiohttpClientMocker:
    """Return a mock of Google. A request to any other address fails the test."""
    return AiohttpClientMocker()


@pytest.fixture
async def session(google: AiohttpClientMocker) -> AsyncGenerator[ClientSession]:
    """Return an aiohttp session that is connected to the mock."""
    async with google.create_session(asyncio.get_running_loop()) as client_session:
        yield client_session
