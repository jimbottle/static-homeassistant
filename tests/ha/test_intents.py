"""The voice intents that answer questions: the stations, what is on, and the Support link.

Run against the first saved schedule that carries Support links itself, so
the links are real ones and no show's feed is asked. Every reply is checked
to be one sentence, including over titles written to break one.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent, llm
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL, Response
from custom_components.static_radio.intents import (
    INTENT_SEND_SUPPORT_LINK,
    INTENT_STATIONS,
    INTENT_SUPPORT_LINK,
    INTENT_WHATS_ON,
    TITLE_MAX_CHARS,
    _plain,
    spoken_link,
)
from custom_components.static_radio.schedule import Episode, live, parse_schedule

# An instant inside the broadcast day of the 2026-11-12 schedule.
START = datetime(2026, 11, 12, 18, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def feeds_asked() -> Iterator[list[str]]:
    asked: list[str] = []

    async def fetch(url: str, _headers: Mapping[str, str]) -> Response:
        asked.append(url)
        return Response(404, {}, b"")

    with patch("custom_components.static_radio.feed.feed_fetch", lambda _hass, _session: fetch):
        yield asked


def _on_air(schedule_text: str, when: datetime) -> dict[str, Episode]:
    schedule = parse_schedule(json.loads(schedule_text))
    at_ms = int(when.timestamp() * 1000)
    on_air: dict[str, Episode] = {}
    for station in schedule.stations:
        found = live(schedule, station, at_ms)
        assert found is not None
        on_air[station.display_name] = found.episode
    return on_air


def _find(schedule_text: str, kind: str) -> tuple[datetime, str, Episode]:
    """An instant, and a station that is then on a show with a link, without one, or a bulletin."""
    for minute in range(0, 20 * 60, 3):
        when = START + timedelta(minutes=minute)
        for name, episode in _on_air(schedule_text, when).items():
            is_kind = {
                "link": bool(episode.support_url) and not episode.is_bulletin,
                "no link": not episode.support_url and not episode.is_bulletin,
                "bulletin": episode.is_bulletin,
            }[kind]
            if is_kind:
                return when, name, episode
    raise AssertionError(f"the saved schedule never has: {kind}")


async def _set_up(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def _ask(hass: HomeAssistant, intent_type: str, station: str | None) -> intent.IntentResponse:
    slots = {"station": {"value": station}} if station is not None else {}
    return await intent.async_handle(hass, "test", intent_type, slots)


def _said(response: intent.IntentResponse) -> str:
    said: str = response.speech["plain"]["speech"]
    # The rule for every reply: one sentence, a period, never a question.
    assert said.endswith("."), said
    assert not set("?!|\n") & set(said), said
    # A period after a word or a number ends a sentence; "D. Wolff" and "St. Louis" do not.
    assert not re.search(r"(?:[a-zß-öø-ÿ]{2}|[A-Z]{3}|[\d*)\]\"'\u2019\u201d])\.\s", said), said
    return said


async def test_whats_on_names_the_show_and_mentions_its_support_link(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, name, episode = _find(schedule_text_with_links, "link")
    freezer.move_to(when)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = _said(await _ask(hass, INTENT_WHATS_ON, name))

    assert said.startswith(f"Static {name} is playing ")
    assert episode.feed_title.rstrip(".?! ") in said
    assert said.endswith(", and the show has a Support link.")

    # Now-playing for a text or language-model assistant: both links, together.
    for_a_model = llm.IntentResponseDict(await _ask(hass, INTENT_WHATS_ON, name))
    assert for_a_model["speech_slots"] == {
        "episode_url": episode.episode_url,
        "support_url": episode.support_url,
    }


async def test_whats_on_without_a_support_link_does_not_mention_one(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, name, episode = _find(schedule_text_with_links, "no link")
    freezer.move_to(when)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = _said(await _ask(hass, INTENT_WHATS_ON, name))

    assert episode.feed_title.rstrip(".?! ") in said
    assert "Support" not in said


async def test_a_bulletin_is_called_a_bulletin_and_has_no_support_link(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, name, _episode = _find(schedule_text_with_links, "bulletin")
    freezer.move_to(when)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    assert _said(await _ask(hass, INTENT_WHATS_ON, name)) == (
        f"Static {name} is playing a community bulletin."
    )
    response = await _ask(hass, INTENT_SUPPORT_LINK, name)
    assert _said(response) == (
        f"Static {name} is playing a community bulletin, which has no Support link."
    )
    assert response.card == {}
    assert "support_url" not in llm.IntentResponseDict(response).get("speech_slots", {})
    whats_on = llm.IntentResponseDict(await _ask(hass, INTENT_WHATS_ON, name))
    assert "support_url" not in whats_on.get("speech_slots", {})


async def test_the_support_link_is_said_and_attached_in_full(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when, name, episode = _find(schedule_text_with_links, "link")
    assert episode.support_url is not None
    freezer.move_to(when)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    # An assistant may pass the name in any case, or the station's id.
    response = await _ask(hass, INTENT_SUPPORT_LINK, name.lower())

    said = _said(response)
    assert said.startswith("You can support ")
    assert spoken_link(episode.support_url) in said
    assert "https://" not in said
    assert response.card["simple"] == {"title": "Support", "content": episode.support_url}

    # An assistant with a language model is given this, without the card. The
    # whole address has to be in it, not only the shortened one that is spoken.
    for_a_model = llm.IntentResponseDict(response)
    assert "card" not in for_a_model
    assert for_a_model["speech_slots"]["support_url"] == episode.support_url
    assert for_a_model["speech_slots"]["episode_url"] == episode.episode_url


async def test_a_show_without_a_support_page_says_so_and_asks_no_feed(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
    feeds_asked: list[str],
) -> None:
    when, name, _episode = _find(schedule_text_with_links, "no link")
    freezer.move_to(when)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    said = _said(await _ask(hass, INTENT_SUPPORT_LINK, name))

    assert said.endswith(" has no Support link.")
    # This schedule carries links, so a show without one has none: no feed is read.
    assert feeds_asked == []


async def test_asked_for_the_stations_it_names_every_one_in_dial_order(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(START)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    assert _said(await _ask(hass, INTENT_STATIONS, None)) == (
        "Static's stations are News, Work, Learn, Weird, Nature, SHEILA B, Make, Sleep and Unite."
    )


async def test_before_setup_the_intents_say_static_is_not_set_up(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(START)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _said(await _ask(hass, INTENT_WHATS_ON, "News")) == "Static Radio is not set up."
    assert _said(await _ask(hass, INTENT_STATIONS, None)) == "Static Radio is not set up."


async def test_a_missing_or_unknown_station_and_a_schedule_past_its_day(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(START)
    await _set_up(hass, entry, aioclient_mock, schedule_text_with_links)

    for intent_type in (INTENT_WHATS_ON, INTENT_SUPPORT_LINK):
        assert _said(await _ask(hass, intent_type, None)) == (
            "Say which Static station, for example Static News."
        )
        assert _said(await _ask(hass, intent_type, "Jazz?")) == (
            "Static's stations are News, Work, Learn, Weird, Nature, SHEILA B, Make, "
            "Sleep and Unite."
        )

    # Static's next file has not come: the copy in hand is still read.
    freezer.move_to(START + timedelta(hours=48))  # more than 30 h past its epoch
    assert _said(await _ask(hass, INTENT_WHATS_ON, "News")).startswith("Static News is playing ")


# -- titles as the shows write them -------------------------------------------

LONG_TITLE = "An archive recording " + "of a very long title " * 16
HOSTILE = (  # (feedTitle, title): what feeds write, made to break a one-sentence reply
    ("Live Well. Be Wise", "What Happens To Economy? | Steve Hanke"),
    ("Democracy Now!", "Democracy Now! 2026-11-12 Thursday"),
    ("", "???"),
    ("Show\nwith a line break", "Is it over?! Part 2..."),
    (LONG_TITLE, LONG_TITLE),
    ("¿Qué pasa?", "Economic Update with Richard D. Wolff. St. Louis edition"),
    ("Strange Year: A Strange History Podcast", "216. 1990"),
    ("St. Louis on the Air", "He fought in Vietnam at 19. A new film tells his story"),
)
TRACKED = "https://www.patreon.com/show?utm_medium=unknown&utm_source=join_link#tiers"


@pytest.mark.parametrize(
    ("title", "said"),
    [
        ("Live Well. Be Wise", "Live Well, Be Wise"),
        ("What Happens To Economy? | Steve Hanke", "What Happens To Economy, Steve Hanke"),
        ("Democracy Now! 2026-11-12 Thursday", "Democracy Now, 2026-11-12 Thursday"),
        ("Economic Update with Richard D. Wolff", "Economic Update with Richard D. Wolff"),
        ("St. Louis on Air", "St. Louis on Air"),
        ("Wait... what?!", "Wait, what"),
        ("1,000 Days | Part 2", "1,000 Days, Part 2"),
        ("line one\n\nline two", "line one line two"),
        ("¿Qué pasa? Nada.", "Qué pasa, Nada"),
        # Titles from the saved schedules: a period after a number ends a sentence too.
        ("216. 1990", "216, 1990"),
        ("2. Her Doubts", "2, Her Doubts"),
        (
            "He fought in Vietnam at 19. A new film tells",
            "He fought in Vietnam at 19, A new film tells",
        ),
        ("Version 3.5 is out", "Version 3.5 is out"),
        ("Un café. Y nada más", "Un café, Y nada más"),
        ("Live from the USA. Tonight", "Live from the USA, Tonight"),
        ("The U.S. economy", "The U.S. economy"),
        ("*Foreign Soldiers*. Leiden", "*Foreign Soldiers*, Leiden"),
        ("The Trial (Part 2). Next week", "The Trial (Part 2), Next week"),
        ("a, , b", "a, , b"),
        ("???", ""),
        ("x" * 400, "x" * TITLE_MAX_CHARS),
    ],
)
def test_a_title_is_made_to_fit_in_one_sentence(title: str, said: str) -> None:
    assert _plain(title) == said


def test_a_title_of_any_length_is_read_in_no_time() -> None:
    # A show writes its own title, and it is cleaned in the event loop. The
    # pattern that found breaks took 6 s over 16,000 characters of ", ".
    started = time.perf_counter()
    assert _plain("a" + ", " * 8000 + "b") == "a"  # cut at 120, and no comma left at its end
    assert time.perf_counter() - started < 1


def test_a_long_title_is_cut_at_a_word() -> None:
    said = _plain(LONG_TITLE)
    assert len(said) <= TITLE_MAX_CHARS
    assert LONG_TITLE.startswith(said)
    assert LONG_TITLE[len(said)] == " "


def _with_hostile_titles(schedule_text: str, when: datetime) -> tuple[str, dict[str, Episode]]:
    """The schedule with every show live at that instant retitled, and what is live."""
    raw: dict[str, Any] = json.loads(schedule_text)
    on_air = _on_air(schedule_text, when)
    shows = [(n, e) for n, e in sorted(on_air.items()) if not e.is_bulletin]
    assert len(shows) >= len(HOSTILE)
    for place, (name, episode) in enumerate(shows):
        feed_title, title = HOSTILE[place % len(HOSTILE)]
        station = next(s for s in raw["categories"].values() if s["display_name"] == name)
        for raw_episode in station["episodes"]:
            if raw_episode["episodeId"] == episode.episode_id:
                raw_episode.update({"feedTitle": feed_title, "title": title, "supportUrl": TRACKED})
    return json.dumps(raw), on_air


async def test_every_reply_is_one_sentence_whatever_the_titles_hold(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(START)
    doctored, on_air = _with_hostile_titles(schedule_text_with_links, START)
    await _set_up(hass, entry, aioclient_mock, doctored)

    longest = len("Static SHEILA B is playing , , and the show has a Support link.")
    for name, episode in on_air.items():
        whats_on = _said(await _ask(hass, INTENT_WHATS_ON, name))
        assert len(whats_on) <= longest + 2 * TITLE_MAX_CHARS, whats_on
        for intent_type in (INTENT_SUPPORT_LINK, INTENT_SEND_SUPPORT_LINK):
            said = _said(await _ask(hass, intent_type, name))
            if not episode.is_bulletin:
                assert said.endswith(" at patreon.com/show."), said
                assert not said.startswith(("You can support ,", "You can support  ")), said


@pytest.mark.parametrize(
    ("url", "spoken"),
    [
        ("https://www.patreon.com/example/", "patreon.com/example"),
        ("http://example.org", "example.org"),
        ("https://example.com/a/b?c=1", "example.com/a/b"),
        ("https://www.patreon.com/x?utm_source=join_link&utm_medium=web", "patreon.com/x"),
        ("https://example.org/give/#tiers", "example.org/give"),
    ],
)
def test_a_link_is_said_without_its_scheme_or_query(url: str, spoken: str) -> None:
    assert spoken_link(url) == spoken
