"""A station selector for each speaker chosen on the Configure screen.

Each selector lists Static's stations by Static's own names, in dial order,
and remembers the station last chosen for its speaker across restarts. That
memory is what "play Static" with no station named will come back to. The
station is remembered by its id, which is Static's key for it: the name is
Static's to change, and the choice follows it. The id is kept beside the
state across a restart (Home Assistant's extra restore data) and is not one
of the selector's attributes: the example card finds the now-playing sensors
by their station_id attribute, and a selector must not look like one.

Choosing a station here tunes the speaker to it: the stream is started
(play.py) and the choice is kept only once the speaker has taken it. Every
other way of tuning (tune.py) goes through the same selector, so the
dashboard always shows what the speaker was last asked to play.

Each selector also attaches to its speaker's watch (resume.py): one that
drops off the network while playing Static is tuned again when it returns.
The "playing_static" attribute says whether the speaker is, as far as can be
told.

A speaker taken off the Configure screen loses its selector, its watch and
the key in its stream address (stream.py), so that address no longer opens.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import StaticConfigEntry
from .const import CONF_SPEAKERS
from .coordinator import StaticCoordinator
from .device import service_device
from .play import async_play
from .resume import OnAir, forget_after_unload, forget_others, on_air_for
from .schedule import Station
from .stream import CONF_STREAM_KEYS
from .tune import SELECTORS_KEY, selector_unique_id, speaker_name
from .tuner import find_station


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StaticConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """One selector per chosen speaker, and none left over for a speaker taken off the list."""
    speakers: list[str] = entry.options.get(CONF_SPEAKERS, [])
    wanted = {_unique_id(entry, speaker) for speaker in speakers}
    registry = er.async_get(hass)
    dropped: set[str] = set()
    for known in er.async_entries_for_config_entry(registry, entry.entry_id):
        if known.domain == "select" and known.unique_id not in wanted:
            registry.async_remove(known.entity_id)
            dropped.add(known.unique_id.removeprefix(f"{entry.entry_id}_").removesuffix("_station"))
    _retire_keys(hass, entry, dropped)
    forget_others(hass, speakers)
    entry.async_on_unload(lambda: forget_after_unload(hass))
    async_add_entities(
        StationSelect(entry.runtime_data, entry, speaker, speaker_name(hass, speaker))
        for speaker in speakers
    )


def _unique_id(entry: StaticConfigEntry, speaker: str) -> str:
    return selector_unique_id(entry.entry_id, speaker)


def _retire_keys(hass: HomeAssistant, entry: StaticConfigEntry, speakers: set[str]) -> None:
    """Forget the stream keys of speakers taken off the list, so their addresses stop opening."""
    keys: dict[str, str] = entry.data.get(CONF_STREAM_KEYS, {})
    if speakers & keys.keys():
        kept = {speaker: key for speaker, key in keys.items() if speaker not in speakers}
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_STREAM_KEYS: kept})


@dataclass(frozen=True, slots=True)
class _Chosen(ExtraStoredData):
    """The station a selector is on, by Static's id for it: what a restart keeps."""

    station_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"station_id": self.station_id}


