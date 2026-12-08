"""Setup, the schedule's upkeep and unloading, inside Home Assistant.

These hold the integration to the ground rules in Static's developer guide at
the point where it meets a real HTTP session: one address, GET, the User-Agent, the 15-minute
floor through reloads and failed setups, and If-None-Match.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import NO_COPY_RETRY_S, SCHEDULE_URL
from custom_components.static_radio.const import DOMAIN
from custom_components.static_radio.coordinator import (
    REFRESH_INTERVAL,
    SCHEMA_ISSUE,
    StaticCoordinator,
)
from custom_components.static_radio.schedule import WRONG_DAY_MS

MANIFEST = json.loads(
    (
        Path(__file__).resolve().parents[2] / "custom_components/static_radio/manifest.json"
    ).read_text(encoding="utf-8")
)
STATION = "nature_01"

# An instant inside the saved schedule's broadcast day.
FIXTURE_NOW = datetime(2026, 11, 11, 18, 0, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_entities() -> Iterator[None]:
    """These tests are about the schedule's upkeep, so nothing listens unless a test does."""
    with patch("custom_components.static_radio.PLATFORMS", []):
        yield


@pytest.fixture(autouse=True)
def _inside_the_fixtures_day(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(FIXTURE_NOW)


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> StaticCoordinator:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: StaticCoordinator = entry.runtime_data
    return coordinator


def _state(entry: MockConfigEntry) -> ConfigEntryState:
    """Read fresh each time, so mypy does not carry an earlier value forward."""
    state: ConfigEntryState = entry.state
    return state


def _headers(aioclient_mock: AiohttpClientMocker, call: int) -> dict[str, str]:
    return {k.lower(): v for k, v in aioclient_mock.mock_calls[call][3].items()}


async def test_setup_loads_the_schedule_with_one_polite_request(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    coordinator = await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert len(coordinator.data.stations) == 9
    assert coordinator.live(STATION) is not None

    assert aioclient_mock.call_count == 1
    method, url, _data, _headers_sent = aioclient_mock.mock_calls[0]
    assert method.upper() == "GET"
    assert str(url) == SCHEDULE_URL
    sent = _headers(aioclient_mock, 0)
    assert sent["user-agent"] == f"HomeAssistant-Static/{MANIFEST['version']}"
    assert sent["accept-language"] == "en"
    assert "if-none-match" not in sent


async def test_a_reload_does_not_ask_static_again(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    await _set_up(hass, entry)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert len(entry.runtime_data.data.stations) == 9
    assert aioclient_mock.call_count == 1


async def _pass(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int) -> None:
    for _ in range(seconds // 5):
        freezer.tick(timedelta(seconds=5))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def test_a_failed_setup_retries_after_a_minute_not_inside_it(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # Home Assistant started before the network was up: the request never left.
    no_route = aiohttp.ClientConnectorError(Mock(), OSError(101, "Network is unreachable"))
    aioclient_mock.get(SCHEDULE_URL, exc=no_route)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(entry) is ConfigEntryState.SETUP_RETRY
    assert entry.reason == "Static's schedule could not be fetched or used"
    assert aioclient_mock.call_count == 1

    # Home Assistant retries at 5, 15 and 35 s. None of those asks again.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    await _pass(hass, freezer, NO_COPY_RETRY_S - 5)
    assert _state(entry) is ConfigEntryState.SETUP_RETRY
    assert aioclient_mock.call_count == 0

    # The retry at 75 s asks, and setup completes: not a quarter of an hour on.
    await _pass(hass, freezer, 30)
    assert _state(entry) is ConfigEntryState.LOADED
    assert aioclient_mock.call_count == 1


async def test_a_setup_cut_off_after_the_request_went_out_is_not_retried_in_a_minute(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    # The connection was made and then reset: the request may have arrived,
    # so Static is not asked again inside its 15 minutes.
    aioclient_mock.get(SCHEDULE_URL, exc=aiohttp.ClientOSError(104, "Connection reset by peer"))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(entry) is ConfigEntryState.SETUP_RETRY
    assert aioclient_mock.call_count == 1

    # Home Assistant retries at 5, 15, 35 and 75 s. None of those asks again.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    await _pass(hass, freezer, NO_COPY_RETRY_S + 30)
    assert _state(entry) is ConfigEntryState.SETUP_RETRY
    assert aioclient_mock.call_count == 0


async def test_an_unusable_schedule_does_not_cost_the_good_one(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text, headers={"ETag": '"day-1"'})
    coordinator = await _set_up(hass, entry)
    remove = coordinator.async_add_listener(lambda: None)

    # Static serves a file that is valid JSON with nothing playable in it.
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        SCHEDULE_URL,
        text=json.dumps({"schema_version": 8, "categories": {}}),
        headers={"ETag": '"broken"'},
    )
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1
    assert len(coordinator.data.stations) == 9
    remove()

    # A reload in that window still loads, from the copy kept.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(entry) is ConfigEntryState.LOADED
    assert len(entry.runtime_data.data.stations) == 9

    # And the next request offers the good file's ETag, not the broken one's.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, status=304)
    remove = entry.runtime_data.async_add_listener(lambda: None)
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1
    assert _headers(aioclient_mock, 0)["if-none-match"] == '"day-1"'
    remove()


async def test_the_schedule_is_only_refreshed_while_something_listens(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text, headers={"ETag": '"day-1"'})
    coordinator = await _set_up(hass, entry)

    freezer.tick(REFRESH_INTERVAL * 3)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1  # nobody listening, nothing asked

    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, status=304)
    before = coordinator.data
    remove = coordinator.async_add_listener(lambda: None)
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert aioclient_mock.call_count == 1
    assert _headers(aioclient_mock, 0)["if-none-match"] == '"day-1"'
    assert coordinator.data is before  # a 304 keeps the copy in hand
    assert coordinator.last_update_success
    remove()


async def test_listeners_are_woken_when_a_station_changes_episode(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    coordinator = await _set_up(hass, entry)
    now_ms = int(FIXTURE_NOW.timestamp() * 1000)
    boundaries = sorted(
        found.next_at_ms
        for station in coordinator.data.stations
        if (found := coordinator.live(station.station_id, now_ms)) is not None
    )
    first = boundaries[0]
    assert first - now_ms < REFRESH_INTERVAL.total_seconds() * 1000, "pick another instant"

    woken: list[int] = []
    remove = coordinator.async_add_listener(lambda: woken.append(1))

    freezer.move_to(FIXTURE_NOW + timedelta(milliseconds=first - now_ms - 1000))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert woken == []

    freezer.move_to(FIXTURE_NOW + timedelta(milliseconds=first - now_ms))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert woken == [1]
    remove()


async def test_an_unfamiliar_schedule_format_raises_a_notice_that_clears_itself(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    issues = ir.async_get(hass)
    newer = json.loads(schedule_text) | {"schema_version": 9}
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(newer), headers={"ETag": '"v9"'})
    coordinator = await _set_up(hass, entry)

    # The schedule is still used; the listener is told.
    assert len(coordinator.data.stations) == 9
    issue = issues.async_get_issue(DOMAIN, SCHEMA_ISSUE)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders == {"found": "9", "expected": "8"}
    assert not issue.is_fixable

    # Static goes back to the format this was written for: the notice goes.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text, headers={"ETag": '"v8"'})
    remove = coordinator.async_add_listener(lambda: None)
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, SCHEMA_ISSUE) is None
    remove()


async def test_a_newer_format_that_cannot_be_read_still_raises_the_notice(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    issues = ir.async_get(hass)
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text, headers={"ETag": '"v8"'})
    coordinator = await _set_up(hass, entry)
    remove = coordinator.async_add_listener(lambda: None)

    # Static moves to a format whose shape this integration cannot read.
    unreadable = json.loads(schedule_text) | {"schema_version": 9, "categories": []}
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(unreadable), headers={"ETag": '"v9"'})
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert len(coordinator.data.stations) == 9  # the copy in hand plays on
    issue = issues.async_get_issue(DOMAIN, SCHEMA_ISSUE)
    assert issue is not None
    assert issue.translation_placeholders == {"found": "9", "expected": "8"}
    remove()


async def test_a_first_file_in_a_format_that_cannot_be_read_raises_the_notice(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    unreadable = json.loads(schedule_text) | {"schema_version": 9, "categories": []}
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(unreadable))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _state(entry) is ConfigEntryState.SETUP_RETRY
    assert entry.reason == "Static's schedule could not be fetched or used"
    assert ir.async_get(hass).async_get_issue(DOMAIN, SCHEMA_ISSUE) is not None


async def test_the_notice_stays_through_a_reload_ignored_and_goes_with_the_entry(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    issues = ir.async_get(hass)
    newer = json.loads(schedule_text) | {"schema_version": 9}
    aioclient_mock.get(SCHEDULE_URL, text=json.dumps(newer))
    await _set_up(hass, entry)
    issues.async_ignore(DOMAIN, SCHEMA_ISSUE, True)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    issue = issues.async_get_issue(DOMAIN, SCHEMA_ISSUE)
    assert issue is not None
    assert issue.dismissed_version is not None  # the listener's choice holds

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, SCHEMA_ISSUE) is not None

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, SCHEMA_ISSUE) is None


async def test_the_usual_format_raises_no_notice(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    await _set_up(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, SCHEMA_ISSUE) is None


def _shifted(schedule_text: str, by: timedelta) -> str:
    """The saved schedule moved to another broadcast day."""
    raw = json.loads(schedule_text)
    epoch = datetime.fromisoformat(raw["daily_epoch_utc"]) + by
    return json.dumps(raw | {"daily_epoch_utc": epoch.isoformat()})


async def test_the_schedule_in_hand_plays_on_until_the_next_one_arrives(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    coordinator = await _set_up(hass, entry)
    assert coordinator.live(STATION) is not None
    assert coordinator.live("no_such_station") is None
    woken: list[int] = []
    remove = coordinator.async_add_listener(lambda: woken.append(1))

    # Static's next file is a day late: the loop goes on, as the guide says.
    late = FIXTURE_NOW + timedelta(milliseconds=WRONG_DAY_MS) + timedelta(minutes=30)
    freezer.move_to(late)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.live(STATION) is not None

    # Listeners are still woken when a station moves on.
    late_ms = int(late.timestamp() * 1000)
    first = min(
        found.next_at_ms
        for station in coordinator.data.stations
        if (found := coordinator.live(station.station_id)) is not None
    )
    assert first - late_ms < REFRESH_INTERVAL.total_seconds() * 1000, "pick another instant"
    woken.clear()
    freezer.move_to(late + timedelta(milliseconds=first - late_ms - 1000))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert woken == []
    freezer.move_to(late + timedelta(milliseconds=first - late_ms))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert woken == [1]
    remove()


async def test_a_fetched_file_for_another_day_is_not_taken(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text, headers={"ETag": '"today"'})
    coordinator = await _set_up(hass, entry)
    before = coordinator.data
    remove = coordinator.async_add_listener(lambda: None)

    # A stale copy from a cache, two days old.
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        SCHEDULE_URL,
        text=_shifted(schedule_text, timedelta(days=-2)),
        headers={"ETag": '"old"'},
    )
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1
    assert coordinator.data is before
    assert coordinator.live(STATION) is not None

    # Its ETag is not kept, so it cannot come back as a 304.
    aioclient_mock.clear_requests()
    aioclient_mock.get(SCHEDULE_URL, status=304)
    freezer.tick(REFRESH_INTERVAL + timedelta(seconds=5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _headers(aioclient_mock, 0)["if-none-match"] == '"today"'
    remove()


async def test_a_first_file_for_another_day_is_not_taken(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=_shifted(schedule_text, timedelta(days=2)))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(entry) is ConfigEntryState.SETUP_RETRY


async def test_unloading_leaves_nothing_running(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
) -> None:
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    coordinator = await _set_up(hass, entry)
    coordinator.async_add_listener(lambda: None)  # never removed, as a careless entity would

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # The harness fails this test if a timer is still pending at the end.

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.config_entries.async_entries(DOMAIN) == []
