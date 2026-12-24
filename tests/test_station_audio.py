"""station_audio.py with real ffmpeg and generated tones: never an episode.

Each test builds a two-episode station out of tones made on the spot, tunes
in, and checks the samples that come out: how many, and what is in them.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import http.server
import itertools
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from array import array
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from custom_components.static_radio import station_audio
from custom_components.static_radio.schedule import (
    GAP_MS,
    WRONG_DAY_MS,
    Episode,
    Schedule,
    Station,
)
from custom_components.static_radio.segments import OPENING_MS
from custom_components.static_radio.station_audio import (
    BYTES_PER_MS,
    MAX_AHEAD_MS,
    MAX_RETRIES,
    NO_SCHEDULE_MS,
    PIECE_MS,
    SAMPLE_RATE,
    EpisodeFailedError,
    EpisodeUnplayableError,
    Listen,
    Source,
    station_pcm,
)

FFMPEG = shutil.which("ffmpeg")
if FFMPEG is None and os.environ.get("CI"):
    raise RuntimeError("these tests need ffmpeg, and CI is meant to have it")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")

NOW_MS = 1_800_000_000_000
LEAD_MS = 1300


def tone(hz: int, ms: int) -> bytes:
    """An MP3 of a sine tone, made in memory."""
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate=44100:duration={ms / 1000}",
        "-b:a", "64k", "-f", "mp3", "pipe:1",
    ]  # fmt: skip
    return subprocess.run(  # noqa: S603
        command, capture_output=True, check=True, stdin=subprocess.DEVNULL, timeout=120
    ).stdout


def steps(ms: int) -> bytes:
    """An MP3 whose pitch is 300 Hz in its first second and 100 Hz higher each second after.

    Where in the file a stretch of the stream comes from can be heard in it.
    """
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"aevalsrc=sin(2*PI*(300+100*floor(t))*t):s=44100:d={ms / 1000}",
        "-b:a", "64k", "-f", "mp3", "pipe:1",
    ]  # fmt: skip
    return subprocess.run(  # noqa: S603
        command, capture_output=True, check=True, stdin=subprocess.DEVNULL, timeout=120
    ).stdout


def step_hz(second: int) -> int:
    """The pitch of steps() in that second of the file."""
    return 300 + 100 * second


def episode(name: str, duration_ms: int, *, bulletin: bool = False) -> Episode:
    return Episode(
        episode_id=name,
        audio_url=f"https://shows.example/{name}.mp3",
        duration_ms=duration_ms,
        title=name,
        feed_title="A Show",
        episode_url="",
        feed_url="",
        image_url="",
        gain_db=0.0,
        is_bulletin=bulletin,
        support_url=None,
        placement_id=None,
    )


def schedule_of(*episodes: Episode, first_starts_ms: int) -> Schedule:
    station = Station(
        station_id="test_01",
        display_name="Test",
        u_tag="TEST",
        sort_index=0,
        loop_ms=sum(e.duration_ms for e in episodes),
        episodes=episodes,
    )
    return Schedule(
        schema_version=8, epoch_ms=first_starts_ms, generated_at_utc="", stations=(station,)
    )


def heard_first_ms(into_ms: int) -> int:
    """The epoch that puts the stream's first episode sample into_ms into episode one."""
    return NOW_MS + LEAD_MS + OPENING_MS - into_ms


