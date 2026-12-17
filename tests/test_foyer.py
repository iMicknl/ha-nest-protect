"""Tests for entries that read Protects from Google Home instead of Nest.

Only Google's replies are fake, so these tests also cover the Foyer client. A request
to any address without a fake reply, such as one of Nest's, fails the test.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult, FlowResultType
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.nest_protect.aiofoyer.auth import REDIRECT_URI, TOKEN_URL
from custom_components.nest_protect.const import DOMAIN
from custom_components.nest_protect.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)

from .aiofoyer.conftest import (
    ATTRIBUTES,
    HOMES_URL,
    OTHER_IDS,
    STATES_URL,
    TOKEN_REPLY,
    attributes,
    device,
    error_reply,
    home,
    homes_reply,
    id_token,
    offline_state,
    state,
    states_reply,
)
from .conftest import COOKIES, ISSUE_TOKEN

SERIAL = "06AA01AC012345AB"
NEST_KEY = "topaz.18B4300000000001"
SMOKE = "binary_sensor.my_hallway_smoke"


class FakeGoogle:
    """A Google account with one home. Tests change the attributes, and then wait."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Answer each address that an entry is allowed to contact."""
        self.mocker = mocker
        self.protects = ["id-1"]
        self.homes: bytes | None = None
        self.states = [state("id-1")]
        self.states_status = 200
        self.homes_status = 200
        self.token_reply: dict[str, Any] = TOKEN_REPLY
        mocker.post(TOKEN_URL, side_effect=self._tokens)
        mocker.post(HOMES_URL, side_effect=self._homes)
        mocker.post(STATES_URL, side_effect=self._states)

    def count(self, url: str) -> int:
        """Return how many times an address was contacted."""
        return sum(str(call[1]) == url for call in self.mocker.mock_calls)

    async def _tokens(self, *_: object) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse("post", TOKEN_URL, json=self.token_reply)

    async def _homes(self, *_: object) -> AiohttpClientMockResponse:
        devices = [device(protect) for protect in self.protects]
        content = self.homes or homes_reply(home(*devices))
        return _reply(HOMES_URL, content, self.homes_status)

    async def _states(self, *_: object) -> AiohttpClientMockResponse:
        if self.states_status != 200:
            return _reply(STATES_URL, error_reply("No"), self.states_status)
        return _reply(STATES_URL, states_reply(*self.states))


def _reply(url: str, content: bytes, status: int = 200) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse("post", url, status, content)


@pytest.fixture
def google(aioclient_mock: AiohttpClientMocker) -> FakeGoogle:
    """Return a fake of Google."""
    return FakeGoogle(aioclient_mock)


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry that signed in to Google Home."""
    return _add_entry(
        hass, unique_id="google.123", data={"foyer_token": "secret-refresh-token"}
    )


@pytest.fixture
def nest_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Return an entry that signed in to Nest, and has one Protect."""
    entry = _add_entry(
        hass,
        unique_id="user.1",
        data={"issue_token": ISSUE_TOKEN, "cookies": COOKIES},
    )
    _register(hass, entry, SERIAL, NEST_KEY)
    return entry


def _add_entry(hass: HomeAssistant, data: dict, **kwargs: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, data={"account_type": "production", **data}, **kwargs
    )
    entry.add_to_hass(hass)
    return entry


def _register(
    hass: HomeAssistant, entry: MockConfigEntry, serial: str, key: str
) -> dr.DeviceEntry:
    """Register a device that an entry got from Nest, with an entity the user renamed."""
    registered = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, serial)},
        configuration_url="https://home.nest.com/protect",
    )
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        DOMAIN,
        f"{key}-smoke_status",
        suggested_object_id="my_hallway_smoke",
        config_entry=entry,
        device_id=registered.id,
    )
    return registered


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def _wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, **time: int
) -> None:
    """Let time pass, in steps that are longer than any wait between two readings."""
    end = timedelta(**time)
    step = min(end, timedelta(minutes=6))
    while end > timedelta(0):
        freezer.tick(step)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        end -= step


