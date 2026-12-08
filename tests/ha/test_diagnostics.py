"""The diagnostics a listener downloads for a bug report: useful, and with nothing secret in it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.static_radio.api import SCHEDULE_URL
from custom_components.static_radio.const import CONF_NOTIFY_SERVICE
from custom_components.static_radio.diagnostics import async_get_config_entry_diagnostics
from custom_components.static_radio.schedule import WRONG_DAY_MS

FIXTURE_NOW = datetime(2026, 11, 11, 18, 0, 0, tzinfo=UTC)
KEY = "a-stream-key-nobody-else-may-see"
PHONE = "notify.mobile_app_someones_phone"


async def test_diagnostics_say_what_schedule_is_in_hand_and_redact_the_secrets(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    schedule_text: str,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(FIXTURE_NOW)
    hass.config_entries.async_update_entry(
        entry,
        data={"stream_keys": {"media_player.kitchen": KEY}},
        options={CONF_NOTIFY_SERVICE: PHONE, "announce": True},
    )
    aioclient_mock.get(SCHEDULE_URL, text=schedule_text)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    raw = json.loads(schedule_text)

    found = json.loads(json.dumps(await async_get_config_entry_diagnostics(hass, entry)))

    assert found["data"] == {"stream_keys": "**REDACTED**"}
    assert found["options"] == {CONF_NOTIFY_SERVICE: "**REDACTED**", "announce": True}
    schedule = found["schedule"]
    assert isinstance(schedule, dict)
    assert schedule["expected_schema_version"] == 8
    assert schedule["last_seen_schema_version"] == 8
    assert schedule["last_update_success"] is True
    in_hand = schedule["in_hand"]
    assert isinstance(in_hand, dict)
    assert in_hand["schema_version"] == 8
    assert datetime.fromisoformat(in_hand["daily_epoch_utc"]) == datetime.fromisoformat(
        raw["daily_epoch_utc"]
    )
    assert in_hand["generated_at_utc"] == raw["generated_at_utc"]
    assert in_hand["is_current_day"] is True
    assert sorted(in_hand["stations"]) == sorted(raw["categories"])

    text = json.dumps(found)
    assert KEY not in text
    assert PHONE not in text
    assert "://" not in text  # no address from the schedule, signed or not

    # A day on with no new file, the copy in hand is still reported, and as not current.
    freezer.move_to(FIXTURE_NOW + timedelta(milliseconds=WRONG_DAY_MS, hours=1))
    later = await async_get_config_entry_diagnostics(hass, entry)
    later_schedule = later["schedule"]
    assert isinstance(later_schedule, dict)
    later_in_hand = later_schedule["in_hand"]
    assert isinstance(later_in_hand, dict)
    assert later_in_hand["is_current_day"] is False
