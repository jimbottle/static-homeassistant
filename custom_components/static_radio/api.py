"""The two things this integration asks Static for: the schedule and the counts.

Static's developer guide (https://staticradio.app/developers) sets the terms,
and this file is where they are kept:

- Only the public interface: schedule-wear.json and /api/counts, with GET.
  The only other addresses at Static that are ever asked for are the
  bulletins' audio files the schedule lists, which episode.py plays like any
  other episode.
- The schedule at most every 15 minutes, with If-None-Match, so an unchanged
  file comes back as a small 304. The counts at most once a minute.
- A User-Agent that names the app and its version on every request. Python's
  default one gets a 403 from the schedule's host.

It does no I/O of its own and imports nothing from Home Assistant: the caller
passes in a function that performs one GET, so the rules can be tested without
a network. It hands back the decoded JSON; schedule.py turns that into a
timeline. The caller can also pass a check, so a file that decodes but cannot
be played never replaces a copy that can.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)
# Every request this integration makes, one line each at debug level, so an
# hour of them can be checked against Static's rules. Switch it on with
# logger.set_level: custom_components.static_radio.requests: debug
_REQUESTS = logging.getLogger(__name__.rpartition(".")[0] + ".requests")

SCHEDULE_URL = "https://data.staticradio.app/schedule-wear.json"
COUNTS_URL = "https://staticradio.app/api/counts"

SCHEDULE_MIN_INTERVAL_S = 15 * 60  # the guide's floor, and Schedule.pm's REFRESH_SECONDS
# With no copy in hand, a request that never reached Static (no network yet,
# no DNS) is tried again after this. Anything Static answered, an error
# included, and anything that failed once the request was on its way, waits
# the full SCHEDULE_MIN_INTERVAL_S.
NO_COPY_RETRY_S = 60
COUNTS_MIN_INTERVAL_S = 60
# Counts this old are no longer shown: a number from Static's last answer is
# not a live count once Static has stopped answering.
COUNTS_STALE_S = 5 * 60

HTTP_OK = 200
HTTP_NOT_MODIFIED = 304


@dataclass(frozen=True, slots=True)
class Response:
    """What came back from one GET."""

    status: int
    headers: Mapping[str, str]
    body: bytes  # already decompressed

    def header(self, name: str) -> str | None:
        """A header's value, whatever case the server sent its name in."""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


class UnreachedError(OSError):
    """A GET that failed before a request was sent: no route, no name, no connection.

    A fetch raises it for those failures only. A connection that was made and
    then reset may have carried the request, so that is any other error.
    """


# Performs one GET of a URL with the given headers. It must follow redirects
# and must not add, drop or rewrite the headers it is given. It raises
# UnreachedError when no connection could be made, and anything else for a
# failure after that.
Fetch = Callable[[str, Mapping[str, str]], Awaitable[Response]]


def user_agent(version: str) -> str:
    """The User-Agent every request to Static and to a show's host carries."""
    return f"HomeAssistant-Static/{version}"


def log_request(url: object, headers: Mapping[str, str]) -> None:
    """One line for a request about to go out: never its query, which can carry a signature."""
    if not _REQUESTS.isEnabledFor(logging.DEBUG):
        return
    parts = urlsplit(str(url))
    _REQUESTS.debug(
        "GET %s://%s%s User-Agent=%s",
        parts.scheme,
        headers.get("Host") or parts.netloc,
        parts.path,
        headers.get("User-Agent", "-"),
    )


def request_headers(version: str) -> dict[str, str]:
    """The headers every outbound request carries.

    Accept-Language is set because at least one large podcast host answers a
    wildcard value with a 404.
    """
    return {"User-Agent": user_agent(version), "Accept-Language": "en"}


# Looks over a newly fetched schedule and raises if it cannot be used.
Check = Callable[[dict[str, Any]], object]


def reason(err: BaseException) -> str:
    """Something to log for an error, even one whose message is empty, as a timeout's is."""
    return str(err) or type(err).__name__


class _Trouble:
    """Logs the first of a run of failures as a warning, the rest at debug, and the recovery."""

    def __init__(self, what: str) -> None:
        self._what = what
        self._failing = False

    def failed(self, message: str, *args: object) -> None:
        level = logging.DEBUG if self._failing else logging.WARNING
        self._failing = True
        _LOGGER.log(level, "%s: " + message, self._what, *args)

    def succeeded(self) -> None:
        if self._failing:
            self._failing = False
            _LOGGER.info("%s: fetched again", self._what)