def _state(hass: HomeAssistant, name: str, platform: str = "binary_sensor") -> str:
    """Return the state of the entity whose unique ID ends with a name."""
    entities = er.async_get(hass).entities.values()
    (entity_id,) = [
        entity.entity_id
        for entity in entities
        if entity.domain == platform and entity.unique_id.endswith(f"-{name}")
    ]
    return hass.states.get(entity_id).state


# --- Setup


async def test_switching_from_nest_keeps_devices_and_entities(
    hass: HomeAssistant, google: FakeGoogle, nest_entry: MockConfigEntry
) -> None:
    """Nest's ID is all that links a Protect to the serial number that Nest sent."""
    (before,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), nest_entry.entry_id
    )
    hass.config_entries.async_update_entry(nest_entry, data={"foyer_token": "secret"})

    await _set_up(hass, nest_entry)

    (after,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), nest_entry.entry_id
    )
    assert after.id == before.id
    assert after.configuration_url is None
    assert hass.states.get(SMOKE).state == "off"
    entities = er.async_entries_for_config_entry(
        er.async_get(hass), nest_entry.entry_id
    )
    assert {e.unique_id.partition("-")[0] for e in entities} == {NEST_KEY}


async def test_a_quiet_protect(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """Every value that Foyer sends has an entity, and no others are created."""
    await _set_up(hass, entry)

    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    states = {
        (entity.domain, entity.unique_id.partition("-")[2]): (
            current.state if (current := hass.states.get(entity.entity_id)) else None
        )
        for entity in entities
    }
    assert states == {
        ("binary_sensor", "smoke_status"): "off",
        ("binary_sensor", "co_status"): "off",
        ("binary_sensor", "hushed_state"): "off",
        ("binary_sensor", "battery_health_state"): "off",
        ("binary_sensor", "is_online"): "on",
        ("sensor", "battery_level"): "99",
        ("sensor", "smoke_status"): "ok",
        ("sensor", "co_status"): "ok",
        ("sensor", "replace_by_date_utc_secs"): "2029-10-24",
        # Off by default, as it is for Nest.
        ("sensor", "battery_voltage"): None,
    }


@pytest.mark.parametrize(
    ("states", "smoke", "alarm_state", "co"),
    [
        pytest.param(
            [state("id-1", smoke="smoke detected")],
            "on",
            "emergency",
            "off",
            id="smoke",
        ),
        pytest.param(
            [state("id-1", co="carbon monoxide detected")], "off", "ok", "on", id="co"
        ),
        pytest.param(
            [state("id-1", smoke="a new word")],
            "unknown",
            "unknown",
            "off",
            id="unrecognised",
        ),
    ],
)
async def test_alarm_states_reach_the_entities(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    *,
    states: list,
    smoke: str,
    alarm_state: str,
    co: str,
) -> None:
    """Anything but a clear all-clear must never show as one."""
    await _set_up(hass, entry)
    google.states = states

    await _wait(hass, freezer, seconds=31)

    assert _state(hass, "smoke_status") == smoke
    assert _state(hass, "smoke_status", "sensor") == alarm_state
    assert _state(hass, "co_status") == co


async def test_a_new_protect_is_placed_in_its_room(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """It keeps its own name, because a room can have more than one Protect."""
    await _set_up(hass, entry)

    (added,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert ar.async_get(hass).async_get_area(added.area_id).name == "Hallway"
    assert added.name == "Nest Protect (Hallway Protect)"


async def test_an_earlier_nest_session_is_removed(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """It would otherwise stay on disk for as long as the entry does."""
    key = f"nest_protect_{entry.entry_id}"
    hass_storage[key] = {"version": 1, "data": {"nest_session": {"access_token": "x"}}}

    await _set_up(hass, entry)

    assert key not in hass_storage


async def test_a_protect_without_a_nest_id_is_still_added(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry, caplog
) -> None:
    """A second copy of a Protect is better than a smoke alarm that's missing."""
    google.homes = homes_reply(home(device("id-1", {OTHER_IDS: None})))

    await _set_up(hass, entry)

    assert _state(hass, "smoke_status") == "off"
    assert "Google sent no Nest ID for 1 Protect(s)" in caplog.text


async def test_only_protects_of_other_homes_are_removed(
    hass: HomeAssistant, google: FakeGoogle, nest_entry: MockConfigEntry
) -> None:
    """Foyer doesn't list temperature sensors, so a missing one proves nothing."""
    _register(hass, nest_entry, "SENSOR", "kryptonite.18B4300000000009")
    _register(hass, nest_entry, "06AA01AC00000002", "topaz.18B4300000000002")
    google.homes = _two_homes()
    hass.config_entries.async_update_entry(
        nest_entry, data={"foyer_token": "secret"}, options={"homes": ["home-1"]}
    )

    await _set_up(hass, nest_entry)

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), nest_entry.entry_id)
    assert {next(iter(d.identifiers))[1] for d in devices} == {SERIAL, "SENSOR"}


def _two_homes() -> bytes:
    """Return a GetHomeGraph reply with one Protect in each of two homes."""
    return homes_reply(
        home(device("id-1"), uuid="home-1", name="Home 1"),
        home(device("id-2"), uuid="home-2", name="Home 2"),
    )


@pytest.mark.parametrize(
    ("status", "entry_state", "flows"),
    [
        pytest.param(503, ConfigEntryState.SETUP_RETRY, 0, id="outage"),
        pytest.param(401, ConfigEntryState.SETUP_ERROR, 1, id="signed-out"),
    ],
)
async def test_setup_failures(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    *,
    status: int,
    entry_state: ConfigEntryState,
    flows: int,
) -> None:
    """Only a rejected sign-in asks the user to do something."""
    google.homes_status = status

    await _set_up(hass, entry)

    assert entry.state is entry_state
    assert len(hass.config_entries.flow.async_progress()) == flows


async def test_setup_is_retried_if_google_lists_no_protects(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """An entry without Protects would look healthy while watching nothing."""
    google.protects = []

    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.SETUP_RETRY


# --- Polling


async def test_entities_are_unavailable_during_a_long_outage(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An old all-clear must not pass for a live one."""
    await _set_up(hass, entry)
    await _wait(hass, freezer, seconds=31)
    google.states_status = 503

    await _wait(hass, freezer, seconds=31)
    assert _state(hass, "smoke_status") == "off"

    await _wait(hass, freezer, minutes=6)
    assert _state(hass, "smoke_status") == "unavailable"

    google.states_status = 200
    await _wait(hass, freezer, minutes=6)
    assert _state(hass, "smoke_status") == "off"


async def test_reauthentication_starts_after_three_rejections(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Signing in again takes several steps, so one odd reply isn't enough."""
    await _set_up(hass, entry)
    google.states_status = 401

    await _wait(hass, freezer, seconds=31)
    await _wait(hass, freezer, seconds=31)
    assert not hass.config_entries.flow.async_progress()

    await _wait(hass, freezer, seconds=61)
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"
    assert _state(hass, "smoke_status") == "unavailable"


async def test_a_new_protect_is_added(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The list of Protects is read again every hour."""
    await _set_up(hass, entry)
    google.protects = ["id-1", "id-2"]

    await _wait(hass, freezer, minutes=66)

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 2


async def test_details_are_refreshed_every_hour(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """What rarely changes must still reach the entities without a restart."""
    await _set_up(hass, entry)
    changed = device("id-1", {ATTRIBUTES: attributes(expires="1919055600")})
    google.homes = homes_reply(home(changed))

    await _wait(hass, freezer, minutes=66)

    assert _state(hass, "replace_by_date_utc_secs", "sensor") == "2030-10-24"


async def test_an_alarm_still_arrives_when_the_hourly_refresh_fails(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The state of a Protect matters more than its details."""
    await _set_up(hass, entry)
    await _wait(hass, freezer, minutes=54)
    assert google.count(HOMES_URL) == 1
    google.homes_status = 503
    google.states = [state("id-1", smoke="smoke detected")]

    await _wait(hass, freezer, minutes=6)

    assert google.count(HOMES_URL) == 2
    assert _state(hass, "smoke_status") == "on"


@pytest.mark.parametrize(
    "states",
    [
        pytest.param([], id="left-out"),
        pytest.param([[["id-1"]]], id="empty"),
        pytest.param([offline_state("id-1")], id="offline"),
    ],
)
async def test_a_protect_that_disappears_is_unknown(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
    states: list[Any],
) -> None:
    """It can miss two replies, but mustn't stay at what could be an all-clear."""
    await _set_up(hass, entry)
    google.homes = homes_reply()
    await _wait(hass, freezer, minutes=66)
    google.states = states

    await _wait(hass, freezer, seconds=31)
    await _wait(hass, freezer, seconds=31)
    assert _state(hass, "smoke_status") == "off"

    await _wait(hass, freezer, seconds=31)
    assert _state(hass, "smoke_status") == "unknown"


async def test_a_protect_that_drops_offline_keeps_its_last_readings(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Protects often drop offline for a moment, and Google then sends no readings."""
    await _set_up(hass, entry)
    google.states = [offline_state("id-1")]

    await _wait(hass, freezer, seconds=31)

    assert _state(hass, "is_online") == "off"
    assert _state(hass, "smoke_status") == "off"
    assert _state(hass, "co_status") == "off"
    assert _state(hass, "battery_level", "sensor") == "99"


async def test_an_alarm_from_an_offline_protect_still_arrives(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The last readings must not hide an alarm that Google does send."""
    await _set_up(hass, entry)
    google.states = [state("id-1", online=False, smoke="smoke detected")]

    await _wait(hass, freezer, seconds=31)

    assert _state(hass, "smoke_status") == "on"


async def test_unloading_stops_polling(
    hass: HomeAssistant,
    google: FakeGoogle,
    entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A reload must not leave a second poll behind."""
    await _set_up(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    readings = google.count(STATES_URL)
    await _wait(hass, freezer, minutes=12)

    assert google.count(STATES_URL) == readings


# --- Diagnostics


async def test_diagnostics_help_without_giving_anything_away(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """People attach these to public issues."""
    google.states = [state("id-1", smoke="a new word")]
    await _set_up(hass, entry)
    (registered,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), entry.entry_id
    )

    reports = [
        json.dumps(await async_get_config_entry_diagnostics(hass, entry)),
        json.dumps(await async_get_device_diagnostics(hass, entry, registered)),
    ]

    for report in reports:
        assert "a new word" in report
        assert "secret" not in report.lower()
        assert SERIAL not in report
        assert "Hallway" not in report


# --- Signing in


async def _open_form(
    hass: HomeAssistant, entry: MockConfigEntry | None = None
) -> FlowResult:
    """Return the Google Home form, for a new entry or to reconfigure one."""
    if entry:
        result = await entry.start_reconfigure_flow(hass)
    else:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"account_type": "production"}
        )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"method": "google_home"}
    )


async def _paste(
    hass: HomeAssistant, form: FlowResult, code: str = "4/0Acode"
) -> FlowResult:
    """Sign in with the form's link, and submit the address Google redirects to."""
    login_url = form["description_placeholders"]["login_url"]
    login_state = login_url.partition("&state=")[2].partition("&")[0]
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"redirect": f"{REDIRECT_URI}?state={login_state}&code={code}"},
    )
    await hass.async_block_till_done()
    return result


async def test_signing_in_creates_an_entry(
    hass: HomeAssistant, google: FakeGoogle
) -> None:
    """The entry holds the one narrow token, and nothing for Nest."""
    result = await _paste(hass, await _open_form(hass))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Nest Protect (secret@example.com)"
    assert result["data"] == {
        "account_type": "production",
        "foyer_token": "secret-refresh-token",
    }
    assert result["result"].unique_id == "google.123"
    assert result["result"].state is ConfigEntryState.LOADED


async def test_choosing_homes(hass: HomeAssistant, google: FakeGoogle) -> None:
    """Only the Protects of the chosen home are added."""
    google.homes = _two_homes()
    form = await _paste(hass, await _open_form(hass))
    assert form["step_id"] == "homes"

    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"homes": ["home-1"]}
    )
    await hass.async_block_till_done()

    assert result["options"] == {"homes": ["home-1"]}
    (registered,) = dr.async_entries_for_config_entry(
        dr.async_get(hass), result["result"].entry_id
    )
    assert registered.identifiers == {(DOMAIN, NEST_KEY)}
    (request,) = [
        json.loads(body)
        for _, url, body, _ in google.mocker.mock_calls
        if str(url) == STATES_URL
    ]
    assert request == [[["id-1"]]]


async def test_switching_an_entry_replaces_its_nest_credentials(
    hass: HomeAssistant, google: FakeGoogle, nest_entry: MockConfigEntry
) -> None:
    """Nest's home IDs mean nothing to Google, so the homes are chosen again."""
    hass.config_entries.async_update_entry(nest_entry, options={"homes": ["nest-id"]})
    form = await _paste(hass, await _open_form(hass, nest_entry))
    assert form["step_id"] == "homes"

    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"homes": ["secret-home-id"]}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert nest_entry.unique_id == "google.123"
    assert nest_entry.options == {}
    assert nest_entry.data == {
        "account_type": "production",
        "foyer_token": "secret-refresh-token",
    }
    assert hass.states.get(SMOKE).state == "off"


async def test_signing_in_again(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """Re-authenticating with the same account replaces the token, and nothing else."""
    await _set_up(hass, entry)
    before = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    google.token_reply = {**TOKEN_REPLY, "refresh_token": "another-token"}

    result = await _paste(hass, await _open_form(hass, entry))

    assert result["reason"] == "reconfigure_successful"
    assert entry.data["foyer_token"] == "another-token"
    after = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [item.id for item in after] == [item.id for item in before]


async def test_another_google_account_is_refused(
    hass: HomeAssistant, google: FakeGoogle, entry: MockConfigEntry
) -> None:
    """An entry stays with the account that it was created for."""
    google.token_reply = {**TOKEN_REPLY, "id_token": id_token(sub="456")}

    result = await _paste(hass, await _open_form(hass, entry))

    assert result["reason"] == "wrong_account"
    assert entry.data["foyer_token"] == "secret-refresh-token"


@pytest.mark.parametrize(
    "protect",
    [
        pytest.param(device("id-2"), id="other-protects"),
        pytest.param(device("id-1", {OTHER_IDS: None}), id="no-nest-ids"),
    ],
)
async def test_nest_entry_is_untouched_if_its_protects_are_not_found(
    hass: HomeAssistant, google: FakeGoogle, nest_entry: MockConfigEntry, protect: list
) -> None:
    """Carrying on would add every Protect again, under new IDs."""
    google.homes = homes_reply(home(protect))

    result = await _paste(hass, await _open_form(hass, nest_entry))

    assert result["reason"] == "protects_not_found"
    assert nest_entry.data["cookies"] == COOKIES


async def test_protects_of_another_entry_are_refused(
    hass: HomeAssistant, google: FakeGoogle, nest_entry: MockConfigEntry
) -> None:
    """Two entries with the same Protects would fight over their entities."""
    result = await _paste(hass, await _open_form(hass))

    assert result["reason"] == "already_configured"


async def test_wrong_value_can_be_corrected(
    hass: HomeAssistant, google: FakeGoogle
) -> None:
    """Copying the wrong line from developer tools is an easy mistake."""
    form = await _open_form(hass)
    form = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"redirect": "https://accounts.google.com/signin"}
    )
    assert form["errors"] == {"base": "invalid_redirect"}

    result = await _paste(hass, form)

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_trying_again_after_an_outage_does_not_need_a_new_code(
    hass: HomeAssistant, google: FakeGoogle
) -> None:
    """Google accepts each code only once."""
    google.homes_status = 503
    form = await _paste(hass, await _open_form(hass))
    assert form["errors"] == {"base": "cannot_connect"}

    google.homes_status = 200
    result = await _paste(hass, form)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    exchanges = [
        form
        for _, url, form, _ in google.mocker.mock_calls
        if str(url) == TOKEN_URL and form["grant_type"] == "authorization_code"
    ]
    assert len(exchanges) == 1


async def test_refusal_does_not_blame_what_was_pasted(
    hass: HomeAssistant, google: FakeGoogle
) -> None:
    """Copying the address again can't fix this."""
    google.homes_status = 403

    form = await _paste(hass, await _open_form(hass))

    assert form["errors"] == {"base": "unknown"}


async def test_account_without_protects(
    hass: HomeAssistant, google: FakeGoogle
) -> None:
    """It's probably the wrong Google account, so let the user try another."""
    google.protects = []

    form = await _paste(hass, await _open_form(hass))

    assert form["errors"] == {"base": "no_protects"}
