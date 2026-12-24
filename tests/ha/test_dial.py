"""The volume dial as a tuning dial, on a speaker whose firmware was not changed.

The speaker is two stand-ins, as in a home that plays through Music Assistant:
the player that is tuned, and the device's own player, whose volume is all the
dial shows of itself. A stand-in for the volume action moves the device's
volume the way the device would report it.
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import Context, HomeAssistant, ServiceCall, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL, Response
from custom_components.static_radio.const import CONF_DIALS, CONF_SPEAKERS, DOMAIN, TITLE
from custom_components.static_radio.dial import (
    ARMED_S,
    REST_S,
    SAY_REST_S,
    TUNE_LIMIT_S,
    TUNE_REST_S,
    announcer_for,
    clicks_in,
    volume_player_for,
)

START = datetime(2026, 11, 11, 18, 0, 0, tzinfo=UTC)  # inside the saved schedule's day
SPEAKER = "media_player.kitchen_speaker"  # the player that is tuned
OWN = "media_player.kitchen_puck_media_player"  # the device's own player
BUTTON = "event.kitchen_puck_button_press"
VOICE = "assist_satellite.kitchen_puck_assist_satellite"  # what says a name at once
SWITCH = "switch.kitchen_puck_static_dial"  # added by the custom firmware
PLACE = "number.kitchen_puck_static_dial_station"  # the place its LED ring shows
HOLD = "switch.kitchen_puck_static_dial_hold_to_tune"  # its other switch, never the dial's
# The firmware entities' unique ids as Home Assistant's ESPHome integration
# writes them: ending in the entity's name since 2026.11, in its object id before.
FIRMWARE_IDS = {
    "name": {
        SWITCH: "20:F8:3B:00:00:01/0/switch/Static dial",
        PLACE: "20:F8:3B:00:00:01/0/number/Static dial station",
        HOLD: "20:F8:3B:00:00:01/0/switch/Static dial: hold to tune",
    },
    "object_id": {
        SWITCH: "20:f8:3b:00:00:01-switch-static_dial",
        PLACE: "20:f8:3b:00:00:01-number-static_dial_station",
        HOLD: "20:f8:3b:00:00:01-switch-static_dial__hold_to_tune",
    },
}
HOME = 0.25  # the volume the speaker is at


@pytest.fixture(autouse=True)
def _quiet_world(freezer: FrozenDateTimeFactory) -> Iterator[None]:
    freezer.move_to(START)

    async def fetch(_url: str, _headers: Mapping[str, str]) -> Response:
        return Response(404, {}, b"")

    with patch("custom_components.static_radio.feed.feed_fetch", lambda _hass, _session: fetch):
        yield


@pytest.fixture
def played(hass: HomeAssistant) -> list[ServiceCall]:
    calls: list[ServiceCall] = async_mock_service(hass, "media_player", "play_media")
    return calls


@pytest.fixture
def put_back(hass: HomeAssistant) -> list[float]:
    """Every volume the speaker was set to. The device then reports it, as a real one does."""
    asked: list[float] = []

    async def volume_set(call: ServiceCall) -> None:
        asked.append(call.data["volume_level"])
        hass.states.async_set(OWN, "idle", {"volume_level": call.data["volume_level"]})

    hass.services.async_register("media_player", "volume_set", volume_set)
    return asked


async def _set_up(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    text: str,
    *,
    dial: bool = True,
    voice: bool = False,
    firmware: bool = False,
    ids: str = "name",
) -> MockConfigEntry:
    aioclient_mock.get(SCHEDULE_URL, text=text)
    options = {CONF_SPEAKERS: [SPEAKER], CONF_DIALS: {SPEAKER: BUTTON} if dial else {}}
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, data={}, options=options)
    entry.add_to_hass(hass)
    puck = MockConfigEntry(domain="esphome")
    puck.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=puck.entry_id, identifiers={("esphome", "puck")}
    )
    entities = er.async_get(hass)
    extra = [*([VOICE] if voice else []), *([SWITCH, PLACE, HOLD] if firmware else [])]
    for entity_id in (OWN, BUTTON, *extra):
        domain, name = entity_id.split(".")
        unique_id = FIRMWARE_IDS[ids].get(entity_id, name)
        entities.async_get_or_create(
            domain, "esphome", unique_id, suggested_object_id=name, device_id=device.id
        )
    hass.states.async_set(OWN, "idle", {"volume_level": HOME})
    if firmware:
        hass.states.async_set(SWITCH, "off")
        hass.states.async_set(PLACE, "0")
        hass.states.async_set(HOLD, "off")
    hass.states.async_set(BUTTON, "2026-11-12T17:00:00.000+00:00", {"event_type": "triple_press"})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # In Home Assistant and in reach: a speaker that is not is refused (play.py).
    if hass.states.get(SPEAKER) is None:
        hass.states.async_set(SPEAKER, "idle")
    return entry


async def _press(hass: HomeAssistant, freezer: FrozenDateTimeFactory, kind: str) -> None:
    freezer.tick(timedelta(seconds=1))
    stamp = datetime.now(UTC).isoformat()
    hass.states.async_set(BUTTON, stamp, {"event_type": kind})
    await hass.async_block_till_done()


async def _turn(hass: HomeAssistant, to: float, context: Context | None = None) -> None:
    """The device reports a new volume, as it does after a click of its dial."""
    hass.states.async_set(OWN, "idle", {"volume_level": to}, context=context)
    await hass.async_block_till_done()


async def _rest(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def _volume(hass: HomeAssistant) -> float:
    state = hass.states.get(OWN)
    assert state is not None
    level: float = state.attributes["volume_level"]
    return level


def _stations(played: list[ServiceCall]) -> list[str]:
    return [call.data["media_content_id"].rsplit("/", 1)[1] for call in played]


def test_a_change_of_volume_is_clicks_only_in_whole_steps() -> None:
    assert clicks_in(0.05) == 1
    assert clicks_in(-0.05) == -1
    assert clicks_in(0.2) == 4  # a flick arrives as one change of several steps
    assert clicks_in(0.0499999) == 1
    assert clicks_in(0.07) == 0  # somebody moved a slider
    assert clicks_in(0.0) == 0


async def test_the_dial_is_read_from_the_devices_own_player(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, schedule_text: str
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    assert volume_player_for(hass, BUTTON, SPEAKER) == OWN
    assert volume_player_for(hass, "event.nowhere", SPEAKER) == SPEAKER


async def test_without_a_double_press_the_dial_is_volume(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)

    await _turn(hass, 0.30)
    await _press(hass, freezer, "triple_press")  # another press does not arm it
    await _turn(hass, 0.35)
    await _rest(hass, freezer, 1)

    assert played == []
    assert put_back == []


async def test_after_a_double_press_each_click_is_a_station_and_the_volume_is_put_back(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.30)  # one click; the stand-in device then reports 0.25 again
    assert put_back == [HOME]
    assert played == []  # not until the dial rests
    await _rest(hass, freezer, REST_S)
    # Never tuned before, so the first click lands on the first station.
    assert _stations(played) == ["news_01.flac"]

    await _turn(hass, 0.30)
    await _turn(hass, 0.30)  # two slow clicks, each put back in between
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[1:] == ["learn_01.flac"]

    await _turn(hass, 0.20)  # and one back
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[2:] == ["work_01.flac"]
    assert set(put_back) == {HOME}
    assert _volume(hass) == HOME


async def test_a_flick_is_counted_by_its_size_and_a_long_turn_goes_round_the_dial(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.40)  # three clicks in one update
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[1:] == ["nature_01.flac"]

    await _turn(hass, 0.75)  # ten clicks: past Unite, round to News and one on
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[2:] == ["sheila_01.flac"]


async def test_the_dial_brought_back_to_the_station_that_is_playing_loads_nothing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _plays(hass, "idle", None)
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _plays(hass, "playing", "Static News")
    await _rest(hass, freezer, 60)

    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)  # on to Work
    await _turn(hass, 0.20)  # and back to News, which never stopped
    await _rest(hass, freezer, REST_S)

    assert _stations(played) == ["news_01.flac"]


async def test_the_dial_brought_back_to_a_station_that_was_stopped_plays_it(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    # The first click always leaves the station the speaker was last on, so
    # one on and one back is how a listener lands on it. With the speaker
    # silent that is a station to play, not nothing to do.
    await _plays(hass, "idle", None)
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _plays(hass, "playing", "Static News")
    await _rest(hass, freezer, 60)
    await _plays(hass, "idle", None)  # the listener stops it
    await _rest(hass, freezer, 600)

    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)
    await _turn(hass, 0.20)
    await _rest(hass, freezer, REST_S)

    assert _stations(played) == ["news_01.flac", "news_01.flac"]


async def test_the_dial_goes_back_to_volume_when_it_has_been_left_alone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)
    await _rest(hass, freezer, ARMED_S - 1)  # a click keeps it armed for ARMED_S more
    await _turn(hass, 0.30)
    await _rest(hass, freezer, ARMED_S + 1)
    assert len(played) == 2

    await _turn(hass, 0.30)  # now a plain volume change
    await _rest(hass, freezer, 1)
    assert len(played) == 2
    assert _volume(hass) == 0.30


async def test_a_volume_somebody_set_is_kept_and_is_not_a_click(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.30, Context(user_id="someone"))  # a whole step, but a person's
    await _turn(hass, 0.42)  # not a whole number of steps: a slider
    await _rest(hass, freezer, REST_S)
    assert played == []
    assert put_back == []

    await _turn(hass, 0.47)  # a click from there is put back to there
    await _rest(hass, freezer, REST_S)
    assert put_back == [0.42]
    assert len(played) == 1


@pytest.mark.parametrize("aimed_at", [OWN, SPEAKER])
async def test_a_volume_set_by_voice_is_kept_and_is_not_a_click(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    aimed_at: str,
) -> None:
    """ "Set the volume to 50 percent", said to the device just after a double press.

    Home Assistant's voice satellite asks under a bare Context(), with no user
    in it, so the change cannot be told from clicks by its context alone.
    """
    asked: list[tuple[str, float]] = []

    async def volume_set(call: ServiceCall) -> None:
        asked.append((call.data["entity_id"], call.data["volume_level"]))
        # The device reports the new volume: under the call's context when its
        # own player was asked, under none when another player passed it on.
        context = call.context if call.data["entity_id"] == OWN else None
        hass.states.async_set(
            OWN, "idle", {"volume_level": call.data["volume_level"]}, context=context
        )

    hass.services.async_register("media_player", "volume_set", volume_set)
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")

    await hass.services.async_call(
        "media_player",
        "volume_set",
        {"entity_id": aimed_at, "volume_level": 0.50},
        blocking=True,
        context=Context(),
    )
    await hass.async_block_till_done()
    await _rest(hass, freezer, REST_S)
    assert asked == [(aimed_at, 0.50)]  # nothing put back
    assert played == []

    # It is the volume kept from then on: a click is put back to it.
    await _rest(hass, freezer, 5)
    await _turn(hass, 0.55)
    await _rest(hass, freezer, REST_S)
    assert asked[-1] == (SPEAKER, 0.50)
    assert len(played) == 1


async def test_a_press_remembered_across_a_restart_does_not_arm_the_dial_and_a_new_one_does(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    hass.states.async_set(BUTTON, "unavailable")
    await hass.async_block_till_done()
    # Back after a restart, showing a double press made an hour ago.
    hass.states.async_set(BUTTON, "2026-11-12T17:00:00.000+00:00", {"event_type": "double_press"})
    await hass.async_block_till_done()
    await _turn(hass, 0.30)
    await _rest(hass, freezer, 1)
    assert played == []

    # A button that has not been pressed since the restart reads "unknown".
    hass.states.async_set(BUTTON, "unknown")
    await hass.async_block_till_done()
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.35)
    await _rest(hass, freezer, REST_S)
    assert len(played) == 1


async def _spin(hass: HomeAssistant, until: Callable[[], bool] | None = None) -> None:
    """Let what is ready run, without waiting for a load that is being held up."""
    for _ in range(2000):
        await asyncio.sleep(0)
        if until is not None and until():
            return


async def _rest_while_loading(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    seconds: float,
    until: Callable[[], bool] | None = None,
) -> None:
    """As _rest, for when a load is held up and block_till_done would never return."""
    await _spin(hass)
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await _spin(hass, until)


async def test_a_turn_made_while_a_station_loads_is_tuned_after_it_not_lost(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    put_back: list[float],
) -> None:
    loading = asyncio.Event()  # set once the slow load may finish
    asked: list[str] = []
    in_flight = 0
    most_at_once = 0

    async def play(call: ServiceCall) -> None:
        nonlocal in_flight, most_at_once
        asked.append(call.data["media_content_id"].rsplit("/", 1)[1])
        in_flight += 1
        most_at_once = max(most_at_once, in_flight)
        if len(asked) == 2:
            await loading.wait()  # the first load made by the dial is a slow one
        in_flight -= 1

    hass.services.async_register("media_player", "play_media", play)
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")
    try:
        hass.states.async_set(OWN, "idle", {"volume_level": 0.30})  # on one, to Learn
        await _rest_while_loading(hass, freezer, REST_S, lambda: len(asked) == 2)
        assert asked[1:] == ["learn_01.flac"]  # and Learn is still loading

        hass.states.async_set(OWN, "idle", {"volume_level": 0.20})  # back one, to Work
        await _rest_while_loading(hass, freezer, REST_S)
    finally:
        loading.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert asked[1:] == ["learn_01.flac", "work_01.flac"]  # it ends where the dial is
    assert most_at_once == 1


async def test_a_load_that_never_finishes_does_not_hold_the_dial_for_good(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    put_back: list[float],
) -> None:
    stuck = asyncio.Event()  # never set while the test looks: the speaker stopped answering
    asked: list[str] = []

    async def play(call: ServiceCall) -> None:
        asked.append(call.data["media_content_id"].rsplit("/", 1)[1])
        if len(asked) == 2:
            await stuck.wait()

    hass.services.async_register("media_player", "play_media", play)
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")
    try:
        hass.states.async_set(OWN, "idle", {"volume_level": 0.30})  # on one, to Learn
        await _rest_while_loading(hass, freezer, REST_S, lambda: len(asked) == 2)
        hass.states.async_set(OWN, "idle", {"volume_level": 0.30})  # and one more, to Weird
        await _rest_while_loading(hass, freezer, REST_S)
        assert asked[1:] == ["learn_01.flac"]  # Weird waits its turn

        await _rest_while_loading(hass, freezer, TUNE_LIMIT_S, lambda: len(asked) == 3)
        assert asked[1:] == ["learn_01.flac", "weird_01.flac"]
    finally:
        stuck.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_click_that_arrives_with_the_volume_being_put_back_is_still_counted(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    async_mock_service(hass, "media_player", "volume_set")  # asked for, but slow to land
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.35)  # two clicks
    await _turn(hass, 0.45)  # two more before the volume is back
    await _turn(hass, 0.35)  # put back to 0.25 and two more clicks, as one change
    await _turn(hass, 0.25)  # put back, and nothing else
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[1:] == ["make_01.flac"]  # six along from News


async def test_a_device_that_can_speak_says_each_station_at_once_and_loads_the_one_stopped_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True)
    assert announcer_for(hass, BUTTON) == VOICE
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")

    # Three clicks, each well inside the wait before a station is loaded.
    for _ in range(3):
        await _turn(hass, 0.30)
        await _rest(hass, freezer, SAY_REST_S)
        await _rest(hass, freezer, 0.5)
    assert [call.data["message"] for call in said] == ["Learn", "Weird", "Nature"]
    assert said[0].data["entity_id"] == VOICE
    assert said[0].data["preannounce"] is False
    assert len(played) == 1  # nothing loaded while the dial is still being turned

    await _rest(hass, freezer, TUNE_REST_S)
    assert _stations(played)[1:] == ["nature_01.flac?quiet=1"]  # the name was said already

    # One click on and one back: both names are said, and nothing is loaded again.
    await _turn(hass, 0.30)
    await _rest(hass, freezer, SAY_REST_S)
    await _turn(hass, 0.20)
    await _rest(hass, freezer, SAY_REST_S)
    await _rest(hass, freezer, TUNE_REST_S)
    assert [call.data["message"] for call in said][3:] == ["SHEILA B", "Nature"]
    assert len(played) == 2


async def test_names_heard_out_one_by_one_load_only_the_station_stopped_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _press(hass, freezer, "double_press")

    # A click every 1.4 s: the pace of someone hearing each name out, measured.
    for _ in range(4):
        await _turn(hass, 0.30)
        await _rest(hass, freezer, SAY_REST_S)
        await _rest(hass, freezer, 1.4 - SAY_REST_S)
    assert [call.data["message"] for call in said] == ["Work", "Learn", "Weird", "Nature"]
    assert len(played) == 1

    await _rest(hass, freezer, TUNE_REST_S)
    assert _stations(played)[1:] == ["nature_01.flac?quiet=1"]


async def test_a_click_on_from_the_last_station_comes_round_to_the_first(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Unite"}, blocking=True
    )
    await _press(hass, freezer, "double_press")

    # Unite is the last station: two clicks on from it, heard out one by one.
    for _ in range(2):
        await _turn(hass, 0.30)
        await _rest(hass, freezer, SAY_REST_S)
        await _rest(hass, freezer, 1.0)
    assert [call.data["message"] for call in said] == ["News", "Work"]

    await _rest(hass, freezer, TUNE_REST_S)
    assert _stations(played)[1:] == ["work_01.flac?quiet=1"]

    # And one click back from the first station is the last.
    await _press(hass, freezer, "double_press")
    for _ in range(2):
        await _turn(hass, 0.20)
        await _rest(hass, freezer, SAY_REST_S)
        await _rest(hass, freezer, 1.0)
    assert [call.data["message"] for call in said][2:] == ["News", "Unite"]


async def test_the_volume_kept_does_not_follow_drift_or_the_end_of_the_range(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.26)  # the device, by itself
    await _turn(hass, 0.31)  # a click from there
    await _rest(hass, freezer, REST_S)
    assert put_back == [HOME]  # back to where it was when armed, not to 0.26
    assert len(played) == 1

    # Nearly silent: a click down is cut short at 0, and 0 is not kept.
    await _rest(hass, freezer, ARMED_S + 1)
    await _turn(hass, 0.02)
    await _press(hass, freezer, "double_press")
    await _turn(hass, 7.450581e-09)  # how the reference speaker reports 0
    await _rest(hass, freezer, REST_S)
    assert put_back[-1] == 0.02
    assert _volume(hass) == 0.02
    # A click down from the first station comes round to the last.
    assert _stations(played)[1:] == ["unite_01.flac"]


async def test_a_volume_put_back_unseen_is_put_back_again_when_the_dial_is_volume_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
) -> None:
    asked: list[float] = []

    async def volume_set(call: ServiceCall) -> None:
        asked.append(call.data["volume_level"])
        if len(asked) > 1:  # the first lands with the next click, in one report
            hass.states.async_set(OWN, "idle", {"volume_level": call.data["volume_level"]})

    hass.services.async_register("media_player", "volume_set", volume_set)
    await _set_up(hass, aioclient_mock, schedule_text)
    await _press(hass, freezer, "double_press")

    await _turn(hass, 0.30)  # one click; the volume is asked back to 0.25
    # The device puts it back and takes one more click, and reports 0.30 once:
    # Home Assistant has 0.30 already, so it sees no change.
    await _turn(hass, 0.30)
    await _rest(hass, freezer, REST_S)
    assert asked == [HOME]

    await _rest(hass, freezer, ARMED_S)
    assert asked == [HOME, HOME]
    assert _volume(hass) == HOME


async def test_a_station_chosen_another_way_mid_turn_is_where_the_next_click_starts(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)  # on one, to Learn
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[1:] == ["learn_01.flac"]

    # Unite, picked on the dashboard while the dial is still armed.
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Unite"}, blocking=True
    )
    await _rest(hass, freezer, 1)
    await _turn(hass, 0.30)  # one on from Unite comes round to News
    await _rest(hass, freezer, REST_S)
    assert _stations(played)[2:] == ["unite_01.flac", "news_01.flac"]


async def test_a_station_chosen_another_way_before_the_dial_rests_is_not_overturned(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)  # on one, to Learn, which is said and not yet loaded
    await _rest(hass, freezer, SAY_REST_S)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Unite"}, blocking=True
    )
    await _rest(hass, freezer, TUNE_REST_S)
    assert _stations(played)[1:] == ["unite_01.flac"]  # Learn is not loaded over it

    await _turn(hass, 0.30)
    await _rest(hass, freezer, SAY_REST_S)
    await _rest(hass, freezer, TUNE_REST_S)
    assert [call.data["message"] for call in said] == ["Learn", "News"]
    assert _stations(played)[2:] == ["news_01.flac?quiet=1"]


async def test_a_name_the_device_was_too_busy_to_say_is_said_on_the_next_click(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True)
    said: list[str] = []
    busy = True  # another announcement is playing on the satellite, once

    async def announce(call: ServiceCall) -> None:
        nonlocal busy
        if busy:
            busy = False
            raise HomeAssistantError("The satellite is busy")
        said.append(call.data["message"])

    hass.services.async_register("assist_satellite", "announce", announce)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)  # to Work, whose name the device cannot say
    await _rest(hass, freezer, SAY_REST_S)
    await _rest(hass, freezer, TUNE_REST_S)
    assert said == []
    assert _stations(played)[1:] == ["work_01.flac"]  # so the stream opens with it

    # Four clicks a second apart: each name said, and only the last loaded.
    for _ in range(4):
        await _turn(hass, 0.30)
        await _rest(hass, freezer, SAY_REST_S)
        await _rest(hass, freezer, 1.0 - SAY_REST_S)
    await _rest(hass, freezer, TUNE_REST_S)
    assert said == ["Learn", "Weird", "Nature", "SHEILA B"]
    assert _stations(played)[2:] == ["sheila_01.flac?quiet=1"]


@pytest.fixture
def device(hass: HomeAssistant) -> None:
    """A flashed device's switches and number, which take what they are asked for."""

    async def turn(call: ServiceCall) -> None:
        targets = call.data["entity_id"]
        for entity_id in [targets] if isinstance(targets, str) else targets:
            hass.states.async_set(entity_id, "on" if call.service == "turn_on" else "off")

    async def set_value(call: ServiceCall) -> None:
        targets = call.data["entity_id"]
        for entity_id in [targets] if isinstance(targets, str) else targets:
            hass.states.async_set(entity_id, str(float(call.data["value"])))

    hass.services.async_register("switch", "turn_on", turn)
    hass.services.async_register("switch", "turn_off", turn)
    hass.services.async_register("number", "set_value", set_value)


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None
    return state.state


