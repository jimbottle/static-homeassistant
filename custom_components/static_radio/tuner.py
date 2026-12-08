"""Which station a request means, and what to say when the station changes.

Static's dial is the list of stations in the schedule, in the order the Static
app shows them (schedule.APP_ORDER).
This file answers three questions for anything that tunes (voice, a
dashboard, a dial): which station is this name, which station is one step
along the dial, and what is said aloud when the station changes.

Two rules are kept here:

- A station is asked for by Static's own name for it and by nothing else. The
  names come from the schedule; this file invents none.
- Whenever the station changes, the reply says which station it now is, using
  Static's name exactly as Static writes it.

It imports nothing from Home Assistant and plays nothing: tune.py does the
tuning, with the answers from here.
"""

from __future__ import annotations

from collections.abc import Sequence

from .schedule import Station

NO_STATIONS = "Static has no stations on the dial right now."


def find_station(stations: Sequence[Station], said: str) -> Station | None:
    """The station with this name. Only Static's own names match.

    Those are the station's display name, the same name as it appears on the
    dial in capitals, and its id. Case is ignored, since speech has none.
    """
    wanted = said.strip().casefold()
    for station in stations:
        names = (station.display_name, station.u_tag, station.station_id)
        if wanted in (name.casefold() for name in names):
            return station
    return None


def step(stations: Sequence[Station], current_id: str | None, by: int) -> Station | None:
    """The station `by` places along the dial from the current one.

    The dial is a circle, as Static's own is: a step on from the last station
    lands on the first, and a step back from the first on the last. With
    nothing tuned yet, or a station that has left the dial, any step lands on
    the first station. None only when the dial has no stations.
    """
    if not stations:
        return None
    index = next((i for i, s in enumerate(stations) if s.station_id == current_id), None)
    if index is None:
        return stations[0]
    return stations[(index + by) % len(stations)]


def tuned_reply(station: Station) -> str:
    """Said whenever the station changes: which station it is now."""
    return f"Playing Static {station.display_name}."


def stations_reply(stations: Sequence[Station]) -> str:
    """Every station on the dial, in dial order, in one sentence.

    The answer when a listener asks what the stations are, and when the name
    asked for is not one of Static's.
    """
    names = [station.display_name for station in stations]
    if not names:
        return NO_STATIONS
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"Static's stations are {listed}."
