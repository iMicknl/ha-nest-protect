"""Tests for reading homes and Protects."""

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from custom_components.nest_protect.aiofoyer import (
    AlarmState,
    FoyerAuthError,
    FoyerClient,
    FoyerError,
    FoyerRefusedError,
    FoyerResponseError,
    Home,
    Protect,
    ProtectState,
)
from custom_components.nest_protect.aiofoyer.auth import TOKEN_URL

from .conftest import (
    ATTRIBUTES,
    HARDWARE,
    HOMES_URL,
    ID,
    OTHER_IDS,
    STATES_URL,
    TOKEN_REPLY,
    TYPE,
    device,
    error_reply,
    home,
    homes_reply,
    state,
    states_reply,
)

PROTECT = Protect(
    id="id-1",
    name="Hallway Protect",
    room="Hallway",
    model="Nest Protect",
    software_version="5.0rc38",
    wired=True,
    replace_by=datetime(2029, 10, 24, 7, 0, tzinfo=UTC),
    nest_id="18B4300000000001",
)
HOME = Home("home", "Home", (PROTECT,))


@pytest.fixture
def client(google, session) -> FoyerClient:
    """Return a client that can get an access token."""
    google.post(TOKEN_URL, json=TOKEN_REPLY)
    return FoyerClient(session, "secret-refresh-token")


@pytest.fixture
def read_protects(google, client) -> Callable[..., Awaitable[tuple[Protect, ...]]]:
    """Return a function that reads the Protects of a home, given its devices."""

    async def read(*devices: list[Any], **changes: Any) -> tuple[Protect, ...]:
        google.post(HOMES_URL, content=homes_reply(home(*devices, **changes)))
        (result,) = await client.get_homes()
        return result.protects

    return read


@pytest.fixture
def read_state(google, client) -> Callable[..., Awaitable[ProtectState]]:
    """Return a function that reads a Protect's state, given what Google sends."""

    async def read(reply: list[Any]) -> ProtectState:
        google.post(STATES_URL, content=states_reply(reply))
        return (await client.get_states([HOME]))["id-1"]

    return read


async def test_get_homes_asks_for_protects_in_json(google, client) -> None:
    """Google leaves Protects out unless field 10 of the request asks for them."""
    google.post(HOMES_URL, content=homes_reply())

    await client.get_homes()

    _, _, body, headers = google.mock_calls[-1]
    assert json.loads(body)[9] == [1]
    assert headers == {
        "Authorization": "Bearer secret-access-token",
        "Content-Type": "application/json+protobuf",
    }


async def test_get_homes_reads_protects_and_their_rooms(read_protects) -> None:
    """Google gives only the ID of a Protect in its room, and the rest elsewhere."""
    assert await read_protects(device("id-1")) == (PROTECT,)


async def test_get_homes_reads_a_protect_listed_only_in_its_room(read_protects) -> None:
    """A smoke alarm must not go missing because of where Google lists it."""
    assert await read_protects(in_room=[device("id-1")]) == (PROTECT,)


async def test_get_homes_reads_a_nest_id_from_either_place(read_protects) -> None:
    """Google can send it as the main ID instead of among the others."""
    main = ["id-1", ["nest", "DEVICE_A"]]

    (protect,) = await read_protects(device("id-1", {ID: main, OTHER_IDS: None}))

    assert protect.nest_id == "A"


async def test_get_homes_ignores_other_devices(read_protects) -> None:
    """Other Nest devices and other brands' smoke alarms aren't Protects."""
    thermostat = device("id-1", {TYPE: "action.devices.types.THERMOSTAT"})
    other_brand = device("id-2", {ID: ["id-2", ["other", "x"]]})

    assert await read_protects(thermostat, other_brand) == ()


async def test_get_homes_reports_missing_details_as_unknown(read_protects) -> None:
    """A detail that Google leaves out must not become a made-up value."""
    bare = device("id-1", {HARDWARE: None, ATTRIBUTES: None, OTHER_IDS: None})

    assert await read_protects(bare) == (
        Protect("id-1", "Hallway Protect", "Hallway", None, None, None, None, None),
    )


@pytest.mark.parametrize(
    ("changes", "smoke", "co"),
    [
        pytest.param({"smoke": "smoke detected"}, "alarm", "ok", id="smoke"),
        pytest.param({"smoke": "high"}, "alarm", "ok", id="smoke-high"),
        pytest.param({"co": "carbon monoxide detected"}, "ok", "alarm", id="co"),
        pytest.param({"co": "high"}, "ok", "alarm", id="co-high"),
        pytest.param({"co": "medium"}, "ok", "alarm", id="co-medium"),
        pytest.param({"co": "low"}, "ok", "unknown", id="co-low"),
    ],
)
async def test_get_states_never_guesses_that_an_alarm_is_ok(
    read_state, changes, smoke, co
) -> None:
    """Only Google's exact all-clear text reads as OK."""
    result = await read_state(state("id-1", **changes))

    assert (result.smoke, result.co) == (smoke, co)


async def test_get_states_reads_a_hushed_alarm(read_state) -> None:
    """Silencing either sensor counts as hushed."""
    result = await read_state(
        state("id-1", smoke="smoke detected", smoke_silence="SILENCED")
    )

    assert result.hushed is True


async def test_get_states_reports_an_empty_state_as_unknown(read_state) -> None:
    """A Protect without any sensor data must not read as OK."""
    assert await read_state([["id-1"]]) == ProtectState(
        online=None,
        smoke=AlarmState.UNKNOWN,
        co=AlarmState.UNKNOWN,
        hushed=None,
        battery=None,
    )


async def test_access_token_is_renewed_before_it_expires(
    google, client, freezer
) -> None:
    """A token is reused for most of its hour, and never used up to the end."""
    google.post(HOMES_URL, content=homes_reply())

    await client.get_homes()
    freezer.tick(timedelta(minutes=54))
    await client.get_homes()
    assert client.access_tokens_issued == 1

    freezer.tick(timedelta(minutes=2))
    await client.get_homes()
    assert client.access_tokens_issued == 2


async def test_rejected_sign_in_is_not_retried_forever(google, client) -> None:
    """A new access token that is also rejected means that the sign-in has ended."""
    google.post(HOMES_URL, status=401, content=error_reply("Ended"))

    with pytest.raises(FoyerAuthError, match="Ended"):
        await client.get_homes()

    assert google.call_count == 4


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param(
            {"status": 403, "content": error_reply("No scope")},
            FoyerRefusedError,
            id="refused",
        ),
        pytest.param({"text": "<html>"}, FoyerResponseError, id="not-json"),
        pytest.param(
            {"content": homes_reply(home(device("")))},
            FoyerResponseError,
            id="protect-without-id",
        ),
    ],
)
async def test_failures_do_not_ask_for_a_new_sign_in(
    google, client, reply, expected
) -> None:
    """Signing in again can't fix any of these."""
    google.post(HOMES_URL, **reply)

    with pytest.raises(FoyerError) as caught:
        await client.get_homes()

    assert type(caught.value) is expected
