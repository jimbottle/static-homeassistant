"""Static Radio for Home Assistant (unofficial).

Plays Static Radio's (https://staticradio.app) live stations on Home Assistant
media players. This file is where Home Assistant starts and stops the
integration: it builds the one schedule client the whole install shares and
hands it to the coordinator.

Not affiliated with, endorsed by or supported by Static.
"""

from __future__ import annotations

import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .api import ScheduleClient
from .const import DOMAIN
from .coordinator import SCHEMA_ISSUE, StaticCoordinator, check_schedule, session_fetch
from .dial import async_setup_dials
from .intents import async_setup_intents
from .stream import async_setup_stream, prepare_openings, streams_after_unload
from .tune import async_setup_tune

type StaticConfigEntry = ConfigEntry[StaticCoordinator]

PLATFORMS = [Platform.SELECT, Platform.SENSOR]

# Set up from the UI only; there is nothing to put in configuration.yaml.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the voice intents and the tune action, once for the life of Home Assistant."""
    async_setup_intents(hass)
    async_setup_tune(hass)
    return True


async def _schedule_client(hass: HomeAssistant) -> ScheduleClient:
    """The schedule client, made once and kept for as long as Home Assistant runs.

    It lives outside the config entry on purpose. The 15-minute floor on
    schedule requests is kept by the client, so a reload, or Home Assistant
    retrying a failed setup every few seconds, must find the same client and
    not a new one with no memory of when it last asked.
    """
    client: ScheduleClient | None = hass.data.get(DOMAIN)
    if client is None:
        integration = await async_get_integration(hass, DOMAIN)
        client = ScheduleClient(
            session_fetch(async_get_clientsession(hass)),
            str(integration.version),
            # Looked up now, not when api.py was imported, so a test that
            # freezes time also moves this clock.
            clock=time.monotonic,
            # A file with nothing playable in it, or one for another broadcast
            # day, never replaces the copy in hand.
            check=check_schedule,
        )
        hass.data[DOMAIN] = client
    return client


async def async_setup_entry(hass: HomeAssistant, entry: StaticConfigEntry) -> bool:
    """Fetch the schedule and keep it current."""
    coordinator = StaticCoordinator(hass, entry, await _schedule_client(hass))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await async_setup_stream(hass)

    @callback
    def speak_the_names(_hass: HomeAssistant) -> None:
        prepare_openings(hass, entry)

    # Not before Home Assistant has started: text-to-speech and the assistant
    # whose voice is used load after this does, and a name asked for too soon
    # finds neither. On a reload this runs at once.
    entry.async_on_unload(async_at_started(hass, speak_the_names))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    async_setup_dials(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: StaticConfigEntry) -> bool:
    """Stop the timers. The schedule client stays, with its memory of the floor."""
    unloaded: bool = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Streams that are playing go on through a reload and end after a removal.
        streams_after_unload(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: StaticConfigEntry) -> None:
    """Take the notice about the schedule's format away with the integration.

    It stays through an unload or a reload, so a notice the listener chose to
    ignore stays ignored.
    """
    ir.async_delete_issue(hass, DOMAIN, SCHEMA_ISSUE)
