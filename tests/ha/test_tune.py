"""Tuning, by every way of asking: the selector, the action and the four voice intents.

Speakers are stand-ins that record what they were asked to play. No stream is
opened and nothing is fetched but the saved schedule.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import media_source
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL, Response
from custom_components.static_radio.const import CONF_SPEAKERS, DOMAIN, TITLE
from custom_components.static_radio.coordinator import REFRESH_INTERVAL
from custom_components.static_radio.resume import ON_AIR_KEY
from custom_components.static_radio.stream import CONF_STREAM_KEYS
from custom_components.static_radio.tune import (
    CANNOT_TELL,
    NO_SPEAKER,
    WHICH_SPEAKER,
    TuneError,
    speaker_for,
    tuned_station,
)

START = datetime(2026, 11, 12, 18, 0, 0, tzinfo=UTC)
KITCHEN = "media_player.kitchen_speaker"
OFFICE = "media_player.office_speaker"
DIAL = ["News", "Work", "Learn", "Weird", "Nature", "SHEILA B", "Make", "Sleep", "Unite"]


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


async def _set_up(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, text: str, speakers: list[str]
) -> MockConfigEntry:
    aioclient_mock.get(SCHEDULE_URL, text=text)
    entry = MockConfigEntry(domain=DOMAIN, title=TITLE, data={}, options={CONF_SPEAKERS: speakers})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # In Home Assistant and in reach: a speaker that is not is refused (play.py).
    for speaker in speakers:
        if hass.states.get(speaker) is None:
            hass.states.async_set(speaker, "idle")
    return entry


def _selector(hass: HomeAssistant, entry: MockConfigEntry, speaker: str) -> str:
    found = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{entry.entry_id}_{speaker}_station"
    )
    assert found is not None
    return found


def _station(hass: HomeAssistant, entry: MockConfigEntry, speaker: str) -> str:
    """The station the speaker's selector shows."""
    state = hass.states.get(_selector(hass, entry, speaker))
    assert state is not None
    return state.state


async def _tune(hass: HomeAssistant, **data: object) -> None:
    await hass.services.async_call(DOMAIN, "tune", data, blocking=True)


async def _say(
    hass: HomeAssistant, name: str, station: str | None = None, device_id: str | None = None
) -> str:
    slots = {"station": {"value": station}} if station else {}
    response = await intent.async_handle(hass, "test", name, slots, device_id=device_id)
    spoken: str = response.speech["plain"]["speech"]
    return spoken


# -- the action ------------------------------------------------------------------


async def test_tuning_by_name_plays_that_stations_stream_on_the_home_network(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])

    await _tune(hass, entity_id=KITCHEN, station="news")

    key = entry.data[CONF_STREAM_KEYS][KITCHEN]
    assert played[0].data == {
        "entity_id": KITCHEN,
        "media_content_id": f"http://10.10.10.10:8123/api/static_radio/stream/{key}/news_01.flac",
        "media_content_type": "music",
    }
    assert _station(hass, entry, KITCHEN) == "News"


async def test_with_one_speaker_set_up_it_need_not_be_named(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="Sleep")
    assert played[0].data["entity_id"] == KITCHEN
    assert "/sleep_01.flac" in played[0].data["media_content_id"]


async def test_steps_move_along_the_dial_and_round_its_ends(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    selector = _selector(hass, entry, KITCHEN)

    def state() -> str:
        found = hass.states.get(selector)
        assert found is not None
        return found.state

    await _tune(hass, step=1)  # never tuned: any step lands on the first station
    assert state() == DIAL[0]
    await _tune(hass, step=1)
    assert state() == DIAL[1]
    await _tune(hass, step=-1)
    assert state() == DIAL[0]
    await _tune(hass, step=-1)  # the dial is a circle: back from the first is the last
    assert state() == DIAL[-1]
    await _tune(hass, step=1)
    assert state() == DIAL[0]
    assert len(played) == 5


async def test_with_no_station_it_comes_back_to_the_last_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass)  # never tuned: the first on the dial
    assert "/news_01.flac" in played[-1].data["media_content_id"]
    await _tune(hass, station="Nature")
    await _tune(hass)
    assert "/nature_01.flac" in played[-1].data["media_content_id"]


