"""The Configure screen, the station selector it creates, and sending a Support link.

Speakers are stand-ins that record what they were asked to play; no stream is opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, ServiceCall, State
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL, Response
from custom_components.static_radio.const import (
    CONF_ANNOUNCE,
    CONF_DIALS,
    CONF_LEADS_MS,
    CONF_NOTIFY_SERVICE,
    CONF_SPEAKERS,
    DOMAIN,
    LEAD_MAX_MS,
    TITLE,
)
from custom_components.static_radio.coordinator import REFRESH_INTERVAL
from custom_components.static_radio.intents import INTENT_SEND_SUPPORT_LINK, spoken_link
from custom_components.static_radio.schedule import Episode, live, parse_schedule
from custom_components.static_radio.stream import CONF_STREAM_KEYS
from custom_components.static_radio.tune import SELECTORS_KEY

START = datetime(2026, 11, 12, 18, 0, 0, tzinfo=UTC)  # inside the 2026-11-12 schedule's day
SPEAKER = "media_player.kitchen_speaker"
OTHER = "media_player.office_speaker"
THIRD = "media_player.porch_speaker"
TRANSLATIONS = (
    Path(__file__).resolve().parents[2] / "custom_components/static_radio/translations/en.json"
)
DIAL = ["News", "Work", "Learn", "Weird", "Nature", "SHEILA B", "Make", "Sleep", "Unite"]


@pytest.fixture(autouse=True)
def _no_feeds() -> Iterator[None]:
    async def fetch(_url: str, _headers: Mapping[str, str]) -> Response:
        return Response(404, {}, b"")

    with patch("custom_components.static_radio.feed.feed_fetch", lambda _hass, _session: fetch):
        yield


@pytest.fixture(autouse=True)
def _inside_the_day(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(START)


@pytest.fixture(autouse=True)
def played(hass: HomeAssistant) -> list[ServiceCall]:
    """Stands in for the speakers: choosing a station asks one to play."""
    calls: list[ServiceCall] = async_mock_service(hass, "media_player", "play_media")
    return calls


def _entry(hass: HomeAssistant, options: dict[str, object]) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=DOMAIN, title=TITLE, data={}, options=options)
    config_entry.add_to_hass(hass)
    return config_entry


async def _set_up(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker, text: str
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=text)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    # In Home Assistant and in reach: a speaker that is not is refused (play.py).
    for speaker in entry.options.get(CONF_SPEAKERS, []):
        if hass.states.get(speaker) is None:
            hass.states.async_set(speaker, "idle")


def _select_id(hass: HomeAssistant, entry: MockConfigEntry, speaker: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "select", DOMAIN, f"{entry.entry_id}_{speaker}_station"
    )
    assert entity_id is not None
    return entity_id


# -- the Configure screen ------------------------------------------------------


async def test_configure_takes_speakers_a_lead_for_each_and_a_phone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    async_mock_service(hass, "notify", "mobile_app_phone")
    entry = _entry(hass, {})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    first = await hass.config_entries.options.async_init(entry.entry_id)
    assert first["type"] is FlowResultType.FORM
    assert first["step_id"] == "init"

    second = await hass.config_entries.options.async_configure(
        first["flow_id"],
        {CONF_SPEAKERS: [SPEAKER, OTHER], CONF_NOTIFY_SERVICE: "mobile_app_phone"},
    )
    assert second["type"] is FlowResultType.FORM
    assert second["step_id"] == "leads"
    # Each speaker starts from the default lead.
    leads_form = second["data_schema"]
    assert leads_form is not None
    defaults = {str(key): key.default() for key in leads_form.schema}
    assert defaults == {SPEAKER: 1300, OTHER: 1300}

    third = await hass.config_entries.options.async_configure(
        second["flow_id"], {SPEAKER: 1200, OTHER: 850}
    )
    assert third["type"] is FlowResultType.FORM
    assert third["step_id"] == "dials"
    # A dial button is optional: one speaker is given its button, the other none.
    done = await hass.config_entries.options.async_configure(
        third["flow_id"], {SPEAKER: "event.kitchen_button_press"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_SPEAKERS: [SPEAKER, OTHER],
        CONF_NOTIFY_SERVICE: "mobile_app_phone",
        CONF_ANNOUNCE: True,
        CONF_LEADS_MS: {SPEAKER: 1200, OTHER: 850},
        CONF_DIALS: {SPEAKER: "event.kitchen_button_press"},
    }
    # Saving reloads the entry, and each speaker now has its selector.
    assert hass.states.get(_select_id(hass, entry, SPEAKER)) is not None
    assert hass.states.get(_select_id(hass, entry, OTHER)) is not None
    assert aioclient_mock.call_count == 1  # the reload did not ask Static again


async def test_only_phones_are_offered_and_a_removed_speaker_loses_its_selector(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    for action in ("mobile_app_phone", "send_message", "persistent_notification"):
        async_mock_service(hass, "notify", action)
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER, OTHER], CONF_LEADS_MS: {}})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    kept, removed = _select_id(hass, entry, SPEAKER), _select_id(hass, entry, OTHER)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": kept, "option": "News"}, blocking=True
    )

    await hass.services.async_call(
        "select", "select_option", {"entity_id": removed, "option": "Sleep"}, blocking=True
    )
    assert set(entry.data[CONF_STREAM_KEYS]) == {SPEAKER, OTHER}

    first = await hass.config_entries.options.async_init(entry.entry_id)
    form = first["data_schema"]
    assert form is not None
    offered = [option["value"] for option in form.schema[CONF_NOTIFY_SERVICE].config["options"]]
    assert offered == ["none", "mobile_app_phone"]

    second = await hass.config_entries.options.async_configure(
        first["flow_id"], {CONF_SPEAKERS: [SPEAKER], CONF_NOTIFY_SERVICE: "none"}
    )
    # The speaker's field is its name, here the one its id gives.
    third = await hass.config_entries.options.async_configure(
        second["flow_id"], {"kitchen speaker": 1000}
    )
    await hass.config_entries.options.async_configure(third["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)

    registry = er.async_get(hass)
    assert registry.async_get(removed) is None  # no orphan left on the device
    assert registry.async_get(kept) is not None
    still = hass.states.get(kept)
    assert still is not None
    assert still.state == "News"  # the speaker that stayed kept its station
    # The speaker taken off the list loses its stream key, so its address stops playing.
    assert set(entry.data[CONF_STREAM_KEYS]) == {SPEAKER}


async def test_each_speaker_and_phone_is_shown_by_its_name(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    async_mock_service(hass, "notify", "mobile_app_pixel_7")
    MockConfigEntry(
        domain="mobile_app", title="Pixel 7", data={"device_name": "Pixel 7"}
    ).add_to_hass(hass)
    hass.states.async_set(SPEAKER, "idle", {"friendly_name": "Kitchen speaker"})
    hass.states.async_set(OTHER, "idle", {"friendly_name": "Speaker"})
    hass.states.async_set(THIRD, "idle", {"friendly_name": "Speaker"})
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER], CONF_LEADS_MS: {SPEAKER: 900}})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    first = await hass.config_entries.options.async_init(entry.entry_id)
    form = first["data_schema"]
    assert form is not None
    assert form.schema[CONF_NOTIFY_SERVICE].config["options"] == [
        {"value": "none", "label": "none"},  # labeled "No phone" by its translation
        {"value": "mobile_app_pixel_7", "label": "Pixel 7"},
    ]

    second = await hass.config_entries.options.async_configure(
        first["flow_id"], {CONF_SPEAKERS: [SPEAKER, OTHER, THIRD], CONF_NOTIFY_SERVICE: "none"}
    )
    # A field with no translation is labeled by its key, so the key is the speaker's name.
    leads_form = second["data_schema"]
    assert leads_form is not None
    assert {str(key): key.default() for key in leads_form.schema} == {
        "Kitchen speaker": 900,
        f"Speaker ({OTHER})": 1300,
        f"Speaker ({THIRD})": 1300,
    }
    assert second["description_placeholders"] == {"default_ms": "1300"}
    third = await hass.config_entries.options.async_configure(
        second["flow_id"],
        {"Kitchen speaker": 1200, f"Speaker ({OTHER})": 850, f"Speaker ({THIRD})": 700},
    )
    dials_form = third["data_schema"]
    assert dials_form is not None
    assert [str(key) for key in dials_form.schema] == [
        "Kitchen speaker",
        f"Speaker ({OTHER})",
        f"Speaker ({THIRD})",
    ]
    await hass.config_entries.options.async_configure(
        third["flow_id"], {f"Speaker ({OTHER})": "event.office_button_press"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options[CONF_LEADS_MS] == {SPEAKER: 1200, OTHER: 850, THIRD: 700}
    assert entry.options[CONF_DIALS] == {OTHER: "event.office_button_press"}


def test_the_lead_form_names_the_default_it_starts_from() -> None:
    strings = json.loads(TRANSLATIONS.read_text(encoding="utf-8"))
    leads = strings["options"]["step"]["leads"]["description"]
    assert "{default_ms} is a good start" in leads
    assert not any(str(n) in leads for n in range(100, LEAD_MAX_MS + 1, 50))


async def test_configure_with_no_speakers_and_no_phone_saves_nothing_to_tune(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER], CONF_LEADS_MS: {SPEAKER: 900}})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    first = await hass.config_entries.options.async_init(entry.entry_id)
    done = await hass.config_entries.options.async_configure(
        first["flow_id"], {CONF_SPEAKERS: [], CONF_NOTIFY_SERVICE: "none"}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        CONF_SPEAKERS: [],
        CONF_ANNOUNCE: True,
        CONF_LEADS_MS: {},
        CONF_DIALS: {},
    }


async def test_a_lead_outside_the_range_is_refused(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    entry = _entry(hass, {})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    first = await hass.config_entries.options.async_init(entry.entry_id)
    second = await hass.config_entries.options.async_configure(
        first["flow_id"], {CONF_SPEAKERS: [SPEAKER], CONF_NOTIFY_SERVICE: "none"}
    )
    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(second["flow_id"], {SPEAKER: 60_000})


# -- the station selector ------------------------------------------------------


async def test_the_selector_lists_statics_stations_and_keeps_the_choice(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    hass.states.async_set(SPEAKER, "idle", {"friendly_name": "Kitchen speaker"})
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    entity_id = _select_id(hass, entry, SPEAKER)

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["options"] == DIAL  # Static's names, in dial order
    assert state.attributes["speaker"] == SPEAKER
    assert state.name == f"{TITLE} Kitchen speaker station"
    assert state.state == "unknown"  # nothing chosen yet

    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "SHEILA B"}, blocking=True
    )
    chosen = hass.states.get(entity_id)
    assert chosen is not None
    assert chosen.state == "SHEILA B"

    # Choosing a station asks Static for nothing and touches no audio address.
    assert aioclient_mock.call_count == 1
    audio = {
        e["audioUrl"]
        for c in json.loads(schedule_text_with_links)["categories"].values()
        for e in c["episodes"]
    }
    assert not any(str(url) in audio for _m, url, _d, _h in aioclient_mock.mock_calls)


@pytest.mark.parametrize("second_fails", [False, True])
async def test_of_two_tunes_at_once_the_last_asked_for_that_happens_is_kept(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    second_fails: bool,
) -> None:
    """The dial loading one station while a voice asks for another, say.

    The speaker is handed the second last, so the second is kept, even when its
    hand-over finishes first. If the second is refused, the first is kept.
    """
    gates: list[asyncio.Event] = []

    async def play_media(call: ServiceCall) -> None:
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()
        if second_fails and call.data["media_content_id"].split("?")[0].endswith("sleep_01.flac"):
            raise HomeAssistantError("the speaker refused it")

    hass.services.async_register("media_player", "play_media", play_media)
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    entity_id = _select_id(hass, entry, SPEAKER)

    async def choose(option: str) -> None:
        with contextlib.suppress(HomeAssistantError):
            await hass.services.async_call(
                "select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True
            )

    first = hass.async_create_task(choose("Weird"))
    while len(gates) < 1:
        await asyncio.sleep(0)
    second = hass.async_create_task(choose("Sleep"))
    while len(gates) < 2:
        await asyncio.sleep(0)

    gates[1].set()  # the second hand-over ends first
    await second
    gates[0].set()
    await first

    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == ("Weird" if second_fails else "Sleep")


async def test_a_name_that_is_not_statics_is_refused(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    entity_id = _select_id(hass, entry, SPEAKER)

    # Home Assistant itself refuses an option the selector does not list.
    with pytest.raises(ServiceValidationError, match="Jazz"):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": entity_id, "option": "Jazz"}, blocking=True
        )
    # The selector refuses one too, for a station that leaves the dial between
    # the listing and the choice.
    with pytest.raises(ValueError, match="Jazz is not a Static station"):
        await hass.data[SELECTORS_KEY][SPEAKER].async_select_option("Jazz")
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.state == "unknown"


async def test_a_selector_is_named_for_its_speaker_before_the_speaker_has_loaded(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    # At startup a speaker's own integration can load after this one: it is
    # in the entity registry, and has no state yet.
    er.async_get(hass).async_get_or_create(
        "media_player",
        "music_assistant",
        "ma-1",
        suggested_object_id="kitchen_speaker",
        original_name="Kitchen speaker",
    )
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text_with_links)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get(_select_id(hass, entry, SPEAKER))
    assert state is not None
    assert state.name == f"{TITLE} Kitchen speaker station"


async def test_the_last_station_is_remembered_across_a_restart(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER, OTHER]})
    # What Home Assistant saved before the restart. The entity ids are the ones
    # the registry will hand out again.
    registry = er.async_get(hass)
    kept = registry.async_get_or_create(
        "select", DOMAIN, f"{entry.entry_id}_{SPEAKER}_station", config_entry=entry
    )
    gone = registry.async_get_or_create(
        "select", DOMAIN, f"{entry.entry_id}_{OTHER}_station", config_entry=entry
    )
    mock_restore_cache(hass, [State(kept.entity_id, "Weird"), State(gone.entity_id, "Jazz")])

    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    remembered = hass.states.get(kept.entity_id)
    assert remembered is not None
    assert remembered.state == "Weird"
    # A station that has left the dial is not come back to.
    dropped = hass.states.get(gone.entity_id)
    assert dropped is not None
    assert dropped.state == "unknown"


async def _renamed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    text: str,
    station_id: str,
    name: str | None,
) -> None:
    """Static's next schedule gives a station another name under the same id, or drops it."""
    raw = json.loads(text)
    if name is None:
        del raw["categories"][station_id]
    else:
        raw["categories"][station_id]["display_name"] = name
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(raw))
    freezer.move_to(START + REFRESH_INTERVAL + timedelta(seconds=90))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_station_static_renames_is_still_the_speakers_choice(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    # A station is its id; the name is Static's to change. Kept by name, the
    # choice was dropped, and "play Static" went to the first station instead.
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    select_id = _select_id(hass, entry, SPEAKER)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select_id, "option": "Weird"}, blocking=True
    )

    await _renamed(hass, aioclient_mock, freezer, schedule_text_with_links, "weird_01", "Strange")

    state = hass.states.get(select_id)
    assert state is not None
    assert state.state == "Strange"
    # Kept for the next restart by its id, and not as an attribute: the
    # example card takes anything with a station_id for a now-playing sensor.
    assert "station_id" not in state.attributes
    kept = hass.data[SELECTORS_KEY][SPEAKER].extra_restore_state_data
    assert kept.as_dict() == {"station_id": "weird_01"}
    await hass.services.async_call(DOMAIN, "tune", {"entity_id": SPEAKER}, blocking=True)
    assert "/weird_01.flac" in played[-1].data["media_content_id"]