async def _plays(hass: HomeAssistant, state: str, title: str | None) -> None:
    hass.states.async_set(SPEAKER, state, {"media_title": title} if title else {})
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_custom_firmware_clicks_tune_with_no_double_press_and_no_volume_change(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
    device: None,
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, voice=True, firmware=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )

    for _ in range(2):
        await _press(hass, freezer, "dial_clockwise")
        await _rest(hass, freezer, SAY_REST_S)
    await _press(hass, freezer, "dial_anticlockwise")
    await _rest(hass, freezer, SAY_REST_S)
    assert [call.data["message"] for call in said] == ["Learn", "Weird", "Learn"]
    assert _state(hass, PLACE) == "3.0"  # Learn is the third station on the dial

    await _rest(hass, freezer, TUNE_REST_S)
    assert _stations(played)[1:] == ["learn_01.flac?quiet=1"]
    assert put_back == []  # the firmware never moved the volume

    # A double press arms nothing on this firmware: a volume step stays a volume step.
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)
    await _rest(hass, freezer, TUNE_REST_S)
    assert put_back == []
    assert len(played) == 2


async def test_custom_firmware_tunes_by_its_dial_only_while_static_plays(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
) -> None:
    await _plays(hass, "idle", None)
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    assert _state(hass, SWITCH) == "off"

    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await _plays(hass, "playing", "Static Weird")
    assert _state(hass, SWITCH) == "on"
    assert _state(hass, PLACE) == "4.0"  # where the ring's LED is lit on the next turn

    # The device restarts and comes back with its switch off, as it boots.
    hass.states.async_set(SWITCH, "unavailable")
    await hass.async_block_till_done()
    hass.states.async_set(SWITCH, "off")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, SWITCH) == "on"

    await _rest(hass, freezer, 60)  # past the time a station is given to start
    await _plays(hass, "playing", "Jazz FM")
    assert _state(hass, SWITCH) == "off"  # the dial is the volume dial for everything else