class StationSelect(CoordinatorEntity[StaticCoordinator], SelectEntity, RestoreEntity):
    """The Static station chosen for one speaker."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:radio-tower"

    def __init__(
        self,
        coordinator: StaticCoordinator,
        entry: StaticConfigEntry,
        speaker: str,
        speaker_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self.speaker = speaker
        self._attr_unique_id = _unique_id(entry, speaker)
        self._attr_name = f"{speaker_name} station"
        self._attr_device_info = service_device(entry)
        self._attr_current_option = None
        self._station_id: str | None = None
        self._on_air: OnAir | None = None
        # Hand-overs counted as they begin, and the count of the latest kept.
        # Two can overlap (the dial loading one while a voice asks for
        # another), and the slower to finish must not undo the later choice.
        self._begun = 0
        self._kept = 0

    async def async_added_to_hass(self) -> None:
        """Come back to the station chosen before the restart, if it is still on the dial."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        kept = await self.async_get_last_extra_data()
        self._keep(self._chosen_before(last, kept.as_dict() if kept is not None else {}))
        self.hass.data.setdefault(SELECTORS_KEY, {})[self.speaker] = self
        self._on_air = on_air_for(self.hass, self.speaker)
        self._on_air.attach(self._tune_again, self.async_write_ha_state)

    def _chosen_before(self, last: State | None, kept: dict[str, Any]) -> Station | None:
        """The station chosen before a restart: by its id, or by name where no id was kept."""
        station_id = kept.get("station_id")
        if isinstance(station_id, str):
            return self.coordinator.data.station(station_id)
        if last is None:
            return None
        stations = self.coordinator.data.stations
        return next((st for st in stations if st.display_name == last.state), None)

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _Chosen(self._station_id)

    def _keep(self, station: Station | None) -> None:
        self._station_id = station.station_id if station is not None else None
        self._attr_current_option = station.display_name if station is not None else None

    async def _tune_again(self) -> None:
        """Back on the station it was on, quietly: after the speaker dropped off, or
        played on from a pause behind the live moment."""
        station = self.station
        if station is None:
            # Said, not passed over: the speaker's watch would go on taking a
            # silent speaker for one that is playing Static.
            raise HomeAssistantError("the station it was on has left Static's dial")
        await self.async_tune(station, say=False)

    async def async_will_remove_from_hass(self) -> None:
        if self._on_air is not None:
            self._on_air.detach(self.async_write_ha_state)
        selectors = self.hass.data.get(SELECTORS_KEY, {})
        if selectors.get(self.speaker) is self:
            del selectors[self.speaker]
        await super().async_will_remove_from_hass()

    @property
    def station(self) -> Station | None:
        """The station this speaker was last tuned to, if it is still on the dial."""
        if self._station_id is None:
            return None
        return self.coordinator.data.station(self._station_id)

    async def async_tune(self, station: Station, *, say: bool) -> None:
        """Start the station on the speaker, then keep it as the choice.

        Unless a hand-over begun after this one has been kept already: the
        speaker was handed that one last, so this one is not its station.
        """
        self._begun += 1
        begun = self._begun
        if self._on_air is not None:
            # A player can report idle for a moment while it changes streams.
            self._on_air.starting()
        try:
            await async_play(self.hass, self._entry, self.speaker, station, say=say)
        except BaseException:
            # Refused, or called off: the speaker's watch is told, so that a
            # speaker it was about to put back is still put back.
            if self._on_air is not None:
                self._on_air.failed()
            raise
        if begun > self._kept:
            self._note(station, begun)
        elif self._on_air is not None:
            self._on_air.tuned()

    @callback
    def note(self, station: Station) -> None:
        """Keep a station as the choice: the speaker has been handed its stream.

        Called from outside (the media browser), it is the latest choice, over
        any hand-over begun before it and still under way.
        """
        self._note(station, self._begun)

    @callback
    def _note(self, station: Station, begun: int) -> None:
        self._kept = begun
        self._keep(station)
        if self._on_air is not None:
            self._on_air.tuned()
        self.async_write_ha_state()

    @property
    def options(self) -> list[str]:
        """Static's stations, by Static's names, in dial order."""
        return [station.display_name for station in self.coordinator.data.stations]

    @property
    def available(self) -> bool:
        return bool(self.coordinator.data.stations)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {
            "speaker": self.speaker,
            "playing_static": self._on_air is not None and self._on_air.on,
        }

    async def async_select_option(self, option: str) -> None:
        """Tune the speaker. Only one of Static's own names is accepted."""
        station = find_station(self.coordinator.data.stations, option)
        if station is None:
            raise ValueError(f"{option} is not a Static station")
        await self.async_tune(station, say=True)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Follow the station's name. One that has left the dial is no longer the choice."""
        self._keep(self.station)
        super()._handle_coordinator_update()
