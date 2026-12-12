"""api.py keeps Static's request rules: which URLs, how often, which headers.

No network: each test hands the client a fake GET and a clock it controls.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from custom_components.static_radio.api import (
    COUNTS_MIN_INTERVAL_S,
    COUNTS_STALE_S,
    COUNTS_URL,
    NO_COPY_RETRY_S,
    SCHEDULE_MIN_INTERVAL_S,
    SCHEDULE_URL,
    CountsClient,
    Response,
    ScheduleClient,
    UnreachedError,
    log_request,
    request_headers,
    user_agent,
)
from custom_components.static_radio.schedule import parse_schedule

FIXTURE = Path(__file__).resolve().parent / "fixtures/schedule-wear.2026-11-11.json"
SCHEDULE = {"schema_version": 8, "categories": {}}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeHost:
    """Records every request and answers from a queue."""

    def __init__(self, *answers: Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[tuple[str, dict[str, str]]] = []

    async def fetch(self, url: str, headers: Mapping[str, str]) -> Response:
        self.requests.append((url, dict(headers)))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _ok(body: Any, etag: str | None = None) -> Response:
    headers = {"etag": etag} if etag else {}
    return Response(200, headers, json.dumps(body).encode())


def test_user_agent_names_the_app_and_version() -> None:
    assert user_agent("0.1.0") == "HomeAssistant-Static/0.1.0"
    assert request_headers("0.1.0") == {
        "User-Agent": "HomeAssistant-Static/0.1.0",
        "Accept-Language": "en",
    }


def test_schedule_is_fetched_once_then_served_from_the_copy_for_15_minutes() -> None:
    clock, host = Clock(), FakeHost(_ok(SCHEDULE, '"abc"'))
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        assert await client.get() == SCHEDULE
        clock.now += SCHEDULE_MIN_INTERVAL_S - 1
        assert await client.get() == SCHEDULE

    asyncio.run(run())
    assert len(host.requests) == 1
    url, headers = host.requests[0]
    assert url == SCHEDULE_URL
    assert headers["User-Agent"] == "HomeAssistant-Static/0.1.0"
    assert headers["Accept-Language"] == "en"
    assert "If-None-Match" not in headers


def test_the_next_fetch_sends_the_etag_and_a_304_keeps_the_copy() -> None:
    clock = Clock()
    host = FakeHost(_ok(SCHEDULE, '"abc"'), Response(304, {}, b""))
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        await client.get()
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == SCHEDULE

    asyncio.run(run())
    assert len(host.requests) == 2
    assert host.requests[1][1]["If-None-Match"] == '"abc"'


def test_a_new_file_replaces_the_copy_and_its_etag() -> None:
    clock = Clock()
    newer = {"schema_version": 8, "categories": {"news_01": {}}}
    host = FakeHost(_ok(SCHEDULE, '"abc"'), _ok(newer, '"def"'), Response(304, {}, b""))
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        await client.get()
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == newer
        clock.now += SCHEDULE_MIN_INTERVAL_S
        await client.get()

    asyncio.run(run())
    assert host.requests[2][1]["If-None-Match"] == '"def"'


def test_a_failed_fetch_keeps_the_copy_and_still_waits_15_minutes() -> None:
    clock = Clock()
    host = FakeHost(
        _ok(SCHEDULE, '"abc"'),
        OSError("no route"),
        Response(503, {}, b""),
        Response(200, {}, b"not json"),
        Response(200, {}, b"[]"),
    )
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        await client.get()
        for _ in range(4):
            clock.now += SCHEDULE_MIN_INTERVAL_S
            assert await client.get() == SCHEDULE
            clock.now += 1
            assert await client.get() == SCHEDULE  # no retry inside the floor

    asyncio.run(run())
    assert len(host.requests) == 5


def _refuse_empty(raw: dict[str, Any]) -> None:
    if not raw.get("categories"):
        raise ValueError("no stations")


def test_a_file_the_caller_cannot_use_does_not_replace_the_copy() -> None:
    clock = Clock()
    good = {"schema_version": 8, "categories": {"news_01": {}}}
    host = FakeHost(_ok(good, '"good"'), _ok(SCHEDULE, '"bad"'), Response(304, {}, b""))
    client = ScheduleClient(host.fetch, "0.1.0", clock, check=_refuse_empty)

    async def run() -> None:
        assert await client.get() == good
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == good  # the unusable file was refused
        assert client.raw == good
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == good

    asyncio.run(run())
    # The refused file's ETag is never sent: a 304 for it would keep it forever.
    assert host.requests[2][1]["If-None-Match"] == '"good"'


def test_a_file_in_an_unexpected_shape_is_refused_by_the_real_parser() -> None:
    clock = Clock()
    good = json.loads(FIXTURE.read_text(encoding="utf-8"))
    wrong_shape = {"schema_version": 8, "daily_epoch_utc": "2026-11-11T08:00:00Z", "categories": []}
    host = FakeHost(_ok(good, '"good"'), _ok(wrong_shape, '"bad"'))
    client = ScheduleClient(host.fetch, "0.1.0", clock, check=parse_schedule)

    async def run() -> None:
        assert await client.get() == good
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == good

    asyncio.run(run())


def test_an_unusable_first_file_gives_none_and_is_asked_for_again() -> None:
    clock = Clock()
    good = {"schema_version": 8, "categories": {"news_01": {}}}
    host = FakeHost(_ok(SCHEDULE, '"bad"'), _ok(good, '"good"'))
    client = ScheduleClient(host.fetch, "0.1.0", clock, check=_refuse_empty)

    async def run() -> None:
        assert await client.get() is None
        clock.now += SCHEDULE_MIN_INTERVAL_S
        assert await client.get() == good

    asyncio.run(run())
    assert "If-None-Match" not in host.requests[1][1]


def test_no_copy_yet_and_a_failure_gives_none() -> None:
    client = ScheduleClient(FakeHost(OSError("down")).fetch, "0.1.0", Clock())
    assert asyncio.run(client.get()) is None
    assert client.raw is None


def test_with_no_copy_yet_a_request_that_never_reached_static_is_tried_again_soon() -> None:
    clock = Clock()
    host = FakeHost(UnreachedError("no route"), Response(503, {}, b""), _ok(SCHEDULE, '"abc"'))
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        assert await client.get() is None
        clock.now += NO_COPY_RETRY_S - 1
        assert await client.get() is None
        assert len(host.requests) == 1  # not inside the minute
        clock.now += 1
        assert await client.get() is None  # the 503: Static answered
        # Anything Static answered, an error included, waits the full floor.
        clock.now += SCHEDULE_MIN_INTERVAL_S - 1
        assert await client.get() is None
        assert len(host.requests) == 2
        clock.now += 1
        assert await client.get() == SCHEDULE

    asyncio.run(run())
    assert len(host.requests) == 3
    assert NO_COPY_RETRY_S < SCHEDULE_MIN_INTERVAL_S


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),  # a request that timed out may well have reached Static
        ConnectionResetError("reset by peer"),  # so may one cut after it was sent
    ],
)
def test_with_no_copy_yet_a_failure_that_may_have_reached_static_waits_the_full_floor(
    error: Exception,
) -> None:
    clock = Clock()
    host = FakeHost(error, _ok(SCHEDULE, '"abc"'))
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        assert await client.get() is None
        clock.now += SCHEDULE_MIN_INTERVAL_S - 1
        assert await client.get() is None
        assert len(host.requests) == 1
        clock.now += 1
        assert await client.get() == SCHEDULE

    asyncio.run(run())


def test_with_no_copy_yet_a_file_that_cannot_be_used_waits_the_full_floor() -> None:
    # The same file would come back: asking every minute would only fetch it again.
    clock = Clock()
    unusable = {"schema_version": 8, "categories": {"news_01": "not a station"}}
    host = FakeHost(_ok(unusable, '"x"'), _ok(SCHEDULE, '"abc"'))

    def check(raw: dict[str, Any]) -> None:
        if raw == unusable:
            raise ValueError("nothing playable")

    client = ScheduleClient(host.fetch, "0.1.0", clock, check=check)

    async def run() -> None:
        assert await client.get() is None
        clock.now += SCHEDULE_MIN_INTERVAL_S - 1
        assert await client.get() is None
        assert len(host.requests) == 1
        clock.now += 1
        assert await client.get() == SCHEDULE

    asyncio.run(run())
    assert len(host.requests) == 2


def test_the_version_of_a_file_that_cannot_be_used_is_still_seen() -> None:
    clock = Clock()
    good = {"schema_version": 8, "categories": {"news_01": {}}}
    host = FakeHost(
        _ok(good, '"good"'),
        _ok({"schema_version": 9, "categories": []}, '"v9"'),
        _ok({"categories": []}),
    )
    client = ScheduleClient(host.fetch, "0.1.0", clock, check=_refuse_empty)

    async def run() -> list[int | None]:
        seen = [client.seen_version]
        await client.get()
        seen.append(client.seen_version)
        for _ in range(2):
            clock.now += SCHEDULE_MIN_INTERVAL_S
            assert await client.get() == good
            seen.append(client.seen_version)
        return seen

    assert asyncio.run(run()) == [None, 8, 9, 0]


def test_a_failure_is_logged_with_its_reason_once_then_quietly_until_it_recovers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = Clock()
    host = FakeHost(
        _ok(SCHEDULE, '"abc"'),
        TimeoutError(),  # aiohttp's total timeout: an empty message
        Response(503, {}, b""),
        Response(304, {}, b""),
    )
    client = ScheduleClient(host.fetch, "0.1.0", clock)
    caplog.set_level(logging.DEBUG, logger="custom_components.static_radio.api")

    async def run() -> None:
        await client.get()
        for _ in range(3):
            clock.now += SCHEDULE_MIN_INTERVAL_S
            await client.get()

    asyncio.run(run())
    logged = [(r.levelno, r.getMessage()) for r in caplog.records if r.name.endswith(".api")]
    assert logged == [
        (logging.WARNING, "schedule: fetch failed: TimeoutError"),
        (logging.DEBUG, "schedule: HTTP 503"),
        (logging.INFO, "schedule: fetched again"),
    ]


def test_at_most_four_schedule_requests_in_an_hour() -> None:
    clock = Clock()
    host = FakeHost(_ok(SCHEDULE, '"abc"'), *[Response(304, {}, b"") for _ in range(10)])
    client = ScheduleClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        for _ in range(3600):  # asked every second for an hour
            await client.get()
            clock.now += 1

    asyncio.run(run())
    assert len(host.requests) == 4
    assert {url for url, _ in host.requests} == {SCHEDULE_URL}


def test_two_callers_at_once_make_one_request() -> None:
    host = FakeHost(_ok(SCHEDULE, '"abc"'))
    client = ScheduleClient(host.fetch, "0.1.0", Clock())

    async def run() -> None:
        await asyncio.gather(client.get(), client.get(), client.get())

    asyncio.run(run())
    assert len(host.requests) == 1


def test_counts_are_fetched_at_most_once_a_minute() -> None:
    clock = Clock()
    host = FakeHost(
        _ok({"counts": {"news_01": 3, "work_01": None}}),
        _ok({"counts": {"news_01": 4, "work_01": 1}}),
        *[_ok({"counts": {}}) for _ in range(70)],
    )
    client = CountsClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        assert await client.get() == {"news_01": 3, "work_01": None}
        clock.now += COUNTS_MIN_INTERVAL_S - 1
        assert await client.get() == {"news_01": 3, "work_01": None}
        clock.now += 1
        assert await client.get() == {"news_01": 4, "work_01": 1}
        for _ in range(3600 - 61):  # asked every second for the rest of the hour
            clock.now += 1
            await client.get()

    asyncio.run(run())
    assert len(host.requests) <= 60
    assert {url for url, _ in host.requests} == {COUNTS_URL}
    assert all(h["User-Agent"] == "HomeAssistant-Static/0.1.0" for _, h in host.requests)


def test_counts_never_fail_the_caller_while_the_last_ones_are_recent() -> None:
    clock = Clock()
    host = FakeHost(
        _ok({"counts": {"news_01": 3}}),
        OSError("down"),
        Response(500, {}, b""),
        Response(200, {}, b"<html>"),
    )
    client = CountsClient(host.fetch, "0.1.0", clock)

    async def run() -> None:
        await client.get()
        for _ in range(3):
            clock.now += COUNTS_MIN_INTERVAL_S
            assert await client.get() == {"news_01": 3}

    asyncio.run(run())


def test_counts_that_have_gone_stale_are_not_given_as_current() -> None:
    clock = Clock()
    host = FakeHost(
        _ok({"counts": {"news_01": 3}}),
        *[OSError("down") for _ in range(COUNTS_STALE_S // COUNTS_MIN_INTERVAL_S)],
        _ok({"counts": {"news_01": 5}}),
    )
    client = CountsClient(host.fetch, "0.1.0", clock)

    async def run() -> list[dict[str, int | None] | None]:
        seen = [await client.get()]
        for _ in range(COUNTS_STALE_S // COUNTS_MIN_INTERVAL_S + 1):
            clock.now += COUNTS_MIN_INTERVAL_S
            seen.append(await client.get())
        return seen

    seen = asyncio.run(run())
    assert seen[0] == {"news_01": 3}
    assert seen[-3] == {"news_01": 3}  # four minutes on: still the last numbers
    assert seen[-2] is None  # five minutes without an answer: none to show
    assert seen[-1] == {"news_01": 5}  # Static answers again


def test_no_counts_yet_and_a_failure_gives_none() -> None:
    client = CountsClient(FakeHost(OSError("down")).fetch, "0.1.0", Clock())
    assert asyncio.run(client.get()) is None


def test_header_lookup_ignores_case() -> None:
    assert Response(200, {"ETag": '"x"'}, b"").header("etag") == '"x"'
    assert Response(200, {}, b"").header("etag") is None


def test_each_request_is_logged_by_host_and_path_never_its_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.static_radio.requests")
    log_request(
        "https://93.184.216.34/p/one.mp3?sig=secret",
        {"Host": "shows.example", **request_headers("1.2.3")},
    )
    assert caplog.messages == [
        "GET https://shows.example/p/one.mp3 User-Agent=HomeAssistant-Static/1.2.3"
    ]


def test_the_request_log_is_silent_unless_switched_on(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.static_radio.requests")
    log_request("https://staticradio.app/schedule-wear.json", request_headers("1.2.3"))
    assert caplog.messages == []