@pytest.mark.parametrize("ids", ["name", "object_id"])
async def test_custom_firmware_is_found_by_either_form_of_its_unique_id(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    played: list[ServiceCall],
    device: None,
    ids: str,
) -> None:
    # Home Assistant 2026.11 changed how an ESPHome unique id ends, from the
    # object id to the name. Matched on the old ending only, the firmware went
    # unfound and the dial stayed the volume dial.
    await _plays(hass, "idle", None)
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True, ids=ids)

    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await _plays(hass, "playing", "Static Weird")
    assert _state(hass, SWITCH) == "on"
    assert _state(hass, PLACE) == "4.0"
    assert _state(hass, HOLD) == "off"  # the hold-to-tune switch is not the dial's


async def test_custom_firmware_is_shown_the_station_again_when_the_integration_reloads(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    played: list[ServiceCall],
    device: None,
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    # The device was flashed, or restarted: its number is back at 0.
    hass.states.async_set(PLACE, "0")
    selector = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{entry.entry_id}_{SPEAKER}_station"
    )
    assert selector is not None
    mock_restore_cache(hass, [State(selector, "Weird")])
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, PLACE) == "4.0"


@pytest.mark.parametrize("renamed", ["selector", "switch", "place"])
async def test_custom_firmware_is_followed_after_an_entity_is_renamed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    played: list[ServiceCall],
    device: None,
    renamed: str,
) -> None:
    # Renaming an entity id does not reload the integration. Read once at
    # setup, the old id found nothing afterwards and the dial stopped following.
    await _plays(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    registry = er.async_get(hass)
    switch, place = SWITCH, PLACE
    if renamed == "selector":
        old = registry.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_{SPEAKER}_station")
        assert old is not None
        registry.async_update_entity(old, new_entity_id="select.kitchen_station")
    else:
        # The device's own entity: Home Assistant moves its state to the new id.
        old = SWITCH if renamed == "switch" else PLACE
        new = f"{old.split('.')[0]}.renamed_{renamed}"
        state = hass.states.get(old)
        assert state is not None
        registry.async_update_entity(old, new_entity_id=new)
        hass.states.async_remove(old)
        hass.states.async_set(new, state.state)
        switch, place = (new, PLACE) if renamed == "switch" else (SWITCH, new)
    await hass.async_block_till_done(wait_background_tasks=True)

    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await _plays(hass, "playing", "Static Weird")
    assert _state(hass, switch) == "on"
    assert _state(hass, place) == "4.0"


@pytest.mark.parametrize("how", ["button_cleared", "speaker_removed", "unloaded"])
async def test_custom_firmware_gets_its_volume_dial_back_when_the_dial_is_no_longer_watched(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
    how: str,
) -> None:
    # Left on with nothing watching, a turn of the device's dial fires a click
    # nobody reads and no longer moves the volume, until the device reboots.
    await _plays(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await _plays(hass, "playing", "Static Weird")
    assert _state(hass, SWITCH) == "on"

    if how == "unloaded":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        # The Configure screen saved with the dial's button, or its speaker, taken off.
        speakers = [] if how == "speaker_removed" else [SPEAKER]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_SPEAKERS: speakers, CONF_DIALS: {}}
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, SWITCH) == "off"


