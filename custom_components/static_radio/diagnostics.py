"""What a listener can download from the integration's page to go with a bug report.

The options, and the schedule in hand: its format, its broadcast day, when it
was built, its stations, and whether it is for a day near now. Nothing that
would let someone else listen in or reach the listener goes in: the speakers'
stream keys and the phone the Support link is sent to are redacted, and no
address from the schedule is included, so no signed URL can leak.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import StaticConfigEntry
from .const import CONF_NOTIFY_SERVICE
from .coordinator import StaticCoordinator, now_ms
from .schedule import SCHEMA_VERSION
from .stream import CONF_STREAM_KEYS

TO_REDACT = {CONF_STREAM_KEYS, CONF_NOTIFY_SERVICE}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: StaticConfigEntry
) -> dict[str, Any]:
    """The entry's settings and the state of its schedule, with nothing secret in them."""
    coordinator: StaticCoordinator | None = getattr(entry, "runtime_data", None)
    return {
        "data": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
        "schedule": _schedule(coordinator) if coordinator is not None else None,
    }


def _schedule(coordinator: StaticCoordinator) -> dict[str, Any]:
    schedule = coordinator.data
    found: dict[str, Any] = {
        "expected_schema_version": SCHEMA_VERSION,
        "last_seen_schema_version": coordinator.seen_schema_version,
        "last_update_success": coordinator.last_update_success,
        "carries_support_links": coordinator.schedule_has_links,
    }
    if schedule is None:
        return found | {"in_hand": None}
    return found | {
        "in_hand": {
            "schema_version": schedule.schema_version,
            "daily_epoch_utc": dt_util.utc_from_timestamp(schedule.epoch_ms / 1000).isoformat(),
            "generated_at_utc": schedule.generated_at_utc,
            "is_current_day": schedule.is_current_day(now_ms()),
            "stations": [station.station_id for station in schedule.stations],
        }
    }