class ScheduleClient:
    """Keeps one copy of the schedule and asks for a new one politely."""

    def __init__(
        self,
        fetch: Fetch,
        version: str,
        clock: Callable[[], float] = time.monotonic,
        check: Check | None = None,
    ) -> None:
        self._fetch = fetch
        self._headers = request_headers(version)
        self._clock = clock
        self._check = check
        self._lock = asyncio.Lock()
        self._asked_at: float | None = None
        self._etag: str | None = None
        self._raw: dict[str, Any] | None = None
        self._unreached = False  # the last request failed before reaching Static
        self._trouble = _Trouble("schedule")
        # The schema_version of the last file Static sent, whether or not it
        # could be used (0 when it names none), and None before any file has
        # come. A format change is noticed even when it leaves the file unreadable.
        self.seen_version: int | None = None

    @property
    def raw(self) -> dict[str, Any] | None:
        """The copy in hand, without asking."""
        return self._raw

    async def get(self) -> dict[str, Any] | None:
        """The decoded schedule, fetched only if 15 minutes have passed.

        The floor counts from the last attempt, successful or not, so a host
        that is failing is not asked more often than one that is well. The one
        exception is a start before the network is up: with no copy in hand, a
        request that never reached Static is tried again after NO_COPY_RETRY_S.
        When a fetch fails the copy in hand is kept, and None is returned only
        if there has never been one.

        A new file that the check refuses is treated as a failed fetch. Its
        ETag is not kept either: sending it back would earn a 304, and the
        unusable file would then stand in for the day's schedule until Static
        published another.
        """
        async with self._lock:
            now = self._clock()
            soon = self._raw is None and self._unreached
            floor = NO_COPY_RETRY_S if soon else SCHEDULE_MIN_INTERVAL_S
            if self._asked_at is not None and now - self._asked_at < floor:
                return self._raw
            self._asked_at = now

            headers = dict(self._headers)
            if self._etag and self._raw is not None:
                headers["If-None-Match"] = self._etag
            try:
                response = await self._fetch(SCHEDULE_URL, headers)
            except Exception as err:
                # A connection that was never made did not reach Static. A
                # timeout or a reset connection may have, so each waits the
                # full floor.
                self._unreached = isinstance(err, UnreachedError)
                self._trouble.failed("fetch failed: %s", reason(err))
                return self._raw
            self._unreached = False

            if response.status == HTTP_NOT_MODIFIED and self._raw is not None:
                self._trouble.succeeded()
                return self._raw
            fresh = self._decode(response)
            if fresh is None:
                return self._raw
            version = fresh.get("schema_version")
            self.seen_version = version if isinstance(version, int) else 0
            if self._check is not None:
                try:
                    self._check(fresh)
                except Exception as err:
                    # Any error at all: a file in a shape nobody expected is
                    # as unusable as one that is merely empty.
                    self._trouble.failed("cannot be used, keeping the last one: %r", err)
                    return self._raw
            self._trouble.succeeded()
            self._raw = fresh
            self._etag = response.header("ETag")
            return self._raw

    def _decode(self, response: Response) -> dict[str, Any] | None:
        """The new schedule in a response, or None to keep the copy in hand."""
        if response.status != HTTP_OK:
            self._trouble.failed("HTTP %d", response.status)
            return None
        try:
            fresh = json.loads(response.body)
        except ValueError as err:
            self._trouble.failed("could not read it: %s", err)
            return None
        if not isinstance(fresh, dict):
            self._trouble.failed("not a JSON object")
            return None
        return fresh


class CountsClient:
    """Listeners per station, asked for at most once a minute."""

    def __init__(
        self, fetch: Fetch, version: str, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._fetch = fetch
        self._headers = request_headers(version)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._asked_at: float | None = None
        self._answered_at: float | None = None
        self._counts: dict[str, int | None] = {}

    async def get(self) -> dict[str, int | None] | None:
        """Listeners by station id; None where Static does not know.

        Call this only while something is displaying the numbers. A failed
        fetch keeps the last ones for up to COUNTS_STALE_S, and after that
        the whole answer is None: there are no current numbers to show.
        """
        async with self._lock:
            now = self._clock()
            if self._asked_at is None or now - self._asked_at >= COUNTS_MIN_INTERVAL_S:
                self._asked_at = now
                await self._ask(now)
            if self._answered_at is None or now - self._answered_at >= COUNTS_STALE_S:
                return None
            return dict(self._counts)

    async def _ask(self, now: float) -> None:
        try:
            response = await self._fetch(COUNTS_URL, dict(self._headers))
            if response.status != HTTP_OK:
                _LOGGER.debug("counts: HTTP %d", response.status)
                return
            counts = json.loads(response.body).get("counts")
        except Exception as err:
            _LOGGER.debug("counts: fetch failed: %s", reason(err))
            return
        if not isinstance(counts, dict):
            _LOGGER.debug("counts: no counts in the answer")
            return
        self._counts = {
            str(station): value if isinstance(value, int) else None
            for station, value in counts.items()
        }
        self._answered_at = now