async def test_a_name_that_is_not_statics_is_refused_with_the_real_names(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    with pytest.raises(ServiceValidationError, match="Static's stations are News, Work"):
        await _tune(hass, station="Jazz")
    assert played == []


async def test_two_speakers_and_none_named_is_refused(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN, OFFICE])
    with pytest.raises(ServiceValidationError, match=WHICH_SPEAKER):
        await _tune(hass, station="News")
    with pytest.raises(
        ServiceValidationError,
        match=r"^media_player.not_chosen is not one of the speakers chosen on Static Radio's "
        r"Configure screen\.$",
    ):
        await _tune(hass, entity_id="media_player.not_chosen", station="News")
    await _tune(hass, entity_id=OFFICE, station="News")
    assert [call.data["entity_id"] for call in played] == [OFFICE]


async def test_a_station_and_a_step_together_are_refused_plainly(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    with pytest.raises(ServiceValidationError, match=r"^Give a station or a step, not both\.$"):
        await _tune(hass, station="News", step=1)
    assert played == []


async def test_a_speaker_whose_selector_is_disabled_is_refused_with_the_reason(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    hass.states.async_set(KITCHEN, "idle", {"friendly_name": "Kitchen speaker"})
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    er.async_get(hass).async_update_entity(
        _selector(hass, entry, KITCHEN), disabled_by=er.RegistryEntryDisabler.USER
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    reason = "Kitchen speaker cannot be tuned while its station selector is disabled."
    with pytest.raises(ServiceValidationError, match=f"^{reason}$"):
        await _tune(hass, entity_id=KITCHEN, station="News")
    assert await _say(hass, "StaticPlay") == reason
    assert played == []


async def test_the_speaker_is_handed_the_internal_address_and_never_the_external_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    # The stream answers without sign-in, so it is for the home network only.
    await hass.config.async_update(
        internal_url="http://192.168.1.20:8123", external_url="https://radio.example.org"
    )
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    key = entry.data[CONF_STREAM_KEYS][KITCHEN]
    assert played[0].data["media_content_id"] == (
        f"http://192.168.1.20:8123/api/static_radio/stream/{key}/news_01.flac"
    )


async def test_a_speaker_that_will_not_play_keeps_its_last_station(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, schedule_text_with_links: str
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    calls = async_mock_service(hass, "media_player", "play_media")
    await _tune(hass, station="News")
    assert len(calls) == 1
    async_mock_service(
        hass, "media_player", "play_media", raise_exception=HomeAssistantError("unavailable")
    )
    with pytest.raises(HomeAssistantError):
        await _tune(hass, station="Sleep")
    assert _station(hass, entry, KITCHEN) == "News"


# -- which action a speaker is asked through ---------------------------------------


async def test_a_music_assistant_player_is_asked_through_music_assistant(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    er.async_get(hass).async_get_or_create(
        "media_player", "music_assistant", "ma-1", suggested_object_id="kitchen_speaker"
    )
    through = async_mock_service(hass, "music_assistant", "play_media")
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])

    await _tune(hass, station="News")

    key = entry.data[CONF_STREAM_KEYS][KITCHEN]
    assert played == []
    assert through[0].data == {
        "entity_id": KITCHEN,
        "media_id": f"http://10.10.10.10:8123/api/static_radio/stream/{key}/news_01.flac",
        "media_type": "radio",
    }


async def test_an_esphome_speaker_is_told_to_fetch_the_stream_itself(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    er.async_get(hass).async_get_or_create(
        "media_player", "esphome", "esp-1", suggested_object_id="kitchen_speaker"
    )
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    assert played[0].data["extra"] == {"bypass_proxy": True}


# -- the selector ------------------------------------------------------------------


async def test_choosing_on_the_selector_tunes_and_lets_the_stream_say_the_name(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": _selector(hass, entry, KITCHEN), "option": "Learn"},
        blocking=True,
    )
    assert played[0].data["media_content_id"].endswith("/learn_01.flac")  # no "quiet"


# -- by voice ----------------------------------------------------------------------


async def test_voice_tunes_and_names_the_station_and_the_stream_does_not_repeat_it(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])

    assert await _say(hass, "StaticTune", "sleep") == "Playing Static Sleep."
    assert played[-1].data["media_content_id"].endswith("/sleep_01.flac?quiet=1")
    assert await _say(hass, "StaticNext") == "Playing Static Unite."
    assert await _say(hass, "StaticNext") == "Playing Static News."
    assert await _say(hass, "StaticPrevious") == "Playing Static Unite."
    assert await _say(hass, "StaticPrevious") == "Playing Static Sleep."
    assert await _say(hass, "StaticPlay") == "Playing Static Sleep."
    assert (await _say(hass, "StaticTune", "Jazz")).startswith("Static's stations are News")
    assert len(played) == 6


async def test_every_spoken_reply_is_one_sentence_ending_in_a_period(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN, OFFICE])
    replies = [
        await _say(hass, "StaticPlay"),  # two speakers, no telling which
        await _say(hass, "StaticTune", "Jazz"),
        await _say(hass, "StaticPrevious"),
    ]
    for reply in replies:
        assert reply.endswith(".")
        assert "?" not in reply
        assert reply.count(". ") == 0
    assert replies[0] == CANNOT_TELL


async def test_voice_with_no_speaker_set_up_says_so(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, schedule_text_with_links: str
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [])
    assert await _say(hass, "StaticPlay") == NO_SPEAKER


async def test_a_speaker_that_fails_is_said_plainly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, schedule_text_with_links: str
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    async_mock_service(
        hass, "media_player", "play_media", raise_exception=HomeAssistantError("unavailable")
    )
    assert await _say(hass, "StaticPlay") == "Static could not be started on that speaker."


async def test_a_speaker_out_of_reach_is_not_asked_and_is_not_called_playing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    # Home Assistant drops an unavailable speaker from a call without an error,
    # so without the check "Playing Static News." would be said to a speaker
    # that has been unplugged.
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    hass.states.async_set(KITCHEN, "unavailable")
    assert await _say(hass, "StaticPlay") == "Static could not be started on that speaker."
    with pytest.raises(HomeAssistantError, match="not available to play Static"):
        await _tune(hass, station="News")
    assert played == []
    selector = hass.states.get(_selector(hass, entry, KITCHEN))
    assert selector is not None
    assert selector.state == "unknown"


async def test_a_speaker_that_is_gone_points_at_the_configure_screen(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    # A speaker renamed after it was chosen: its old id names nothing.
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    hass.states.async_remove(KITCHEN)
    with pytest.raises(HomeAssistantError, match="Configure screen"):
        await _tune(hass, station="News")
    assert played == []


async def test_whats_on_with_no_station_named_is_about_the_one_tuned(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    assert await _say(hass, "StaticWhatsOn") == "Say which Static station, for example Static News."
    await _say(hass, "StaticTune", "Nature")
    assert (await _say(hass, "StaticWhatsOn")).startswith("Static Nature is playing ")


# -- which speaker was meant -------------------------------------------------------


async def test_the_speaker_spoken_to_is_found_by_device_then_by_room(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    owner = MockConfigEntry(domain="test")
    owner.add_to_hass(hass)
    devices, entities, areas = dr.async_get(hass), er.async_get(hass), ar.async_get(hass)
    office = areas.async_create("Office")
    # The kitchen's voice device is its own speaker, and in no room, so only
    # the device itself can find it. The office's is a separate device from
    # the player that makes sound there, in the same room.
    puck = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={("t", "k")})
    entities.async_get_or_create(
        "media_player", "esphome", "k", suggested_object_id="kitchen_speaker", device_id=puck.id
    )
    mic = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={("t", "m")})
    devices.async_update_device(mic.id, area_id=office.id)
    player = entities.async_get_or_create(
        "media_player", "music_assistant", "o", suggested_object_id="office_speaker"
    )
    entities.async_update_entity(player.entity_id, area_id=office.id)
    elsewhere = devices.async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={("t", "x")}
    )
    await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN, OFFICE])

    assert speaker_for(hass, puck.id) == KITCHEN
    assert speaker_for(hass, mic.id) == OFFICE
    with pytest.raises(TuneError, match=WHICH_SPEAKER):
        speaker_for(hass, elsewhere.id)
    with pytest.raises(TuneError, match=WHICH_SPEAKER):
        speaker_for(hass, None)

    async_mock_service(hass, "music_assistant", "play_media")
    assert await _say(hass, "StaticTune", "News", device_id=mic.id) == "Playing Static News."
    office_station = tuned_station(hass, OFFICE)
    assert office_station is not None
    assert office_station.display_name == "News"
    assert tuned_station(hass, KITCHEN) is None