class Host:
    """A show's host, serving tones from memory and counting what it is asked for."""

    def __init__(
        self, files: dict[str, bytes], *, fail: bool = False, slow_s: float = 0, cut_ms: int = 0
    ) -> None:
        self.files = files
        self.fail = fail
        self.slow_s = slow_s
        self.cut_ms = cut_ms  # end each download with an error after this much audio
        self.asked: list[tuple[str, int]] = []
        self.paths: dict[str, str] = {}  # episodes ffmpeg is to fetch itself
        self.downloading = 0  # downloads open right now

    async def open(self, ep: Episode, start_ms: int) -> Source:
        self.asked.append((ep.episode_id, start_ms))
        if self.slow_s:
            await asyncio.sleep(self.slow_s)
        if self.fail:
            raise EpisodeFailedError("503 from the host")
        if ep.episode_id in self.paths:
            return Source(url=self.paths[ep.episode_id], seek_ms=start_ms)
        return Source(chunks=self._chunks(ep, start_ms))

    async def _chunks(self, ep: Episode, start_ms: int) -> AsyncIterator[bytes]:
        self.downloading += 1
        try:
            data = self.files[ep.episode_id]
            # A constant-bitrate tone: a time is the same share of the bytes.
            made_ms = len(data) * 8 // 64
            at = len(data) * min(start_ms, made_ms) // max(made_ms, 1)
            end = min(len(data), at + self.cut_ms * 64 // 8) if self.cut_ms else len(data)
            for i in range(at, end, 4096):
                yield data[i : min(i + 4096, end)]
            if end < len(data):
                raise EpisodeFailedError("the host closed the connection early")
        finally:
            self.downloading -= 1


def collect(listen: Listen, ms: int) -> bytes:
    """The first ms of a listen's stream."""

    async def run() -> bytes:
        out = bytearray()
        stream = station_pcm(listen)
        try:
            async for chunk in stream:
                out += chunk
                if len(out) >= ms * BYTES_PER_MS:
                    break
        finally:
            await stream.aclose()
        return bytes(out[: ms * BYTES_PER_MS])

    # A stream that stalls must fail its test, not hold the whole run up.
    return asyncio.run(asyncio.wait_for(run(), timeout=120))


def listen_to(
    schedule: Schedule | None, host: Host, *, clock: Callable[[], int] = lambda: NOW_MS
) -> Listen:
    return Listen(
        station_id="test_01",
        lead_ms=LEAD_MS,
        now_ms=clock,
        schedule=lambda: schedule,
        open_episode=host.open,
        ffmpeg=FFMPEG or "ffmpeg",
        pace_ms=clock,
    )


def part(pcm: bytes, from_ms: int, to_ms: int) -> array[int]:
    """The left channel of a stretch of the stream."""
    both = array("h", pcm[from_ms * BYTES_PER_MS : to_ms * BYTES_PER_MS])
    return both[::2]


def loudness(samples: array[int]) -> float:
    return max((abs(s) for s in samples), default=0) / 32768


def pitch(samples: array[int]) -> float:
    """The tone's frequency, from how often it crosses zero."""
    crossings = sum(1 for a, b in itertools.pairwise(samples) if (a < 0) != (b < 0))
    return crossings / 2 / (len(samples) / SAMPLE_RATE)


def test_the_stream_follows_the_timeline_sample_for_sample() -> None:
    host = Host({"one": tone(440, 4000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(1500)
    )
    # The opening, the 2.5 s left of episode one, its gap, episode two, its gap.
    total = OPENING_MS + 2500 + GAP_MS + 3000 + GAP_MS
    pcm = collect(listen_to(schedule, host), total)

    assert len(pcm) == total * BYTES_PER_MS
    assert host.asked[:2] == [("one", 1500), ("two", 0)]
    at = OPENING_MS
    assert loudness(part(pcm, 0, at)) == 0
    assert pitch(part(pcm, at + 300, at + 2300)) == pytest.approx(440, abs=5)
    assert loudness(part(pcm, at + 2500 + 100, at + 2500 + GAP_MS - 100)) < 0.01
    at += 2500 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 2700)) == pytest.approx(880, abs=5)
    assert loudness(part(pcm, at + 3000 + 100, at + 3000 + GAP_MS - 100)) < 0.01


def test_a_file_that_runs_long_is_cut_at_its_scheduled_end() -> None:
    host = Host({"one": tone(440, 6000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 2000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 2000 + GAP_MS + 2000)
    at = OPENING_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(440, abs=5)
    assert loudness(part(pcm, at + 2000 + 20, at + 2000 + GAP_MS - 20)) == 0
    at += 2000 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)


def test_a_file_that_ends_early_is_followed_by_silence_not_the_next_episode() -> None:
    host = Host({"one": tone(440, 1500), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 4000 + GAP_MS + 2000)
    at = OPENING_MS
    assert pitch(part(pcm, at + 200, at + 1300)) == pytest.approx(440, abs=8)
    assert loudness(part(pcm, at + 1800, at + 4000 + GAP_MS - 20)) < 0.01
    at += 4000 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)
    assert host.asked == [("one", 0), ("two", 0)]  # a short file is not a failure


def test_a_failing_host_is_tried_three_times_then_left_until_the_next_episode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)
    host = Host({}, fail=True)
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 4000 + GAP_MS)
    assert len(pcm) == (OPENING_MS + 4000 + GAP_MS) * BYTES_PER_MS
    assert loudness(part(pcm, 0, OPENING_MS + 4000 + GAP_MS)) == 0
    assert [name for name, _ in host.asked][: 1 + MAX_RETRIES] == ["one"] * (1 + MAX_RETRIES)
    assert [name for name, _ in host.asked].count("one") == 1 + MAX_RETRIES


