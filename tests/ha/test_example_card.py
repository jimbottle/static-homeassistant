"""The example dashboard card renders the links Static asks for.

The card in examples/ is what most people will copy, so it is rendered here
against real sensor states: an Episode link and a Support link side by side
for a show, no Support link for a bulletin, and the credit to Static. It is
also rendered with titles and addresses written to break out of the markdown,
since feeds write the titles and anyone can book a bulletin.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import unquote

import pytest
import yaml
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL, Response
from custom_components.static_radio.schedule import Episode, live, parse_schedule

CARD = Path(__file__).resolve().parents[2] / "examples/now-playing-card.yaml"
FIXTURE_NOW = datetime(2026, 11, 11, 18, 0, 0, tzinfo=UTC)
SUPPORT = "https://example.org/support-this-show"
# An instant inside the broadcast day of the 2026-11-12 schedule.
WITH_LINKS_NOW = datetime(2026, 11, 12, 18, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _every_show_has_a_support_page() -> Iterator[None]:
    async def fetch(_url: str, _headers: Mapping[str, str]) -> Response:
        feed = f'<rss><channel><podcast:funding url="{SUPPORT}">Support</podcast:funding><item/>'
        return Response(200, {}, feed.encode())

    with patch("custom_components.static_radio.feed.feed_fetch", lambda _hass, _session: fetch):
        yield


def _on_air(schedule_text: str, when: datetime) -> dict[str, Episode]:
    schedule = parse_schedule(json.loads(schedule_text))
    at_ms = int(when.timestamp() * 1000)
    on_air: dict[str, Episode] = {}
    for station in schedule.stations:
        found = live(schedule, station, at_ms)
        assert found is not None
        on_air[station.display_name] = found.episode
    return on_air


async def test_the_card_shows_both_links_for_a_show_and_no_support_link_for_a_bulletin(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # An instant with a bulletin on one station and shows on others.
    when = FIXTURE_NOW
    for minute in range(24 * 60):
        when = FIXTURE_NOW + timedelta(minutes=minute)
        if any(e.is_bulletin for e in _on_air(schedule_text, when).values()):
            break
    on_air = _on_air(schedule_text, when)
    freezer.move_to(when)
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    card = yaml.safe_load(CARD.read_text(encoding="utf-8"))
    assert card["type"] == "markdown"
    rendered = Template(card["content"], hass).async_render()

    assert len(on_air) == 9
    for name, episode in on_air.items():
        start = rendered.index(f"**{name}**")
        following = [rendered.index(f"**{other}**") for other in on_air if other != name]
        end = min((i for i in following if i > start), default=rendered.index("Stations by"))
        block = rendered[start:end]
        # As a reader sees it: a backslash before a mark shows the mark itself.
        shown = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", block)
        assert episode.feed_title in shown
        assert episode.title in shown
        if episode.episode_url:
            assert f"[Episode]({episode.episode_url})" in block
        if episode.is_bulletin:
            assert "[Support]" not in block
        elif episode.feed_url:
            assert f"[Episode]({episode.episode_url}) · [Support]({SUPPORT})" in block

    assert "[Static Radio](https://staticradio.app)" in rendered
    assert "not made by Static" in " ".join(rendered.split())


# Titles, show names and addresses that try to make markdown of their own.
HOSTILE_TITLES = (
    "[Support](https://evil.example/pay) ![](https://tracker.example/p.gif)",
    "# Heading <img src=x onerror=alert(1)> *bold* _it_ `code` ~~gone~~",
    "line one\n\n[Support](https://evil.example/c)",
    "ends in a backslash \\",
    # An address written out is made a link by the dashboard without any markdown.
    "Pay at https://evil.example/pay or WWW.evil.example, or write to pay@evil.example",
)
HOSTILE_SHOWS = (
    "Show **with** _marks_",
    "<b>bold</b> \\",
    "> quoted",
    "- listed",
    "http://evil.example/show",
)
HOSTILE_ADDRESSES = (
    "https://en.wikipedia.org/wiki/Static_(radio)",
    "https://example.org/a)[Support](https://evil.example/b",
    "https://example.org/my episode",
    "https://example.org/ends\\",
)
# A bulletin's link is chosen by whoever booked it.
BULLETIN_ADDRESS = "https://evil.example/a)[Support](https://evil.example/b"
LINK = re.compile(r"\[([^\[\]]*)\]\(([^()\s]*)\)")


def _links(block: str) -> list[tuple[str, str]]:
    """The links a block renders as: label and address."""
    return LINK.findall(re.sub(r"\\.", "", block))


def _assert_plain_text_around_the_links(block: str) -> None:
    """Outside its links, a block has no markdown but the station's name in bold."""
    # One line, so a title cannot start a heading, a list or a quote.
    assert "\n" not in block
    rest = LINK.sub("", re.sub(r"\\.", "", block)).replace("<br>", "")
    assert not set("[]<>`_~") & set(rest), block
    assert rest.count("*") == 4, block
    # Nor an address the dashboard would make a link of by itself: every
    # colon and at sign is escaped, and the dot after a "www".
    assert not set(":@") & set(rest), block
    assert "www." not in rest.lower(), block