async def _two_rooms(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, text: str
) -> tuple[str, str]:
    """Two speakers, each its own device, and a voice device apart from both.

    The kitchen's speaker and the voice device are in the kitchen: the voice
    device by an area set on its entity, not on the device. Gives the
    kitchen's area id and the voice device.
    """
    owner = MockConfigEntry(domain="test")
    owner.add_to_hass(hass)
    devices, entities, areas = dr.async_get(hass), er.async_get(hass), ar.async_get(hass)
    kitchen = areas.async_create("Kitchen")
    voice = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={("t", "v")})
    satellite = entities.async_get_or_create("assist_satellite", "esphome", "v", device_id=voice.id)
    # Home Assistant 2026.12 gives an entity an area of its own only if it has a
    # name of its own; until then the voice entity had neither.
    entities.async_update_entity(satellite.entity_id, name="Kitchen voice", area_id=kitchen.id)
    for unique_id, name in (("k", "kitchen_speaker"), ("o", "office_speaker")):
        player = devices.async_get_or_create(
            config_entry_id=owner.entry_id, identifiers={("p", unique_id)}
        )
        entities.async_get_or_create(
            "media_player", "test", unique_id, suggested_object_id=name, device_id=player.id
        )
        if unique_id == "k":
            devices.async_update_device(player.id, area_id=kitchen.id)
    await _set_up(hass, aioclient_mock, text, [KITCHEN, OFFICE])
    return kitchen.id, voice.id