def test_an_episode_its_host_serves_unplayably_is_asked_for_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Asking again would bring the same unplayable file, so the slot is left quiet."""
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)

    class Unplayable(Host):
        async def open(self, ep: Episode, start_ms: int) -> Source:
            self.asked.append((ep.episode_id, start_ms))
            raise EpisodeUnplayableError("its index is at the end and the host has no ranges")

    host = Unplayable({})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 4000 + GAP_MS)
    assert len(pcm) == (OPENING_MS + 4000 + GAP_MS) * BYTES_PER_MS
    assert [name for name, _ in host.asked].count("one") == 1


def test_a_host_that_keeps_cutting_a_long_download_is_followed_to_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each try plays on from the last, and one that got somewhere starts the count over."""
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)
    monkeypatch.setattr(station_audio, "PROGRESS_MS", 1000)
    host = Host({"one": steps(12000), "two": tone(880, 3000)}, cut_ms=2000)
    schedule = schedule_of(
        episode("one", 12000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 12000 + GAP_MS)
    asked = [start for name, start in host.asked if name == "one"]
    assert len(asked) > 1 + MAX_RETRIES
    assert asked[0] == 0
    # Each try starts where the last one stopped, never back at the beginning.
    assert all(a < b for a, b in itertools.pairwise(asked)), asked
    at = OPENING_MS  # the cuts are every 2 s: listen between them
    for second in (1, 3, 5, 7, 9, 11):
        heard = part(pcm, at + second * 1000 + 300, at + second * 1000 + 700)
        assert pitch(heard) == pytest.approx(step_hz(second), abs=8), second


def test_a_slow_host_costs_some_of_the_episode_and_none_of_the_timeline() -> None:
    """With a real clock: silence stands in, and the covered part is dropped."""
    host = Host({"one": steps(8000), "two": tone(880, 3000)}, slow_s=1.8)
    started = time.time()
    schedule = schedule_of(
        episode("one", 8000),
        episode("two", 3000),
        first_starts_ms=int(started * 1000) + LEAD_MS + OPENING_MS,
    )
    total = OPENING_MS + 8000 + GAP_MS + 1500
    pcm = collect(listen_to(schedule, host, clock=lambda: int(time.time() * 1000)), total)
    assert len(pcm) == total * BYTES_PER_MS
    at = OPENING_MS
    # The reader had 3.2 s in hand and silence starts once that falls under
    # 2 s, so about 0.6 s of the episode is covered before the host answers.
    assert loudness(part(pcm, at, at + 300)) == 0
    # After that, each second of the stream is the same second of the file:
    # the part the silence covered was dropped, not played late.
    for second in range(3, 8):
        heard = part(pcm, at + second * 1000 + 150, at + second * 1000 + 850)
        assert pitch(heard) == pytest.approx(step_hz(second), abs=8), second
    # And episode two still starts on its own millisecond.
    at += 8000 + GAP_MS
    assert loudness(part(pcm, at - 300, at - 20)) < 0.01
    assert pitch(part(pcm, at + 300, at + 1400)) == pytest.approx(880, abs=8)


def test_with_no_schedule_the_stream_stays_quiet_and_keeps_going() -> None:
    host = Host({})
    pcm = collect(listen_to(None, host, clock=lambda: int(time.time() * 1000)), OPENING_MS + 1000)
    assert loudness(part(pcm, 0, OPENING_MS + 1000)) == 0
    assert host.asked == []


def test_a_schedule_past_its_day_plays_on_until_the_next_one_arrives() -> None:
    host = Host({"one": tone(440, 4000), "two": tone(880, 3000)})
    loop_ms = 4000 + GAP_MS + 3000 + GAP_MS
    loops = WRONG_DAY_MS // loop_ms + 1  # whole loops, so the same moment of episode one
    schedule = schedule_of(
        episode("one", 4000),
        episode("two", 3000),
        first_starts_ms=heard_first_ms(1500) - loops * loop_ms,
    )
    assert not schedule.is_current_day(NOW_MS)
    pcm = collect(listen_to(schedule, host), OPENING_MS + 2000)

    assert host.asked[:1] == [("one", 1500)]
    assert pitch(part(pcm, OPENING_MS + 300, OPENING_MS + 1900)) == pytest.approx(440, abs=5)


def test_the_spoken_opening_is_sent_first_and_padded_to_the_least_opening() -> None:
    spoken = (array("h", [1000, 1000]) * (SAMPLE_RATE // 2)).tobytes()  # half a second
    host = Host({"one": tone(440, 4000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    listen = dataclasses.replace(listen_to(schedule, host), opening=spoken)
    pcm = collect(listen, OPENING_MS + 2000)
    assert pcm[: len(spoken)] == spoken
    assert loudness(part(pcm, 500, OPENING_MS)) == 0
    assert pitch(part(pcm, OPENING_MS + 300, OPENING_MS + 1900)) == pytest.approx(440, abs=5)


def test_a_file_ffmpeg_fetches_itself_starts_partway_even_with_its_index_at_the_end(
    tmp_path: Path,
) -> None:
    """An M4A as ffmpeg writes it by default: the index after the audio."""
    made = tmp_path / "one.m4a"
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=6",
        "-c:a", "aac", str(made),
    ]  # fmt: skip
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)  # noqa: S603
    host = Host({"two": tone(880, 3000)})
    host.paths["one"] = str(made)
    schedule = schedule_of(
        episode("one", 6000), episode("two", 3000), first_starts_ms=heard_first_ms(2500)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 3500 + GAP_MS + 2000)
    assert host.asked[0] == ("one", 2500)
    at = OPENING_MS
    assert pitch(part(pcm, at + 200, at + 3300)) == pytest.approx(660, abs=8)
    assert loudness(part(pcm, at + 3500 + 50, at + 3500 + GAP_MS - 50)) < 0.01
    at += 3500 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)


def test_a_file_ffmpeg_cannot_fetch_is_a_failure_and_is_tried_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)
    host = Host({"two": tone(880, 3000)})
    host.paths["one"] = str(tmp_path / "not-there.m4a")
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 4000 + GAP_MS + 1500)
    assert loudness(part(pcm, 0, OPENING_MS + 4000 + GAP_MS)) == 0
    assert [name for name, _ in host.asked].count("one") == 1 + MAX_RETRIES
    at = OPENING_MS + 4000 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1400)) == pytest.approx(880, abs=8)


class _RangedFile(http.server.BaseHTTPRequestHandler):
    """A web server for one file that answers Range, as the relay does for ffmpeg."""

    data = b""

    def do_GET(self) -> None:
        asked = self.headers.get("Range")
        first, last = 0, len(self.data) - 1
        if asked:
            start, _, end = asked.removeprefix("bytes=").partition("-")
            first, last = int(start), int(end) if end else last
        self.send_response(206 if asked else 200)
        self.send_header("Content-Type", "audio/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        if asked:
            self.send_header("Content-Range", f"bytes {first}-{last}/{len(self.data)}")
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(self.data[first : last + 1])

    def log_message(self, *_args: object) -> None:
        pass


def test_ffmpeg_seeks_in_a_file_at_a_web_address_on_this_machine(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """The real shape of a non-MP3 listen: ffmpeg, a web address, Range requests."""
    # The Home Assistant harness blocks sockets unless a test asks; without the
    # harness there is nothing to ask.
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")
    made = tmp_path / "one.m4a"
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=6",
        "-c:a", "aac", str(made),
    ]  # fmt: skip
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)  # noqa: S603
    handler = type("OneFile", (_RangedFile,), {"data": made.read_bytes()})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host = Host({"two": tone(880, 3000)})
        host.paths["one"] = f"http://127.0.0.1:{server.server_address[1]}/one.m4a"
        schedule = schedule_of(
            episode("one", 6000), episode("two", 3000), first_starts_ms=heard_first_ms(2500)
        )
        pcm = collect(listen_to(schedule, host), OPENING_MS + 3500 + GAP_MS)
    finally:
        server.shutdown()
    assert host.asked == [("one", 2500)]  # heard at the first try: no failure, no retry
    at = OPENING_MS
    assert pitch(part(pcm, at + 200, at + 3300)) == pytest.approx(660, abs=8)