async def test_a_speaker_whose_station_has_left_the_dial_is_not_taken_for_playing_it(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    played: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    """It drops off the network and comes back silent, with no station left to put it on."""

    async def later(seconds: float) -> None:
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    hass.states.async_set(SPEAKER, "idle")
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    select_id = _select_id(hass, entry, SPEAKER)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select_id, "option": "Weird"}, blocking=True
    )
    hass.states.async_set(SPEAKER, "playing", {"media_title": "Static Weird"})
    await later(60)
    await _renamed(hass, aioclient_mock, freezer, schedule_text_with_links, "weird_01", None)

    hass.states.async_set(SPEAKER, "unavailable")
    await later(60)
    hass.states.async_set(SPEAKER, "idle")
    await later(6)

    state = hass.states.get(select_id)
    assert state is not None
    assert state.state == "unknown"
    assert state.attributes["playing_static"] is False
    assert len(played) == 1


async def test_a_station_renamed_while_home_assistant_was_down_is_remembered_by_its_id(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
) -> None:
    entry = _entry(hass, {CONF_SPEAKERS: [SPEAKER]})
    kept = er.async_get(hass).async_get_or_create(
        "select", DOMAIN, f"{entry.entry_id}_{SPEAKER}_station", config_entry=entry
    )
    mock_restore_cache_with_extra_data(
        hass, [(State(kept.entity_id, "Strange"), {"station_id": "weird_01"})]
    )

    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    remembered = hass.states.get(kept.entity_id)
    assert remembered is not None
    assert remembered.state == "Weird"