async def test_the_room_home_assistant_gives_a_voice_request_picks_the_speaker(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    # Home Assistant takes the room from the voice device's entity, then from
    # its device, and passes it to the intent as preferred_area_id.
    kitchen, voice = await _two_rooms(hass, aioclient_mock, schedule_text_with_links)
    response = await intent.async_handle(
        hass, "test", "StaticPlay", {"preferred_area_id": {"value": kitchen}}, device_id=voice
    )
    assert response.speech["plain"]["speech"] == "Playing Static News."
    assert [call.data["entity_id"] for call in played] == [KITCHEN]


async def test_a_request_about_what_plays_takes_the_one_speaker_on_static(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    await _two_rooms(hass, aioclient_mock, schedule_text_with_links)
    await _tune(hass, entity_id=KITCHEN, station="News")  # only the kitchen is on

    # From a phone: no device and no room.
    assert await _say(hass, "StaticNext") == "Playing Static Work."
    assert (await _say(hass, "StaticWhatsOn")).startswith("Static Work is playing ")
    assert [call.data["entity_id"] for call in played] == [KITCHEN, KITCHEN]
    # Play and tune start sound, so they take no guess.
    assert await _say(hass, "StaticPlay") == CANNOT_TELL
    assert await _say(hass, "StaticTune", "Sleep") == CANNOT_TELL
    # The action can name its speaker, and is told to.
    with pytest.raises(ServiceValidationError, match=WHICH_SPEAKER):
        await _tune(hass, step=1)

    await _tune(hass, entity_id=OFFICE, station="Sleep")  # now both are on
    assert await _say(hass, "StaticNext") == CANNOT_TELL
    assert len(played) == 3


# -- a speaker that drops off the network -------------------------------------------


async def _later(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _speaker(hass: HomeAssistant, state: str, title: str | None = "Static News") -> None:
    hass.states.async_set(KITCHEN, state, {"media_title": title} if title else {})
    await hass.async_block_till_done()


def _playing_static(hass: HomeAssistant, entry: MockConfigEntry) -> bool:
    state = hass.states.get(_selector(hass, entry, KITCHEN))
    assert state is not None
    return bool(state.attributes["playing_static"])


async def _on_the_news(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    text: str,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """A speaker that has been playing Static News for a minute."""
    await _speaker(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, text, [KITCHEN])
    await _tune(hass, station="News")
    await _speaker(hass, "playing")
    await _later(hass, freezer, 60)
    assert _playing_static(hass, entry)
    return entry


async def test_a_speaker_that_drops_off_and_returns_is_tuned_again_quietly(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)

    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 240)
    await _speaker(hass, "idle", None)
    assert len(played) == 1  # not at once: it has only just come back
    await _later(hass, freezer, 6)

    assert len(played) == 2
    assert played[1].data["media_content_id"].endswith("/news_01.flac?quiet=1")


async def test_a_speaker_gone_too_long_is_left_alone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 11 * 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 30)
    assert len(played) == 1
    assert not _playing_static(hass, entry)


@pytest.mark.parametrize(
    ("state", "title"),
    [
        ("idle", None),
        ("paused", "Static News"),
        ("off", None),
        ("playing", "Jazz FM"),
        ("playing", "Static Age"),  # a song, not a station
    ],
)
async def test_a_speaker_that_was_stopped_or_put_on_something_else_is_not_tuned_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    state: str,
    title: str | None,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, state, title)
    assert not _playing_static(hass, entry)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 30)
    assert len(played) == 1