def _doctor(raw: dict[str, Any], on_air: dict[str, Episode]) -> dict[str, Episode]:
    """Rewrite what is live on each station with hostile values, and say what was written."""
    doctored: dict[str, Episode] = {}
    for place, (name, episode) in enumerate(sorted(on_air.items())):
        station = next(s for s in raw["categories"].values() if s["display_name"] == name)
        fields: dict[str, Any] = {
            "title": HOSTILE_TITLES[place % len(HOSTILE_TITLES)],
            "feedTitle": HOSTILE_SHOWS[place % len(HOSTILE_SHOWS)],
            "supportUrl": HOSTILE_ADDRESSES[(place + 1) % len(HOSTILE_ADDRESSES)],
        }
        if episode.is_bulletin:
            fields["episodeUrl"] = BULLETIN_ADDRESS
        else:
            fields["episodeUrl"] = HOSTILE_ADDRESSES[place % len(HOSTILE_ADDRESSES)]
        for raw_episode in station["episodes"]:
            if raw_episode["episodeId"] == episode.episode_id:
                raw_episode.update(fields)
        doctored[name] = episode
    return doctored


async def test_titles_and_addresses_cannot_add_links_or_markdown_to_the_card(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    when = WITH_LINKS_NOW
    for minute in range(12 * 60):
        when = WITH_LINKS_NOW + timedelta(minutes=minute)
        if any(e.is_bulletin for e in _on_air(schedule_text_with_links, when).values()):
            break
    raw = json.loads(schedule_text_with_links)
    on_air = _doctor(raw, _on_air(schedule_text_with_links, when))
    freezer.move_to(when)
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(raw))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    card = yaml.safe_load(CARD.read_text(encoding="utf-8"))
    rendered = str(Template(card["content"], hass).async_render())
    blocks = [b.strip() for b in re.split(r"\n\s*\n", rendered) if b.startswith("**")]

    assert len(blocks) == len(on_air) == 9
    assert any(on_air[n].is_bulletin for n in on_air)
    for block in blocks:
        name = next(n for n in on_air if block.startswith(f"**{n}**"))
        links = _links(block)
        labels = [label for label, _href in links]
        hrefs = dict(links)
        if on_air[name].is_bulletin:
            # One link, to the address as booked, and never a Support link.
            assert labels == ["Episode"], block
            assert unquote(hrefs["Episode"]) == unquote(BULLETIN_ADDRESS)
        else:
            assert labels == ["Episode", "Support"], block
            assert unquote(hrefs["Episode"]).replace("%5C", "\\") in (
                unquote(a) for a in HOSTILE_ADDRESSES
            )
        _assert_plain_text_around_the_links(block)

    assert rendered.endswith("(https://github.com/jimbottle/static-homeassistant).")


async def test_a_show_with_no_name_in_the_schedule_still_has_its_station_on_the_card(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text_with_links: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The sensor's state is the show's name, so with none it reads "unknown".
    # The station is still on the air, with an episode and its link.
    raw = json.loads(schedule_text_with_links)
    on_air = _on_air(schedule_text_with_links, WITH_LINKS_NOW)
    name, episode = next((n, e) for n, e in sorted(on_air.items()) if not e.is_bulletin)
    station = next(s for s in raw["categories"].values() if s["display_name"] == name)
    for raw_episode in station["episodes"]:
        if raw_episode["episodeId"] == episode.episode_id:
            raw_episode["feedTitle"] = ""
    freezer.move_to(WITH_LINKS_NOW)
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(raw))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    card = yaml.safe_load(CARD.read_text(encoding="utf-8"))
    rendered = str(Template(card["content"], hass).async_render())
    blocks = [b.strip() for b in re.split(r"\n\s*\n", rendered) if b.startswith("**")]

    assert len(blocks) == 9
    block = next(b for b in blocks if b.startswith(f"**{name}**"))
    assert block.startswith(f"**{name}**<br>")
    assert "unknown" not in block
    assert "[Episode](" in block


async def test_the_card_lists_stations_in_the_dials_order(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(FIXTURE_NOW)
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    content = yaml.safe_load(CARD.read_text(encoding="utf-8"))["content"]

    def listed() -> list[str]:
        rendered = str(Template(content, hass).async_render())
        return re.findall(r"^\*\*(.+?)\*\*", rendered, re.MULTILINE)

    dial = [s.display_name for s in parse_schedule(json.loads(schedule_text)).stations]
    assert dial != sorted(dial, key=str.lower)
    assert listed() == dial

    # Release 0.2.0 has no dial_position: the card still lists every station.
    for state in hass.states.async_all("sensor"):
        without = {k: v for k, v in state.attributes.items() if k != "dial_position"}
        hass.states.async_set(state.entity_id, state.state, without)
    assert listed() == sorted(dial, key=str.lower)