# -- sending the Support link --------------------------------------------------


def _find(text: str, kind: str) -> tuple[datetime, str, Episode]:
    schedule = parse_schedule(json.loads(text))
    for minute in range(0, 20 * 60, 3):
        when = START + timedelta(minutes=minute)
        for station in schedule.stations:
            found = live(schedule, station, int(when.timestamp() * 1000))
            assert found is not None
            episode = found.episode
            is_kind = {
                "link": bool(episode.support_url) and not episode.is_bulletin,
                "no link": not episode.support_url and not episode.is_bulletin,
                "bulletin": episode.is_bulletin,
            }[kind]
            if is_kind:
                return when, station.display_name, episode
    raise AssertionError(f"the saved schedule never has: {kind}")


async def _send(hass: HomeAssistant, station: str) -> str:
    response = await intent.async_handle(
        hass, "test", INTENT_SEND_SUPPORT_LINK, {"station": {"value": station}}
    )
    said: str = response.speech["plain"]["speech"]
    assert said.endswith(".")
    assert "?" not in said
    return said


async def test_the_link_is_sent_to_the_chosen_phone_and_opens_the_support_page(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, station, episode = _find(schedule_text_with_links, "link")
    freezer.move_to(when)
    sent: list[ServiceCall] = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = _entry(hass, {CONF_NOTIFY_SERVICE: "mobile_app_phone"})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = await _send(hass, station)

    assert said.startswith("I sent the Support link for ")
    assert said.endswith(" to your phone.")
    assert len(sent) == 1
    assert sent[0].data["message"] == f"Support: {episode.support_url}"  # labeled Support
    assert sent[0].data["title"].startswith("Support ")
    assert sent[0].data["data"] == {
        "clickAction": episode.support_url,
        "url": episode.support_url,
    }


async def test_with_no_phone_chosen_the_link_is_read_out(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, station, episode = _find(schedule_text_with_links, "link")
    assert episode.support_url is not None
    freezer.move_to(when)
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = _entry(hass, {})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = await _send(hass, station)

    assert said.startswith("No phone is set up for Static links, but you can support ")
    assert spoken_link(episode.support_url) in said
    assert sent == []


async def test_a_phone_that_cannot_be_reached_still_gets_the_listener_the_link(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, station, episode = _find(schedule_text_with_links, "link")
    assert episode.support_url is not None
    freezer.move_to(when)

    async def unreachable(_call: ServiceCall) -> None:
        raise HomeAssistantError("device not reachable")

    hass.services.async_register("notify", "mobile_app_phone", unreachable)
    entry = _entry(hass, {CONF_NOTIFY_SERVICE: "mobile_app_phone"})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = await _send(hass, station)

    assert said.startswith("I could not send it to your phone, but you can support ")
    assert spoken_link(episode.support_url) in said


@pytest.mark.parametrize("kind", ["no link", "bulletin"])
async def test_nothing_is_sent_for_a_bulletin_or_a_show_without_a_link(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
    kind: str,
) -> None:
    when, station, _episode = _find(schedule_text_with_links, kind)
    freezer.move_to(when)
    sent = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = _entry(hass, {CONF_NOTIFY_SERVICE: "mobile_app_phone"})
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = await _send(hass, station)

    assert "no Support link." in said
    assert sent == []