async def test_other_media_that_says_static_does_not_bring_static_back(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    # Taken for a station, the song would have Static start by itself when
    # the speaker next dropped off and came back.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "idle", None)  # the listener stops Static
    await _later(hass, freezer, 3600)

    await _speaker(hass, "playing", "Static Age")
    assert not _playing_static(hass, entry)
    await _later(hass, freezer, 60)
    await _drop_and_return(hass, freezer)

    assert len(played) == 1


async def test_a_station_started_some_other_way_is_seen_playing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Played again from the speaker's own media card: the stream names its station."""
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "idle", None)
    assert not _playing_static(hass, entry)
    await _later(hass, freezer, 3600)
    await _speaker(hass, "playing", "Static SHEILA B")
    assert _playing_static(hass, entry)


async def test_an_open_stream_is_known_by_the_name_it_was_opened_with(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Static renames the station under a stream that plays on, still called Static News."""
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    raw = json.loads(schedule_text_with_links)
    raw["categories"]["news_01"]["display_name"] = "Newsroom"
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(raw))
    freezer.move_to(START + REFRESH_INTERVAL + timedelta(seconds=90))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    sensor = hass.states.get("sensor.static_radio_unofficial_news")
    assert sensor is not None
    assert sensor.name.endswith("Newsroom")

    await _speaker(hass, "buffering")  # the speaker reports again, same title
    assert _playing_static(hass, entry)


async def test_a_tune_while_a_returned_speaker_settles_is_the_only_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    # The resume was still waiting for the speaker to settle. Left armed, it
    # handed the speaker the station a second time and cut off its name.
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 1)

    await _tune(hass, station="Work")
    await _later(hass, freezer, 30)

    assert _stations_played(played) == ["news_01.flac", "work_01.flac"]


def _stations_played(played: list[ServiceCall]) -> list[str]:
    return [call.data["media_content_id"].rsplit("/", 1)[1] for call in played]


async def test_a_speaker_that_reports_while_it_is_handed_a_station_is_handed_it_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # A real speaker reports as it takes a stream. That report came while the
    # speaker still counted as just back, and set the resume going again.
    await _speaker(hass, "idle", None)
    played: list[ServiceCall] = []

    async def take(call: ServiceCall) -> None:
        played.append(call)
        hass.states.async_set(KITCHEN, "idle", {"volume_level": len(played) / 100})

    hass.services.async_register("media_player", "play_media", take)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    await _speaker(hass, "playing")
    await _later(hass, freezer, 60)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 1)

    await _tune(hass, station="Work")
    await _later(hass, freezer, 10)  # slow to start: not playing yet when the resume was due
    assert _stations_played(played) == ["news_01.flac", "work_01.flac"]
    await _speaker(hass, "playing", "Static Work")
    await _later(hass, freezer, 30)

    assert _stations_played(played) == ["news_01.flac", "work_01.flac"]
    assert _playing_static(hass, entry)


async def test_a_station_from_the_media_browser_calls_a_waiting_resume_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    # Home Assistant hands the speaker the stream itself here, so the only
    # word this integration gets is that the station was asked for.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 1)

    await media_source.async_resolve_media(hass, "media-source://static_radio/weird_01", KITCHEN)
    await _later(hass, freezer, 10)

    assert _stations_played(played) == ["news_01.flac"]  # no second stream from the resume
    assert _station(hass, entry, KITCHEN) == "Weird"


async def test_a_tune_that_fails_while_a_returned_speaker_settles_leaves_the_resume_to_come(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Asked too soon after it came back, the speaker refuses. Nothing was
    # handed over, so the station it was on is still owed to it.
    await _speaker(hass, "idle", None)
    played: list[ServiceCall] = []
    refuse = [False]

    async def take(call: ServiceCall) -> None:
        if refuse[0]:
            raise HomeAssistantError("the speaker is not ready")
        played.append(call)

    hass.services.async_register("media_player", "play_media", take)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    await _speaker(hass, "playing")
    await _later(hass, freezer, 60)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 1)

    refuse[0] = True
    with pytest.raises(HomeAssistantError):
        await _tune(hass, station="Work")
    refuse[0] = False
    await _later(hass, freezer, 6)

    # The resume, which opens without the spoken name.
    assert _stations_played(played) == ["news_01.flac", "news_01.flac?quiet=1"]
    assert _station(hass, entry, KITCHEN) == "News"
    await _speaker(hass, "playing")
    assert _playing_static(hass, entry)


async def test_a_tune_that_fails_on_a_speaker_that_never_went_is_seen_as_stopped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    await _speaker(hass, "idle", None)
    played: list[ServiceCall] = []
    refuse = [False]

    async def take(call: ServiceCall) -> None:
        if refuse[0]:
            raise HomeAssistantError("the speaker is not ready")
        played.append(call)

    hass.services.async_register("media_player", "play_media", take)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    await _speaker(hass, "playing")
    await _later(hass, freezer, 60)
    await _speaker(hass, "idle", None)  # the listener stops it
    await _later(hass, freezer, 60)
    assert not _playing_static(hass, entry)

    refuse[0] = True
    with pytest.raises(HomeAssistantError):
        await _tune(hass, station="Work")
    await _later(hass, freezer, 30)

    assert not _playing_static(hass, entry)
    assert _stations_played(played) == ["news_01.flac"]


async def test_not_playing_yet_just_after_a_tune_is_not_taken_for_stopped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _speaker(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    await _speaker(hass, "idle", "click")  # the player has not caught up yet
    await _later(hass, freezer, 3)
    await _speaker(hass, "playing")
    assert _playing_static(hass, entry)


async def test_a_speaker_that_flickers_is_asked_once_when_it_stays(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 30)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 2)
    await _speaker(hass, "unavailable", None)  # gone again before it settled
    await _later(hass, freezer, 20)
    assert len(played) == 1
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 6)
    assert len(played) == 2


async def test_a_station_played_from_the_media_browser_shows_on_the_speakers_selector(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
) -> None:
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await media_source.async_resolve_media(hass, "media-source://static_radio/weird_01", KITCHEN)
    await hass.async_block_till_done()
    state = hass.states.get(_selector(hass, entry, KITCHEN))
    assert state is not None
    assert state.state == "Weird"


async def _drop_and_return(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """The speaker leaves the network for four minutes, comes back and settles."""
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 240)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 6)


async def test_a_reload_keeps_that_a_speaker_is_on_static(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    # Saving the Configure screen reloads the integration under a stream that plays on.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _playing_static(hass, entry)

    await _drop_and_return(hass, freezer)
    assert len(played) == 2


async def test_a_removed_integration_stops_watching_its_speakers(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    await _later(hass, freezer, 31)
    assert hass.data[ON_AIR_KEY] == {}
    await _drop_and_return(hass, freezer)
    assert len(played) == 1


async def test_a_speaker_stopped_just_after_its_tune_is_seen_stopped_when_the_grace_ends(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _speaker(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    await _later(hass, freezer, 3)
    await _speaker(hass, "playing")
    await _later(hass, freezer, 7)
    await _speaker(hass, "idle", None)  # "stop", ten seconds in, and then nothing changes
    await _later(hass, freezer, 15)
    assert not _playing_static(hass, entry)

    await _drop_and_return(hass, freezer)
    assert len(played) == 1


async def test_a_tune_the_speaker_never_started_is_not_called_playing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _speaker(hass, "idle", None)
    entry = await _set_up(hass, aioclient_mock, schedule_text_with_links, [KITCHEN])
    await _tune(hass, station="News")
    assert _playing_static(hass, entry)
    await _later(hass, freezer, 21)
    assert not _playing_static(hass, entry)


async def test_a_speaker_stopped_after_a_tune_that_failed_is_seen_stopped(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    with (
        patch("custom_components.static_radio.select.async_play", side_effect=HomeAssistantError),
        pytest.raises(HomeAssistantError),
    ):
        await _tune(hass, station="Nature")
    await _later(hass, freezer, 5)
    await _speaker(hass, "idle", None)  # "stop", inside the grace the failed tune began
    await _later(hass, freezer, 20)
    assert not _playing_static(hass, entry)

    await _drop_and_return(hass, freezer)
    assert len(played) == 1


async def test_a_speaker_played_again_from_its_media_card_is_on_static_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "paused")
    assert not _playing_static(hass, entry)
    await _later(hass, freezer, 30)
    await _speaker(hass, "playing")  # the same address again, which lands on live
    assert _playing_static(hass, entry)

    await _drop_and_return(hass, freezer)
    assert len(played) == 2


# -- a speaker that pauses ------------------------------------------------------------


@pytest.fixture
def listening() -> Iterator[list[object]]:
    """The connection the stand-in speaker reads, as resume.py sees it: empty for none."""
    reading: list[object] = []
    with patch(
        "custom_components.static_radio.resume.open_listen",
        lambda _hass, _speaker: reading[-1] if reading else None,
    ):
        yield reading


# An ESPHome speaker played directly shows no title: seen on the reference
# speaker, 2026-12-27, where the first version of this look let it play on behind.
@pytest.mark.parametrize("title", ["Static News", None])
async def test_a_speaker_that_plays_on_from_a_pause_is_tuned_back_to_live(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
    title: str | None,
) -> None:
    # It held its connection through the pause, so it plays on from what it
    # had, behind live by the length of the pause. Static's own players drop
    # what is late; a stream from here cannot see what was played, so it tunes.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "playing", title)
    listening.append(object())
    await _speaker(hass, "paused", title)
    await _later(hass, freezer, 10)
    await _speaker(hass, "playing", title)
    assert len(played) == 1  # not at once: a player that connects again needs a moment
    await _later(hass, freezer, 3)

    assert len(played) == 2
    assert played[1].data["media_content_id"].endswith("/news_01.flac?quiet=1")
    assert _playing_static(hass, entry)
    await _later(hass, freezer, 60)
    assert len(played) == 2  # once


@pytest.mark.parametrize("then", ["gone", "connected again"])
async def test_a_speaker_whose_pause_ended_its_connection_is_live_by_itself(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
    then: str,
) -> None:
    # Music Assistant's pause is a stop and its play opens the address again,
    # and a reader that takes nothing for 20 s is dropped. A new connection
    # starts at the live moment.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    listening.append(object())
    await _speaker(hass, "paused")
    listening.clear()
    await _later(hass, freezer, 30)
    if then == "connected again":
        listening.append(object())
    await _speaker(hass, "playing")
    await _later(hass, freezer, 3)

    assert len(played) == 1
    assert _playing_static(hass, entry)


@pytest.mark.parametrize(
    ("state", "title"),
    [("idle", None), ("off", None), ("playing", "Jazz FM"), ("unavailable", None)],
)
async def test_a_paused_speaker_stopped_or_given_something_else_is_left_alone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
    state: str,
    title: str | None,
) -> None:
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    listening.append(object())
    await _speaker(hass, "paused")
    await _later(hass, freezer, 10)
    await _speaker(hass, state, title)
    await _later(hass, freezer, 3)
    await _speaker(hass, "playing")  # started again by hand: a new start, live by itself
    await _later(hass, freezer, 3)

    assert len(played) == 1


async def test_a_speaker_with_no_title_that_connected_again_is_looked_at_next_pause(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
) -> None:
    # A long pause ends the connection and the speaker connects again by
    # itself: live, so no tune. Showing no title, it must still count as on
    # Static, or its next short pause would leave it behind live.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "playing", None)
    listening.append(object())
    await _speaker(hass, "paused", None)
    listening.clear()
    await _later(hass, freezer, 40)
    listening.append(object())
    await _speaker(hass, "playing", None)
    await _later(hass, freezer, 3)
    assert len(played) == 1
    assert _playing_static(hass, entry)

    await _later(hass, freezer, 60)
    await _speaker(hass, "paused", None)
    await _later(hass, freezer, 10)
    await _speaker(hass, "playing", None)
    await _later(hass, freezer, 3)

    assert len(played) == 2
    assert played[1].data["media_content_id"].endswith("/news_01.flac?quiet=1")


async def test_a_speaker_paused_again_before_the_look_is_looked_at_when_it_plays(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
) -> None:
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    listening.append(object())
    await _speaker(hass, "paused")
    await _later(hass, freezer, 5)
    await _speaker(hass, "playing")
    await _later(hass, freezer, 1)
    await _speaker(hass, "paused")
    await _later(hass, freezer, 5)
    assert len(played) == 1
    await _speaker(hass, "playing")
    await _later(hass, freezer, 3)

    assert len(played) == 2


async def test_a_speaker_with_no_title_paused_on_something_else_is_not_tuned_to_static(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
) -> None:
    # Stopped, then given something else that shows no title: it was not on
    # Static when it paused, whatever connection is still about.
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "idle", None)
    await _speaker(hass, "playing", None)
    listening.append(object())
    await _speaker(hass, "paused", None)
    await _later(hass, freezer, 10)
    await _speaker(hass, "playing", None)
    await _later(hass, freezer, 3)

    assert len(played) == 1


async def test_a_speaker_paused_on_something_else_is_not_tuned_to_static(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    listening: list[object],
) -> None:
    await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "playing", "Jazz FM")
    listening.append(object())  # a stream it never let go of
    await _speaker(hass, "paused", "Jazz FM")
    await _later(hass, freezer, 10)
    await _speaker(hass, "playing", "Jazz FM")
    await _later(hass, freezer, 3)

    assert len(played) == 1


async def test_a_speaker_that_keeps_dropping_off_after_a_resume_is_left_off(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    for _ in range(10):  # it restarts about 20 s into every listen
        await _speaker(hass, "unavailable", None)
        await _later(hass, freezer, 15)
        await _speaker(hass, "idle", None)
        asked = len(played)
        await _later(hass, freezer, 6)
        if len(played) > asked:
            await _speaker(hass, "playing")  # it plays only when it is asked to
        await _later(hass, freezer, 19)
    assert len(played) == 4  # the tune, then three resumes that each lasted under a minute
    assert not _playing_static(hass, entry)


async def test_the_ten_minutes_count_from_when_the_speaker_first_went(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    for _ in range(3):  # back for two seconds every four minutes, never long enough to settle
        await _later(hass, freezer, 4 * 60)
        await _speaker(hass, "idle", None)
        await _later(hass, freezer, 2)
        await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 4 * 60)
    await _speaker(hass, "idle", None)  # sixteen minutes after it first went, it stays
    await _later(hass, freezer, 6)
    assert len(played) == 1
    assert not _playing_static(hass, entry)


@pytest.mark.parametrize("gone", ["unavailable", "removed"])
async def test_a_speaker_that_comes_back_still_playing_static_is_not_restarted(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    gone: str,
) -> None:
    # Its integration reloaded, or its link blipped, while the device played on.
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    if gone == "removed":
        hass.states.async_remove(KITCHEN)
        await hass.async_block_till_done()
    else:
        await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 8)
    await _speaker(hass, "playing")
    await _later(hass, freezer, 6)
    assert len(played) == 1
    assert _playing_static(hass, entry)


async def test_something_else_put_on_as_the_speaker_comes_back_is_left_playing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    await _speaker(hass, "unavailable", None)
    await _later(hass, freezer, 40)
    await _speaker(hass, "idle", None)
    await _later(hass, freezer, 2)
    await _speaker(hass, "playing", "Morning briefing")  # an automation greets it
    await _later(hass, freezer, 4)
    assert len(played) == 1
    assert not _playing_static(hass, entry)


async def test_a_player_that_goes_idle_while_it_changes_station_stays_on_static(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    async def play(_call: ServiceCall) -> None:
        # What a player can do while it swaps streams: report idle, then return.
        hass.states.async_set(KITCHEN, "idle", {})
        await hass.async_block_till_done()

    hass.services.async_register("media_player", "play_media", play)
    entry = await _on_the_news(hass, aioclient_mock, schedule_text_with_links, freezer)
    selector = _selector(hass, entry, KITCHEN)
    seen: list[bool] = []

    @callback
    def watch(event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if event.data["entity_id"] == selector and new is not None:
            seen.append(bool(new.attributes["playing_static"]))

    hass.bus.async_listen(EVENT_STATE_CHANGED, watch)
    await _tune(hass, station="Nature")
    await _speaker(hass, "playing", "Static Nature")
    assert seen
    assert all(seen)