async def test_custom_firmware_switch_stays_on_through_a_reload_while_static_plays(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    played: list[ServiceCall],
) -> None:
    """With a device that answers after the call returns, as an ESPHome one does."""
    waiting: list[tuple[str, str, Context]] = []

    async def turn(call: ServiceCall) -> None:
        waiting.append((call.data["entity_id"], call.service, call.context))

    async def device_answers() -> None:
        while waiting:
            entity_id, service, context = waiting.pop(0)
            hass.states.async_set(
                entity_id, "on" if service == "turn_on" else "off", context=context
            )
            await hass.async_block_till_done(wait_background_tasks=True)

    for name in ("turn_on", "turn_off"):
        hass.services.async_register("switch", name, turn)
    async_mock_service(hass, "number", "set_value")
    await _plays(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Weird"}, blocking=True
    )
    await _plays(hass, "playing", "Static Weird")
    await device_answers()
    assert _state(hass, SWITCH) == "on"

    # The new Dial reads the switch still on; the old one's "off" comes after.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await device_answers()
    assert _state(hass, SWITCH) == "on"


async def test_custom_firmware_switch_is_on_while_static_plays_when_the_device_answers_late(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A change of station on a speaker that reports "idle" between two streams."""
    waiting: list[tuple[str, str, Context]] = []

    async def turn(call: ServiceCall) -> None:
        # The device answers a moment later, under the request's context, as
        # Home Assistant writes an entity's state after a call to it.
        state = "on" if call.service == "turn_on" else "off"
        waiting.append((call.data["entity_id"], state, call.context))

    async def device_answers() -> None:
        while waiting:
            entity_id, state, context = waiting.pop(0)
            hass.states.async_set(entity_id, state, context=context)
            await hass.async_block_till_done(wait_background_tasks=True)

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(PLACE, str(float(call.data["value"])))

    async def play(call: ServiceCall) -> None:
        # The speaker stops the stream it is on before it takes the new one.
        speaker = hass.states.get(SPEAKER)
        if speaker is not None and speaker.state == "playing":
            hass.states.async_set(SPEAKER, "idle", {})

    for name in ("turn_on", "turn_off"):
        hass.services.async_register("switch", name, turn)
    hass.services.async_register("number", "set_value", set_value)
    hass.services.async_register("media_player", "play_media", play)

    await _plays(hass, "idle", None)
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "News"}, blocking=True
    )
    await _plays(hass, "playing", "Static News")
    await device_answers()
    assert _state(hass, SWITCH) == "on"
    await _rest(hass, freezer, 60)  # well past the time a station is given to start

    await _press(hass, freezer, "dial_clockwise")  # on one, to Weird
    await _rest(hass, freezer, TUNE_REST_S + 0.1)
    await device_answers()
    await _plays(hass, "playing", "Static Weird")
    await device_answers()
    await _rest(hass, freezer, 60)
    assert _state(hass, SWITCH) == "on"


async def test_custom_firmware_shows_a_station_chosen_another_way_mid_turn(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "dial_clockwise")  # on one, to Learn
    await _rest(hass, freezer, TUNE_REST_S + 0.1)
    assert _state(hass, PLACE) == "3.0"

    # Unite, asked for by voice while the dial still keeps its place.
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Unite"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, PLACE) == "9.0"  # Unite is the ninth and last station

    await _press(hass, freezer, "dial_clockwise")
    await _rest(hass, freezer, TUNE_REST_S + 0.1)
    assert _state(hass, PLACE) == "1.0"
    assert _stations(played)[1:] == ["learn_01.flac", "unite_01.flac", "news_01.flac"]


async def test_custom_firmware_clicks_in_one_millisecond_each_count(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    freezer.tick(timedelta(seconds=1))
    # Home Assistant stamps an event to the millisecond, and three detents
    # handled back to back fall in one.
    stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
    for _ in range(3):
        hass.states.async_set(BUTTON, stamp, {"event_type": "dial_clockwise"})
    await hass.async_block_till_done()
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert _state(hass, PLACE) == "5.0"
    assert _stations(played)[1:] == ["nature_01.flac"]  # three along, from Work

    # The same event written again a second later is not a click.
    hass.states.async_set(BUTTON, stamp, {"event_type": "dial_clockwise"})
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert _state(hass, PLACE) == "5.0"
    assert len(played) == 2


async def test_custom_firmware_button_back_from_away_does_not_click_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "dial_clockwise")  # one click, to Learn
    last = hass.states.get(BUTTON)
    assert last is not None
    await _rest(hass, freezer, 3)
    hass.states.async_set(BUTTON, "unavailable")  # the device drops off Wi-Fi
    await hass.async_block_till_done()
    await _rest(hass, freezer, 4)
    # Back 7 s after the click, showing that click again.
    hass.states.async_set(BUTTON, last.state, dict(last.attributes))
    await hass.async_block_till_done()
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert _stations(played)[1:] == ["learn_01.flac"]

    await _press(hass, freezer, "dial_clockwise")  # and a click after it counts
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert _stations(played)[1:] == ["learn_01.flac", "weird_01.flac"]


async def test_custom_firmware_lights_no_led_for_a_station_past_the_ring(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    caplog: pytest.LogCaptureFixture,
) -> None:
    doc = json.loads(schedule_text)
    categories = doc["categories"]
    last = max(c["sort_index"] for c in categories.values())
    for n in range(4):  # nine stations today; four more make thirteen, one past the ring
        extra = copy.deepcopy(categories["sleep_01"])
        extra.update(
            id=f"extra_{n:02d}",
            display_name=f"Extra {n}",
            u_tag=f"EXTRA {n}",
            sort_index=last + 1 + n,
        )
        categories[extra["id"]] = extra

    async def turn(call: ServiceCall) -> None:
        hass.states.async_set(SWITCH, "on" if call.service == "turn_on" else "off")

    async def set_value(call: ServiceCall) -> None:
        # As Home Assistant's number does, for the overlay's 0 to 12.
        if not 0 <= call.data["value"] <= 12:
            raise ServiceValidationError(f"Value {call.data['value']} is outside 0 - 12")
        hass.states.async_set(PLACE, str(float(call.data["value"])), {"max": 12.0})

    for name in ("turn_on", "turn_off"):
        hass.services.async_register("switch", name, turn)
    hass.services.async_register("number", "set_value", set_value)
    await _set_up(hass, aioclient_mock, json.dumps(doc), firmware=True)
    hass.states.async_set(PLACE, "0", {"max": 12.0})
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Extra 2"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, PLACE) == "12.0"

    await _press(hass, freezer, "dial_clockwise")  # on to the thirteenth
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass, PLACE) == "0.0"
    assert not [r for r in caplog.records if r.name.endswith(".dial")]


async def test_clicks_after_the_integration_is_unloaded_do_nothing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
    device: None,
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text, voice=True, firmware=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await _press(hass, freezer, "dial_clockwise")  # turned, then unloaded before it rests
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    await _press(hass, freezer, "dial_clockwise")
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert said == []
    assert len(played) == 1
    assert put_back == []


async def test_one_click_after_a_reload_is_one_name_and_one_load(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    device: None,
) -> None:
    # A dial left watching after its integration reloads would answer each
    # click a second time.
    entry = await _set_up(hass, aioclient_mock, schedule_text, voice=True, firmware=True)
    said = async_mock_service(hass, "assist_satellite", "announce")
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    await _press(hass, freezer, "dial_clockwise")
    await _rest(hass, freezer, TUNE_REST_S + 1)
    assert len(said) == 1
    assert len(played) == 2


async def test_a_speaker_given_no_button_keeps_its_volume_dial(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
    played: list[ServiceCall],
    put_back: list[float],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text, dial=False)
    await _press(hass, freezer, "double_press")
    await _turn(hass, 0.30)
    await _rest(hass, freezer, 1)
    assert played == []
    assert put_back == []


async def test_a_click_made_while_a_station_loads_is_kept(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The load the dial asked for finishing is not someone else tuning the speaker."""
    loading = asyncio.Event()
    asked: list[str] = []

    async def play(call: ServiceCall) -> None:
        asked.append(call.data["media_content_id"].rsplit("/", 1)[1].split(".")[0])
        if len(asked) == 2:
            await loading.wait()

    async def turn(call: ServiceCall) -> None:
        hass.states.async_set(SWITCH, "on" if call.service == "turn_on" else "off")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(PLACE, str(float(call.data["value"])))

    hass.services.async_register("switch", "turn_on", turn)
    hass.services.async_register("switch", "turn_off", turn)
    hass.services.async_register("number", "set_value", set_value)
    hass.services.async_register("media_player", "play_media", play)
    await _set_up(hass, aioclient_mock, schedule_text, firmware=True)
    await hass.services.async_call(
        DOMAIN, "tune", {"entity_id": SPEAKER, "station": "Work"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    try:
        await _press(hass, freezer, "dial_clockwise")  # on to Learn
        await _rest_while_loading(hass, freezer, REST_S + 0.01, lambda: len(asked) == 2)
        freezer.tick(timedelta(seconds=0.05))
        stamp = datetime.now(UTC).isoformat()
        hass.states.async_set(BUTTON, stamp, {"event_type": "dial_clockwise"})  # on to Weird
        await _spin(hass)
    finally:
        loading.set()
    await _spin(hass)
    assert _state(hass, PLACE) == "4.0"  # still Weird, not back to Learn
    await _rest(hass, freezer, REST_S + 0.01)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert asked == ["work_01", "learn_01", "weird_01"]
