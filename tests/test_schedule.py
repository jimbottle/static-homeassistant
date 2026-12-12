"""schedule.py against Static's own answers, on a saved copy of the schedule.

live-expected.*.json holds what the reference player (t/live_test.pl in
static-squeezebox) and the developer guide's liveNow() gave for every station
at instants chosen to hit the edges: before the epoch, inside a gap, past a
bulletin's 30 s and across a loop wrap. tools/make_live_expected.py writes it.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest

from custom_components.static_radio.schedule import (
    APP_ORDER,
    BULLETIN_CAP_MS,
    GAIN_MAX_DB,
    GAIN_MIN_DB,
    GAP_MS,
    WRONG_DAY_MS,
    Schedule,
    ScheduleError,
    live,
    parse_epoch_ms,
    parse_schedule,
)

FIXTURES = Path(__file__).parent / "fixtures"
DAY = "2026-11-11"
RAW: dict[str, Any] = json.loads((FIXTURES / f"schedule-wear.{DAY}.json").read_text("utf-8"))
EXPECTED: list[dict[str, Any]] = json.loads(
    (FIXTURES / f"live-expected.{DAY}.json").read_text("utf-8")
)
SCHEMA = json.loads((FIXTURES / "schedule-wear.v8.schema.json").read_text("utf-8"))


@pytest.fixture(scope="module")
def schedule() -> Schedule:
    return parse_schedule(RAW)


def test_fixture_matches_the_published_schema() -> None:
    jsonschema.validate(RAW, SCHEMA)


def test_stations_come_from_the_file_in_the_apps_order(schedule: Schedule) -> None:
    assert [s.station_id for s in schedule.stations] == list(APP_ORDER)
    assert {s.station_id for s in schedule.stations} == {
        c["id"] for c in RAW["categories"].values()
    }


def test_a_station_the_app_order_does_not_name_goes_last_by_sort_index() -> None:
    raw = copy.deepcopy(RAW)
    for new_id, sort_index in (("later_01", 11), ("new_01", 10)):
        raw["categories"][new_id] = {
            **raw["categories"]["news_01"],
            "id": new_id,
            "sort_index": sort_index,
        }
    ids = [s.station_id for s in parse_schedule(raw).stations]
    assert ids == [*APP_ORDER, "new_01", "later_01"]


def test_every_station_is_checked_at_five_or_more_instants(schedule: Schedule) -> None:
    for station in schedule.stations:
        cases = [row for row in EXPECTED if row["station"] == station.station_id]
        assert len(cases) >= 5, station.station_id
        names = {row["case"] for row in cases}
        assert {"before the epoch", "inside the first 1.5 s gap", "at the loop wrap"} <= names
    assert any(row["case"] == "past 30 s of a bulletin" for row in EXPECTED)


@pytest.mark.parametrize("row", EXPECTED, ids=lambda r: f"{r['station']}: {r['case']}")
def test_live_matches_the_reference_and_the_guide(schedule: Schedule, row: dict[str, Any]) -> None:
    station = schedule.station(row["station"])
    assert station is not None
    got = live(schedule, station, row["t"])
    assert got is not None

    # The guide's liveNow(), to the millisecond.
    js = row["js"]
    assert got.episode.episode_id == js["episodeId"]
    assert got.episode.audio_url == js["audioUrl"]
    assert got.offset_ms == js["offsetMs"]
    assert got.in_gap == js["inGap"]
    assert got.audio_ms == js["audioMs"]
    assert got.slot_start_ms == js["startedAtMs"]
    assert got.next_at_ms == js["nextAtMs"]

    # The reference player, which prints whole seconds.
    perl = row["perl"]
    assert got.episode.audio_url == perl["audioUrl"]
    assert got.offset_ms // 1000 == perl["offsetS"]
    assert int(got.episode.is_bulletin) == perl["bulletin"]


def test_a_bulletin_stops_at_thirty_seconds_even_if_its_file_is_longer() -> None:
    raw = _tiny(
        [{"durationInSeconds": 45, "isBulletin": True}, {"durationInSeconds": 60}],
        loop=105,
    )
    sched = parse_schedule(raw)
    station = sched.stations[0]
    at = live(sched, station, sched.epoch_ms + 31_000)
    assert at is not None
    assert at.audio_ms == BULLETIN_CAP_MS
    assert at.in_gap  # past the cap: silence, though the slot runs to 46.5 s
    assert at.slot_ms == 45_000 + GAP_MS


def test_episodes_with_no_duration_are_left_out_before_the_arithmetic() -> None:
    raw = _tiny(
        [{"durationInSeconds": 10}, {"durationInSeconds": 0}, {"durationInSeconds": 20}],
        loop=30,
    )
    sched = parse_schedule(raw)
    station = sched.stations[0]
    assert len(station.episodes) == 2
    # Two gaps in the loop, not three: the third slot starts at 10 s + 1.5 s.
    at = live(sched, station, sched.epoch_ms + 11_500)
    assert at is not None
    assert at.slot_index == 1
    assert at.offset_ms == 0
    assert station.loop_ms + station.pad_ms == 33_000


def test_start_offset_seconds_is_ignored() -> None:
    eps = [
        {"durationInSeconds": 10, "startOffsetSeconds": 0},
        {"durationInSeconds": 10, "startOffsetSeconds": 10},
        {"durationInSeconds": 10, "startOffsetSeconds": 20},
    ]
    sched = parse_schedule(_tiny(eps, loop=30))
    # startOffsetSeconds says the third episode starts at 20 s. With the two
    # gaps before it, it starts at 23 s, so 22 s is still the second slot.
    at = live(sched, sched.stations[0], sched.epoch_ms + 22_000)
    assert at is not None
    assert at.slot_index == 1
    assert at.in_gap


def test_position_is_never_negative_before_the_epoch(schedule: Schedule) -> None:
    for station in schedule.stations:
        at = live(schedule, station, schedule.epoch_ms - 1)
        assert at is not None
        assert at.slot_index == len(station.episodes) - 1
        assert at.offset_ms == at.slot_ms - 1


def test_inactive_and_empty_stations_are_left_off_the_dial() -> None:
    raw = _tiny([{"durationInSeconds": 10}], loop=10)
    raw["categories"]["off_01"] = {
        **raw["categories"]["one_01"],
        "id": "off_01",
        "is_active": False,
    }
    raw["categories"]["empty_01"] = {
        **raw["categories"]["one_01"],
        "id": "empty_01",
        "episodes": [],
    }
    assert [s.station_id for s in parse_schedule(raw).stations] == ["one_01"]


def test_a_schedule_with_nothing_playable_is_refused() -> None:
    raw = _tiny([{"durationInSeconds": 0}], loop=10)
    with pytest.raises(ScheduleError):
        parse_schedule(raw)


def test_unknown_fields_are_ignored() -> None:
    raw = _tiny([{"durationInSeconds": 10, "somethingNew": {"a": 1}}], loop=10)
    raw["a_new_top_level_field"] = True
    raw["categories"]["one_01"]["a_new_station_field"] = [1, 2]
    assert parse_schedule(raw).stations[0].episodes[0].duration_ms == 10_000


def test_another_schema_version_still_parses() -> None:
    raw = _tiny([{"durationInSeconds": 10}], loop=10)
    raw["schema_version"] = 9
    assert parse_schedule(raw).schema_version == 9


def _two_stations() -> dict[str, Any]:
    """Station one_01 with three episodes, and two_01 with one, to break piece by piece."""
    raw = _tiny(
        [{"durationInSeconds": 10}, {"durationInSeconds": 20}, {"durationInSeconds": 30}],
        loop=60,
    )
    raw["categories"]["two_01"] = {
        **copy.deepcopy(raw["categories"]["one_01"]),
        "id": "two_01",
        "sort_index": 1,
        "loop_duration_seconds": 10,
        "episodes": [{"episodeId": "t0", "audioUrl": "https://example.com/t.mp3",
                      "durationInSeconds": 10}],
    }  # fmt: skip
    return raw


def _break(raw: dict[str, Any], path: tuple[str | int, ...], value: object) -> dict[str, Any]:
    broken = copy.deepcopy(raw)
    where: Any = broken
    for key in path[:-1]:
        where = where[key]
    where[path[-1]] = value
    return broken


ONE = ("categories", "one_01")


@pytest.mark.parametrize(
    ("path", "value", "episodes_left"),
    [
        ((*ONE, "episodes", 1), None, ["e0", "e2"]),
        ((*ONE, "episodes", 1), "x", ["e0", "e2"]),
        ((*ONE, "episodes", 1, "durationInSeconds"), "abc", ["e0", "e2"]),
        ((*ONE, "episodes", 1, "durationInSeconds"), [20], ["e0", "e2"]),
        ((*ONE, "episodes", 1, "durationInSeconds"), "20", ["e0", "e1", "e2"]),
        ((*ONE, "episodes", 1, "gainDb"), "loud", ["e0", "e1", "e2"]),
        ((*ONE, "episodes", 1, "gainDb"), [1], ["e0", "e1", "e2"]),
        ((*ONE, "sort_index"), "abc", ["e0", "e1", "e2"]),
        ((*ONE, "loop_duration_seconds"), "abc", None),
        ((*ONE, "episodes"), {"e0": {}}, None),
        (ONE, None, None),
        (ONE, "x", None),
    ],
)
def test_one_odd_field_costs_only_its_own_piece(
    path: tuple[str | int, ...], value: object, episodes_left: list[str] | None
) -> None:
    sched = parse_schedule(_break(_two_stations(), path, value))
    one = sched.station("one_01")
    if episodes_left is None:
        assert one is None
    else:
        assert one is not None
        assert [e.episode_id for e in one.episodes] == episodes_left
    two = sched.station("two_01")
    assert two is not None
    assert [e.episode_id for e in two.episodes] == ["t0"]


def test_categories_that_are_not_an_object_leave_nothing_playable() -> None:
    with pytest.raises(ScheduleError):
        parse_schedule(_break(_two_stations(), ("categories",), [1, 2]))


@pytest.mark.parametrize(
    ("gain", "applied"),
    [
        (-6.5, -6.5),
        (12.0, 12.0),
        (40, GAIN_MAX_DB),
        (-100, GAIN_MIN_DB),
        (float("inf"), 0.0),  # json.loads reads 1e400 as this
        (float("-inf"), 0.0),
        (float("nan"), 0.0),
        ("-3", -3.0),
        (None, 0.0),
    ],
)
def test_the_gain_is_a_finite_number_held_to_statics_range(gain: object, applied: float) -> None:
    sched = parse_schedule(_tiny([{"durationInSeconds": 10, "gainDb": gain}], loop=10))
    assert sched.stations[0].episodes[0].gain_db == applied


def test_a_gain_too_large_for_a_float_is_ignored() -> None:
    raw = json.loads(json.dumps(_tiny([{"durationInSeconds": 10, "gainDb": 1.0}], loop=10))
                     .replace('"gainDb": 1.0', '"gainDb": 1e400'))  # fmt: skip
    assert parse_schedule(raw).stations[0].episodes[0].gain_db == 0.0


def test_another_days_schedule_is_not_current(schedule: Schedule) -> None:
    assert schedule.is_current_day(schedule.epoch_ms - 12 * 3600 * 1000)
    assert schedule.is_current_day(schedule.epoch_ms + WRONG_DAY_MS - 1)
    assert not schedule.is_current_day(schedule.epoch_ms + WRONG_DAY_MS)
    assert not schedule.is_current_day(schedule.epoch_ms - WRONG_DAY_MS)


def test_the_epoch_is_read_with_its_offset() -> None:
    assert parse_epoch_ms("2026-11-12T06:00:00+00:00") == 1_794_463_200_000
    assert parse_epoch_ms("2026-11-12T00:00:00-06:00") == 1_794_463_200_000
    assert parse_epoch_ms("2026-11-12T06:00:00") == 1_794_463_200_000
    assert parse_epoch_ms("2026-11-12T06:00:00.123+00:00") == 1_794_463_200_123
    with pytest.raises(ScheduleError):
        parse_epoch_ms("tomorrow")


def test_support_link_is_absent_when_the_show_has_none() -> None:
    eps: list[dict[str, Any]] = [
        {"durationInSeconds": 10, "supportUrl": "https://example.com/support"},
        {"durationInSeconds": 10},
    ]
    first, second = parse_schedule(_tiny(eps, loop=20)).stations[0].episodes
    assert first.support_url == "https://example.com/support"
    assert second.support_url is None


def _tiny(episodes: list[dict[str, Any]], loop: int) -> dict[str, Any]:
    """A one-station schedule small enough to check by hand."""
    return {
        "schema_version": 8,
        "daily_epoch_utc": "2026-11-12T06:00:00+00:00",
        "generated_at_utc": "2026-11-11T13:00:00+00:00",
        "categories": {
            "one_01": {
                "id": "one_01",
                "display_name": "One",
                "u_tag": "ONE",
                "is_active": True,
                "sort_index": 0,
                "loop_duration_seconds": loop,
                "episodes": [
                    {
                        "episodeId": f"e{i}",
                        "audioUrl": f"https://example.com/{i}.mp3",
                        "isBulletin": False,
                        **e,
                    }
                    for i, e in enumerate(episodes)
                ],
            }
        },
    }