def test_a_playlist_in_place_of_a_file_is_refused_and_nothing_it_names_is_fetched(
    request: pytest.FixtureRequest, caplog: pytest.LogCaptureFixture
) -> None:
    """A show's host could answer with a list of addresses inside the home."""
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")
    asked: list[str] = []

    class Playlist(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            asked.append(self.path)
            port = self.connection.getsockname()[1]
            body = (
                "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\n"
                f"http://127.0.0.1:{port}/inside/admin.ts\n#EXT-X-ENDLIST\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Playlist)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host = Host({"two": tone(880, 3000)})
        host.paths["one"] = f"http://127.0.0.1:{server.server_address[1]}/one.m3u8"
        schedule = schedule_of(
            episode("one", 6000), episode("two", 3000), first_starts_ms=heard_first_ms(2500)
        )
        pcm = collect(listen_to(schedule, host), OPENING_MS + 3500)
    finally:
        server.shutdown()
    assert asked
    assert set(asked) == {"/one.m3u8"}
    assert loudness(part(pcm, OPENING_MS + 200, OPENING_MS + 3300)) == 0
    assert "ffmpeg could not fetch or read it" in caplog.text


def test_when_the_speaker_stops_listening_the_download_stops_at_once() -> None:
    """Not whenever the garbage collector gets to it: the show's host is still sending."""
    host = Host({"one": tone(440, 20_000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 20_000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    seen: list[int] = []

    async def listen_briefly() -> None:
        stream = station_pcm(listen_to(schedule, host))
        got = 0
        async for chunk in stream:
            got += len(chunk)
            if got >= (OPENING_MS + 1500) * BYTES_PER_MS:
                break
        seen.append(host.downloading)  # mid-episode: the download is open
        await stream.aclose()
        seen.append(host.downloading)  # and closed the moment the stream is

    asyncio.run(asyncio.wait_for(listen_briefly(), timeout=60))
    assert seen == [1, 0]


def test_a_reader_that_takes_all_it_is_given_gets_a_minute_ahead_and_no_more() -> None:
    """A player buffers ahead to play smoothly. Taking the whole episode is not that."""
    host = Host({"one": tone(440, 150_000)})
    started = time.time()
    schedule = schedule_of(
        episode("one", 150_000), first_starts_ms=int(started * 1000) + LEAD_MS + OPENING_MS
    )
    taken = 0

    async def take_everything_for(seconds: float) -> None:
        nonlocal taken
        stream = station_pcm(listen_to(schedule, host, clock=lambda: int(time.time() * 1000)))
        try:
            async with asyncio.timeout(seconds):
                async for chunk in stream:
                    taken += len(chunk)
        except TimeoutError:
            pass
        finally:
            await stream.aclose()

    asyncio.run(take_everything_for(4))
    taken_ms = taken // BYTES_PER_MS
    waited_ms = int((time.time() - started) * 1000)
    # It reached the limit, so it was not the episode that ran out first.
    assert taken_ms > MAX_AHEAD_MS
    # And went no further past the clock than one chunk of sound beyond it.
    assert taken_ms <= waited_ms + MAX_AHEAD_MS + 1000


def test_a_failed_hour_is_silence_in_pieces_not_one_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(station_audio, "RETRY_MS", 100)
    host = Host({}, fail=True)
    schedule = schedule_of(episode("one", 3_600_000), first_starts_ms=heard_first_ms(0))
    sizes: list[int] = []

    async def listen_a_little() -> None:
        stream = station_pcm(listen_to(schedule, host))
        got = 0
        async for chunk in stream:
            sizes.append(len(chunk))
            got += len(chunk)
            if got >= (OPENING_MS + 20_000) * BYTES_PER_MS:
                break
        await stream.aclose()

    asyncio.run(asyncio.wait_for(listen_a_little(), timeout=60))
    assert max(sizes[1:]) <= PIECE_MS * BYTES_PER_MS  # sizes[0] is the opening


def test_a_warning_never_carries_a_signed_address(caplog: pytest.LogCaptureFixture) -> None:
    # A client's error text names the address it was connecting to, which
    # after a host's redirect is the signed one.
    text = (
        "Cannot connect to host cdn.example:443 "
        "('https://cdn.example/a%2Fb.mp3?key=SECRET&session_id=1')"
    )
    assert station_audio.without_queries(text) == (
        "Cannot connect to host cdn.example:443 ('https://cdn.example/a%2Fb.mp3')"
    )
    assert station_audio.without_queries("no address here? none") == "no address here? none"

    class Signed(Host):
        async def open(self, ep: Episode, start_ms: int) -> Source:
            raise EpisodeFailedError(text)

    schedule = schedule_of(episode("one", 4000), first_starts_ms=heard_first_ms(0))
    with caplog.at_level("WARNING", logger=station_audio.__name__):
        collect(listen_to(schedule, Signed({})), OPENING_MS + 500)
    assert "cdn.example/a%2Fb.mp3" in caplog.text
    assert "SECRET" not in caplog.text
    assert "session_id" not in caplog.text


def test_the_episode_is_played_at_its_gain() -> None:
    """gainDb is Static's loudness correction: -20 dB is a tenth of the level."""
    heard: dict[float, float] = {}
    for gain_db in (0.0, -20.0):
        host = Host({"one": tone(440, 3000)})
        one = dataclasses.replace(episode("one", 3000), gain_db=gain_db)
        schedule = schedule_of(one, first_starts_ms=heard_first_ms(0))
        pcm = collect(listen_to(schedule, host), OPENING_MS + 2500)
        heard[gain_db] = loudness(part(pcm, OPENING_MS + 300, OPENING_MS + 2300))
    assert heard[0.0] > 0.05
    assert heard[-20.0] / heard[0.0] == pytest.approx(0.1, abs=0.01)


def test_a_bulletin_is_heard_where_it_falls_and_cut_at_30_s() -> None:
    host = Host({"spot": tone(660, 35_000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("spot", 35_000, bulletin=True),
        episode("two", 3000),
        first_starts_ms=heard_first_ms(0),
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 35_000 + GAP_MS + 2000)
    at = OPENING_MS
    for second in (0, 10, 20, 29):
        heard = part(pcm, at + second * 1000 + 200, at + second * 1000 + 800)
        assert pitch(heard) == pytest.approx(660, abs=5), second
    # Its file runs on, and so does its slot: silence from 30 s to the next episode.
    assert loudness(part(pcm, at + 30_000 + 20, at + 35_000 + GAP_MS - 20)) == 0
    at += 35_000 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)


IN_HAND_MS = 3000  # what the reader below keeps ahead of the clock until it stops reading


def read_late(
    schedule: Schedule,
    host: Host,
    total_ms: int,
    *,
    late_ms: int,
    stop_at_ms: int = OPENING_MS + 1000,
) -> tuple[bytes, int]:
    """A listen read at the pace of the clock, but for one stop once stop_at_ms is read.

    The stop is as long as leaves the stream late_ms behind: its next
    millisecond belongs to an instant that many milliseconds gone. The clock
    here is the reader's own count of what it has been given, less the
    IN_HAND_MS it keeps in hand, so every number in these tests is exact.
    Returns the stream and how much of it had been read when the reader
    stopped: a chunk is read whole, so a little more than stop_at_ms.
    """
    got = bytearray()
    stopped_for = [0]
    stopped_at = [0]

    def clock() -> int:
        return NOW_MS + max(0, len(got) // BYTES_PER_MS - IN_HAND_MS) + stopped_for[0]

    async def run() -> None:
        stream = station_pcm(listen_to(schedule, host, clock=clock))
        try:
            async for chunk in stream:
                got.extend(chunk)
                if not stopped_at[0] and len(got) >= stop_at_ms * BYTES_PER_MS:
                    stopped_for[0] = IN_HAND_MS + LEAD_MS + late_ms
                    stopped_at[0] = len(got) // BYTES_PER_MS
                if len(got) >= total_ms * BYTES_PER_MS:
                    break
        finally:
            await stream.aclose()

    asyncio.run(asyncio.wait_for(run(), timeout=120))
    return bytes(got[: total_ms * BYTES_PER_MS]), stopped_at[0]


def test_a_stream_that_falls_behind_mid_episode_leaves_out_what_is_late() -> None:
    """What is behind the clock cannot be heard on time, so it is dropped, not sent late.

    As Static's own players do: static-chumby drops late audio to catch up
    (audio.c) and static-playdate skips ahead (player.c). It is dropped from
    what the host has sent: nothing is asked for again.
    """
    host = Host({"one": steps(10_000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 10_000), episode("two", 3000), first_starts_ms=heard_first_ms(1500)
    )
    late = 2400
    pcm, stopped_at = read_late(schedule, host, OPENING_MS + 3000, late_ms=late)

    assert stopped_at < OPENING_MS + 1200
    assert host.asked == [("one", 1500)]
    at = OPENING_MS
    # On time until the stop: file second 1 from the start.
    assert pitch(part(pcm, at + 100, at + 400)) == pytest.approx(step_hz(1), abs=10)
    # After it, every millisecond is 2.4 s further into the file than it would
    # have been: file second 5 from 1.1 s on, and second 6 from 2.1 s on.
    assert pitch(part(pcm, at + 1250, at + 1950)) == pytest.approx(step_hz(5), abs=8)
    assert pitch(part(pcm, at + 2250, at + 2950)) == pytest.approx(step_hz(6), abs=8)


def test_a_stream_less_than_late_ms_behind_is_left_as_it_is() -> None:
    host = Host({"one": steps(4000), "two": steps(10_000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 10_000), first_starts_ms=heard_first_ms(1500)
    )
    late = station_audio.LATE_MS - 100
    pcm, _ = read_late(schedule, host, OPENING_MS + 2500 + GAP_MS + 2000, late_ms=late)

    assert host.asked == [("one", 1500), ("two", 0)]
    at = OPENING_MS
    # Episode one plays on from where it was, all of it, and so does the silence after it.
    assert pitch(part(pcm, at + 1650, at + 2350)) == pytest.approx(step_hz(3), abs=8)
    at += 2500
    assert loudness(part(pcm, at + 100, at + GAP_MS - 100)) < 0.01
    at += GAP_MS
    assert pitch(part(pcm, at + 150, at + 850)) == pytest.approx(step_hz(0), abs=8)


def test_a_stream_further_behind_than_its_episode_has_left_joins_the_next_where_live_is() -> None:
    host = Host({"one": tone(440, 4000), "two": steps(10_000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 10_000), first_starts_ms=heard_first_ms(1500)
    )
    late = 4900
    pcm, stopped_at = read_late(schedule, host, OPENING_MS + 2500 + 3000, late_ms=late)

    # What was left of episode one is left out, then all 1.5 s of the silence
    # after it, and episode two is joined where live is by then.
    rest = OPENING_MS + 2500 - stopped_at
    joined = late - rest - GAP_MS
    assert host.asked[0] == ("one", 1500)
    assert host.asked[1][0] == "two"
    assert host.asked[1][1] == pytest.approx(joined, abs=1)
    assert len(host.asked) == 2
    # Episode two follows the stop at once, from where live is.
    second = joined // 1000 + 1
    at = stopped_at + second * 1000 - joined
    assert pitch(part(pcm, at + 150, at + 850)) == pytest.approx(step_hz(second), abs=8)


def test_a_stream_that_falls_behind_in_a_bulletin_plays_it_whole_and_joins_live_after_it() -> None:
    """No part of a bulletin is left out to make up time, nor is it left out."""
    host = Host({"one": tone(440, 4000), "spot": tone(660, 5000), "two": steps(10_000)})
    schedule = schedule_of(
        episode("one", 4000),
        episode("spot", 5000, bulletin=True),
        episode("two", 10_000),
        first_starts_ms=heard_first_ms(1500),
    )
    late = 4900
    at = OPENING_MS + 2500 + GAP_MS  # the bulletin's first millisecond in the stream
    pcm, _ = read_late(schedule, host, at + 5000 + 3000, late_ms=late, stop_at_ms=at + 1000)

    # Only the silence after the bulletin is left out, 1.5 s of it; the other
    # 3.4 s is made up at the start of the show that follows it.
    assert host.asked == [("one", 1500), ("spot", 0), ("two", late - GAP_MS)]
    for second in range(5):
        heard = part(pcm, at + second * 1000 + 200, at + second * 1000 + 800)
        assert pitch(heard) == pytest.approx(660, abs=5), second
    at += 5000
    # Episode two from 3.4 s in: file second 4 from 0.6 s, second 5 from 1.6 s.
    assert pitch(part(pcm, at + 750, at + 1450)) == pytest.approx(step_hz(4), abs=8)
    assert pitch(part(pcm, at + 1750, at + 2450)) == pytest.approx(step_hz(5), abs=8)


IN_THE_GAP_MS = OPENING_MS + 2500 + 500  # in the silence after episode one, below


class SlowWithBulletins(Host):
    """A host that takes a while to answer for a bulletin, and no time for a show."""

    def __init__(self, files: dict[str, bytes], *, answer_s: float) -> None:
        super().__init__(files)
        self.answer_s = answer_s

    async def open(self, ep: Episode, start_ms: int) -> Source:
        if ep.is_bulletin:
            await asyncio.sleep(self.answer_s)
        return await super().open(ep, start_ms)


def test_silence_stands_in_for_a_slow_bulletin_while_the_stream_is_on_time() -> None:
    """With a real clock: on time, a bulletin's slow host is covered like any other's.

    Waiting with nothing sent is for a stream already behind. On time, it would
    let the speaker run dry and leave the stream behind for good.
    """
    host = Host({"b": steps(8000), "two": tone(880, 3000)}, slow_s=1.8)
    started = time.time()
    schedule = schedule_of(
        episode("b", 8000, bulletin=True),
        episode("two", 3000),
        first_starts_ms=int(started * 1000) + LEAD_MS + OPENING_MS,
    )
    total = OPENING_MS + 8000
    pcm = collect(listen_to(schedule, host, clock=lambda: int(time.time() * 1000)), total)
    at = OPENING_MS
    # The reader had 3.2 s in hand and silence starts once that falls under
    # 2 s, so about 0.6 s of the bulletin is covered before its host answers.
    assert loudness(part(pcm, at, at + 300)) == 0
    for second in range(3, 7):
        heard = part(pcm, at + second * 1000 + 150, at + second * 1000 + 850)
        assert pitch(heard) == pytest.approx(step_hz(second), abs=8), second


def test_no_silence_stands_in_for_a_bulletin_while_the_stream_is_behind() -> None:
    """Behind already, silence keeps no place on the clock: it only takes the bulletin's start."""
    host = SlowWithBulletins(
        {"one": tone(440, 4000), "spot": tone(660, 5000), "two": steps(10_000)}, answer_s=0.35
    )
    schedule = schedule_of(
        episode("one", 4000),
        episode("spot", 5000, bulletin=True),
        episode("two", 10_000),
        first_starts_ms=heard_first_ms(1500),
    )
    late = 4900
    at = OPENING_MS + 2500 + GAP_MS
    pcm, _ = read_late(schedule, host, at + 5000 + 1000, late_ms=late, stop_at_ms=IN_THE_GAP_MS)

    assert host.asked == [("one", 1500), ("spot", 0), ("two", late - GAP_MS)]
    # The bulletin from its first tenths of a second, and all five seconds of it.
    assert pitch(part(pcm, at + 40, at + 340)) == pytest.approx(660, abs=10)
    for second in range(5):
        heard = part(pcm, at + second * 1000 + 200, at + second * 1000 + 800)
        assert pitch(heard) == pytest.approx(660, abs=5), second


def test_a_bulletin_whose_host_does_not_answer_is_waited_for_only_so_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stream cannot send nothing for long: after the wait, silence stands in as ever."""
    monkeypatch.setattr(station_audio, "BULLETIN_WAIT_MS", 300)
    host = SlowWithBulletins(
        {"one": tone(440, 4000), "spot": tone(660, 5000), "two": steps(10_000)}, answer_s=1.2
    )
    schedule = schedule_of(
        episode("one", 4000),
        episode("spot", 5000, bulletin=True),
        episode("two", 10_000),
        first_starts_ms=heard_first_ms(1500),
    )
    at = OPENING_MS + 2500 + GAP_MS
    pcm, _ = read_late(schedule, host, at + 5000, late_ms=4900, stop_at_ms=IN_THE_GAP_MS)

    # About 0.9 s of silence stood in (1.2 s less the 0.3 s it was waited for),
    # and the bulletin joins where it should be by then, not from its start.
    assert loudness(part(pcm, at, at + 600)) == 0
    assert pitch(part(pcm, at + 1300, at + 4800)) == pytest.approx(660, abs=5)
    assert len(pcm) == (at + 5000) * BYTES_PER_MS


def test_a_stream_later_than_a_whole_show_is_long_still_stops_at_the_bulletin() -> None:
    host = Host(
        {
            "one": tone(440, 4000),
            "short": tone(520, 2000),
            "spot": tone(660, 5000),
            "two": steps(10_000),
        }
    )
    schedule = schedule_of(
        episode("one", 4000),
        episode("short", 2000),
        episode("spot", 5000, bulletin=True),
        episode("two", 10_000),
        first_starts_ms=heard_first_ms(1500),
    )
    late = 8000  # more than the short show and its silence together
    at = OPENING_MS + 2500 + GAP_MS
    pcm, _ = read_late(schedule, host, at + 5000 + 2000, late_ms=late, stop_at_ms=IN_THE_GAP_MS)

    left_out = 2000 + GAP_MS  # up to the bulletin's first millisecond
    assert host.asked == [("one", 1500), ("spot", 0), ("two", late - left_out - GAP_MS)]
    assert pitch(part(pcm, at + 200, at + 4800)) == pytest.approx(660, abs=5)


class _Trickle:
    """In place of ffmpeg: a host far slower than playback that is never quiet for long.

    It gives one sample frame, not silent, every 20 ms.
    """

    def __init__(self, listen: Listen, episode: Episode, start_ms: int) -> None:
        self.failed = False

    async def read(self) -> bytes:
        await asyncio.sleep(0.02)
        return b"\x00\x10" * 2

    async def close(self) -> None:
        pass


def test_a_host_far_slower_than_playback_is_heard_as_silence_on_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a real clock. What it sends is late as it comes and is left out, as on
    Static's own players, and silence takes its place: the speaker is never left
    with nothing to play, and the stream keeps to the clock.
    """
    monkeypatch.setattr(station_audio, "_Decoder", _Trickle)
    started = time.time()
    schedule = schedule_of(
        episode("one", 60_000),
        episode("two", 3000),
        first_starts_ms=int(started * 1000) + OPENING_MS,
    )
    listen = dataclasses.replace(
        listen_to(schedule, Host({}), clock=lambda: int(time.time() * 1000)), lead_ms=0
    )
    total = OPENING_MS + 2000
    waits: list[float] = []

    async def run() -> bytes:
        out = bytearray()
        last = time.monotonic()
        stream = station_pcm(listen)
        try:
            async for chunk in stream:
                now = time.monotonic()
                waits.append(now - last)
                last = now
                out += chunk
                if len(out) >= total * BYTES_PER_MS:
                    break
        finally:
            await stream.aclose()
        return bytes(out[: total * BYTES_PER_MS])

    began = time.monotonic()
    pcm = asyncio.run(asyncio.wait_for(run(), timeout=15))
    took = time.monotonic() - began
    # The opening's 3.2 s and LATE_MS run out with next to nothing to add,
    # then the stream is 2 s of silence sent at the pace of listening.
    assert took == pytest.approx(3.2 + station_audio.LATE_MS / 1000 + 2, abs=0.6)
    assert max(waits) < 0.3
    # What came after the stream fell behind was never sent.
    assert loudness(part(pcm, OPENING_MS + 100, OPENING_MS + 2000)) == 0


def test_with_under_a_second_of_an_episode_left_the_next_one_is_waited_for_quietly() -> None:
    host = Host({"one": tone(440, 4000), "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(3500)
    )
    pcm = collect(listen_to(schedule, host), OPENING_MS + 500 + GAP_MS + 2000)
    assert host.asked == [("two", 0)]  # not half a second of episode one
    assert loudness(part(pcm, 0, OPENING_MS + 500 + GAP_MS)) == 0
    at = OPENING_MS + 500 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)


def take_everything_for(listen: Listen, seconds: float) -> int:
    """How many bytes a reader that takes all it is given gets in that time."""
    taken = 0

    async def run() -> None:
        nonlocal taken
        stream = station_pcm(listen)
        try:
            async with asyncio.timeout(seconds):
                async for chunk in stream:
                    taken += len(chunk)
                    # Hand the loop back between chunks, as a socket write does,
                    # so the time limit holds even for a stream that never waits.
                    await asyncio.sleep(0)
        except TimeoutError:
            pass
        finally:
            await stream.aclose()

    asyncio.run(run())
    return taken


def test_with_no_schedule_the_silence_keeps_to_the_clock() -> None:
    """Silence costs a host nothing, but a speaker handed an hour of it at once is not live."""
    started = time.time()
    listen = listen_to(None, Host({}), clock=lambda: int(time.time() * 1000))
    taken = take_everything_for(listen, 1.5)
    waited_ms = int((time.time() - started) * 1000)
    assert taken // BYTES_PER_MS <= waited_ms + OPENING_MS + NO_SCHEDULE_MS


def test_a_step_in_the_wall_clock_leaves_the_pace_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock set back 20 s (at boot, say) must not hold the stream back 20 s."""
    monkeypatch.setattr(station_audio, "MAX_AHEAD_MS", 10_000)
    host = Host({"one": tone(440, 30_000)})
    schedule = schedule_of(episode("one", 30_000), first_starts_ms=heard_first_ms(0))
    readings = iter([NOW_MS])
    listen = Listen(
        station_id="test_01",
        lead_ms=LEAD_MS,
        now_ms=lambda: next(readings, NOW_MS - 20_000),
        schedule=lambda: schedule,
        open_episode=host.open,
        ffmpeg=FFMPEG or "ffmpeg",
    )
    # Held to the 10 s it may run ahead, plus the 2 s that pass: about 12 s.
    # Paced on the wall clock instead, it would stop at 10 s.
    assert take_everything_for(listen, 2) // BYTES_PER_MS > 11_000


def test_samples_split_across_reads_are_kept_whole(tmp_path: Path) -> None:
    """A pipe can hand over half a sample: it is kept for the next read, not lost."""
    pattern = bytes(range(256)) * 3000
    fake = tmp_path / "ffmpeg"  # writes the pattern in pieces of an odd size
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "data = bytes(range(256)) * 3000\n"
        "for at in range(0, len(data), 4001):\n"
        "    sys.stdout.buffer.write(data[at : at + 4001])\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.002)\n"
    )
    fake.chmod(0o755)
    host = Host({})
    host.paths["one"] = "made-up"
    schedule = schedule_of(episode("one", 3000), first_starts_ms=heard_first_ms(0))
    listen = dataclasses.replace(listen_to(schedule, host), ffmpeg=str(fake))
    pcm = collect(listen, OPENING_MS + 3000)
    assert pcm[OPENING_MS * BYTES_PER_MS :] == pattern[: 3000 * BYTES_PER_MS]


def test_part_of_a_sample_read_before_a_stall_stays_before_the_silence(tmp_path: Path) -> None:
    """With a real clock: the stretch silence stood in for is dropped after the part sample.

    The pattern has no zero byte, so the silence stands out, and repeats every
    251 bytes, so a byte out of place shows: every byte not silenced is the
    pattern's byte for that moment.
    """
    total_ms = 6000
    pattern = bytes(1 + i % 251 for i in range(total_ms * BYTES_PER_MS))
    fake = tmp_path / "ffmpeg"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        f"data = bytes(1 + i % 251 for i in range({len(pattern)}))\n"
        "sys.stdout.buffer.write(data[:4001])\n"  # whole samples, and one byte of the next
        "sys.stdout.buffer.flush()\n"
        "time.sleep(2.5)\n"  # the reader's 3.2 s in hand falls under 2 s: silence stands in
        "sys.stdout.buffer.write(data[4001:])\n"
        "sys.stdout.buffer.flush()\n"
    )
    fake.chmod(0o755)
    host = Host({})
    host.paths["one"] = "made-up"
    started = time.time()
    schedule = schedule_of(
        episode("one", total_ms), first_starts_ms=int(started * 1000) + LEAD_MS + OPENING_MS
    )
    listen = dataclasses.replace(
        listen_to(schedule, host, clock=lambda: int(time.time() * 1000)), ffmpeg=str(fake)
    )
    # Read to 0.1 s short of the episode's end: on a real clock the stream can
    # connect a millisecond or two after `started`, and the gap then begins sooner.
    pcm = collect(listen, OPENING_MS + total_ms - 100)[OPENING_MS * BYTES_PER_MS :]
    quiet_from = pcm.index(0)
    quiet_to = quiet_from
    while pcm[quiet_to] == 0:
        quiet_to += 1
    assert quiet_to > quiet_from  # silence did stand in
    assert pcm[:quiet_from] == pattern[:quiet_from]
    assert pcm[quiet_to:] == pattern[quiet_to : len(pcm)]


def test_an_ffmpeg_that_cannot_be_started_costs_the_episode_not_the_listen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)
    host = Host({"one": tone(440, 4000)})
    schedule = schedule_of(episode("one", 4000), first_starts_ms=heard_first_ms(0))
    listen = dataclasses.replace(listen_to(schedule, host), ffmpeg=str(tmp_path / "no-ffmpeg"))
    total = OPENING_MS + 4000 + GAP_MS + 1000
    pcm = collect(listen, total)
    assert len(pcm) == total * BYTES_PER_MS
    assert loudness(part(pcm, 0, total)) == 0
    assert [name for name, _ in host.asked][: 1 + MAX_RETRIES] == ["one"] * (1 + MAX_RETRIES)


def test_bytes_ffmpeg_cannot_read_are_logged_and_not_asked_for_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = Host({"one": b"this is not audio\n" * 2000, "two": tone(880, 3000)})
    schedule = schedule_of(
        episode("one", 4000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
    )
    with caplog.at_level(logging.WARNING, logger=station_audio.__name__):
        pcm = collect(listen_to(schedule, host), OPENING_MS + 4000 + GAP_MS + 2000)
    assert "ffmpeg could not read it" in caplog.text
    assert host.asked == [("one", 0), ("two", 0)]
    at = OPENING_MS + 4000 + GAP_MS
    assert pitch(part(pcm, at + 300, at + 1900)) == pytest.approx(880, abs=5)


class _CutAt(_RangedFile):
    """Answers Range, except that an answer which would pass byte cut_at stops there.

    That is a host dropping the connection: the length it promised never comes.
    """

    cut_at = 0
    cuts = 0  # answers stopped short so far
    asked: list[str | None]  # every Range asked for, in order

    def do_GET(self) -> None:
        asked = self.headers.get("Range")
        self.asked.append(asked)
        first = int(asked.removeprefix("bytes=").partition("-")[0]) if asked else 0
        if not first < self.cut_at < len(self.data):
            super().do_GET()
            return
        self.send_response(206 if asked else 200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(self.data) - first))
        if asked:
            self.send_header(
                "Content-Range", f"bytes {first}-{len(self.data) - 1}/{len(self.data)}"
            )
        self.end_headers()
        type(self).cuts += 1
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(self.data[first : self.cut_at])


def test_a_damaged_stretch_of_a_file_at_a_web_address_is_played_past(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """ffmpeg skips a damaged packet and plays on: that is not a failure to try again."""
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")
    made = tmp_path / "one.m4a"
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=8",
        "-c:a", "aac", "-movflags", "+faststart", str(made),
    ]  # fmt: skip
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)  # noqa: S603
    data = bytearray(made.read_bytes())
    middle = len(data) // 2
    data[middle : middle + 400] = bytes(range(200)) * 2  # one damaged stretch, mid-audio

    class File(_RangedFile):
        pass

    File.data = bytes(data)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), File)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        host = Host({"two": tone(880, 3000)})
        host.paths["one"] = f"http://127.0.0.1:{server.server_address[1]}/one.m4a"
        schedule = schedule_of(
            episode("one", 8000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
        )
        pcm = collect(listen_to(schedule, host), OPENING_MS + 8000)
    finally:
        server.shutdown()
    assert [name for name, _ in host.asked] == ["one"]
    at = OPENING_MS
    assert loudness(part(pcm, at + 5500, at + 7500)) > 0.05  # played on past the damage


def test_a_file_cut_short_at_a_web_address_is_tried_again_from_where_it_stopped(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """ffmpeg ends a download cut short as if the file had ended; the relay says it was cut."""
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")
    monkeypatch.setattr(station_audio, "RETRY_MS", 200)
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100:duration=6",
        "-f", "wav", "pipe:1",
    ]  # fmt: skip
    wav = subprocess.run(  # noqa: S603
        command, capture_output=True, check=True, stdin=subprocess.DEVNULL, timeout=120
    ).stdout
    ranges: list[str | None] = []

    class Cut(_CutAt):
        data = wav
        cut_at = len(wav) * 2 // 5  # 40 % in
        asked = ranges

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Cut)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    class Recovers(Host):
        """The host drops the first download only."""

        async def open(self, ep: Episode, start_ms: int) -> Source:
            if self.asked:
                Cut.cut_at = len(wav)
            source = await super().open(ep, start_ms)
            # As episode.py's relay does: this try was cut if the host stopped short.
            before = Cut.cuts
            return dataclasses.replace(source, cut=lambda: Cut.cuts > before)

    try:
        host = Recovers({"two": tone(880, 3000)})
        host.paths["one"] = f"http://127.0.0.1:{server.server_address[1]}/one.wav"
        schedule = schedule_of(
            episode("one", 6000), episode("two", 3000), first_starts_ms=heard_first_ms(0)
        )
        pcm = collect(listen_to(schedule, host), OPENING_MS + 6000)
    finally:
        server.shutdown()
    tries = [start for name, start in host.asked if name == "one"]
    assert len(tries) == 2, (tries, ranges)
    assert tries[0] == 0
    assert tries[1] == pytest.approx(2400, abs=300)  # where the cut left it, 40 % in
    at = OPENING_MS
    assert pitch(part(pcm, at + 300, at + 2000)) == pytest.approx(660, abs=8)
    assert pitch(part(pcm, at + 3000, at + 5700)) == pytest.approx(660, abs=8)
