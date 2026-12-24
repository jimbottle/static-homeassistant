"""A station's sound: one endless run of samples, cut to Static's timeline.

segments.py says what belongs in the stream. This file makes it: for each
slot it asks for the episode's bytes from the right place, has ffmpeg decode
them, and passes on exactly as many samples as the slot holds. A file that
runs long is cut at its scheduled end, a short one is followed by silence,
and the stream as a whole neither gains nor loses a sample against the clock.

Three things here are Static's rules and not choices:

- The audio is never stored. Bytes go from the show's host to ffmpeg, through
  a pipe or through episode.py's relay on this machine, and from ffmpeg to the
  speaker; nothing is written to disk, and nothing is fetched more than
  MAX_AHEAD_MS before it is heard.
- Keep to the clock, not the file. The next episode starts on its scheduled
  millisecond whether or not this one's file has finished.
- An episode that fails is tried again twice, three seconds apart, at
  wherever live has got to, and is then left alone until the next episode.
  This is the reference player's rule (ProtocolHandler.pm, MAX_RETRIES and
  RETRY_S in static-squeezebox). A try that played a minute or more before
  the host stopped counts as a success, so the count starts over: a host
  that cuts a long download every few minutes costs a few seconds each time,
  not the rest of the episode.

Sound goes out as fast as the speaker reads it, up to MAX_AHEAD_MS past the
clock and no further. A player keeps some seconds in hand to play smoothly,
which Static's guide allows ("Buffering ahead to play smoothly is fine;
storing files to play later isn't"). A reader that would take a whole episode
in a few seconds is not buffering, and every second it takes is downloaded
from the show's host, so it is held to about the pace of listening. The pace
is kept on a monotonic clock, so a step in the wall clock (one set at boot,
say) neither holds a stream back nor lets it run further ahead.

Silence that stands in for an episode still on its way is held to the clock,
and whatever part of the episode that silence covered is dropped when it
arrives, so a slow host costs a listener some of the episode and never their
place in it. Once the speaker holds under FILL_BELOW_MS, silence goes out for
each step that goes by with nothing else sent, so it is never left with
nothing to play.

A stream can still fall behind the clock: a speaker stops reading for some
seconds, or a host sends an episode slower than it plays. What is behind
cannot be heard on time whatever is sent, and sent late it would stay late
for as long as the speaker listened. So a stream more than LATE_MS behind
leaves out what is late, and is live again. Within an episode it drops the
late part of what the host sends, and asks for nothing again. Where an
episode ends it leaves out the silence between episodes first, then as much
of the shows that follow as it has to, joining a show where a listener
tuning in then would join it. This is how Static's own players keep to the
live moment: static-chumby drops late audio to catch up (audio.c), and
static-playdate skips ahead once it is RESYNC_MS behind (player.c). A host
slower than playback is therefore heard as silence, as it is on theirs.

No part of a bulletin is ever left out to catch up: a bulletin is played from
its start, late, and the time is made up after it (segments.py). Nor does
silence stand in for a bulletin's start while the stream is behind, as it
does for an episode still on its way: behind already, that silence would
keep no place on the clock and only take some of the bulletin. Its host is
waited for instead, for up to BULLETIN_WAIT_MS.

Every piece here that holds a process or a download is closed by name when
the stream ends (contextlib.aclosing), never left for the garbage collector:
a speaker that stops listening must stop the fetching at once.

Nothing from Home Assistant is imported: the clock, the schedule and the
episode's bytes are handed in, so this runs in a test with a generated tone.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import re
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from typing import Protocol

from .schedule import Episode, Schedule
from .segments import OPENING_MS, Segment, catch_up_ms, heard_at_ms, segment_at

_LOGGER = logging.getLogger(__name__)

# An address in an error's text, and the query or fragment after it. A host's
# redirect target carries a signature there, which has no place in a log.
_ADDRESS_QUERY = re.compile(r"""(https?://[^\s?#'"<>()]+)[?#][^\s'"<>()]*""")


def without_queries(text: object) -> str:
    """The text with every address in it cut at its query."""
    return _ADDRESS_QUERY.sub(r"\1", str(text))


SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_BYTES = 2 * CHANNELS  # one 16-bit sample for each channel
BYTES_PER_MS = SAMPLE_RATE * FRAME_BYTES // 1000

MAX_RETRIES = 2  # tries after the first, per episode: the reference's MAX_RETRIES
RETRY_MS = 3000  # the wait before each: the reference's RETRY_S
# A try that played this much before the host stopped starts the count over.
# Some hosts cut a long download every few minutes: without this, three cuts
# would leave the rest of a long episode silent.
PROGRESS_MS = 60_000
MIN_AUDIO_MS = 1000  # with less than this left of an episode, wait for the next one quietly
STEP_MS = 100  # the size silence is sent in, and how often a slow episode is checked on
# Silence stands in for a late episode only once the speaker holds less than
# this much of the stream ahead of the clock. Until then, waiting costs nothing.
FILL_BELOW_MS = 2000
# The furthest past the clock a stream may run. Music Assistant holds 15 s of
# a radio stream and its speakers' feed up to 30 s more, so this starves no
# player of what it buffers and stops a reader that takes all it is given.
MAX_AHEAD_MS = 60_000
# How far behind the clock a stream may be, anywhere, before it leaves out
# what is late to be live again: Static's Playdate player's RESYNC_MS
# (player.c in static-playdate). Under this it is left alone.
LATE_MS = 400
# How long a stream that is behind waits for a bulletin's host with nothing
# sent, so that the bulletin is played from its start. A speaker cannot be
# left with nothing for long: after this, silence stands in as for any episode.
BULLETIN_WAIT_MS = 3000
PIECE_MS = 1000  # silence is sent in pieces this long, never as one block
END_TIMEOUT_S = 5  # how long a stopped ffmpeg is given to go
URL_TIMEOUT_S = 30  # how long ffmpeg waits on an address it reads from itself
NO_SCHEDULE_MS = 1000  # with no usable schedule, how much silence before looking again

_READ_BYTES = 32 * 1024


class EpisodeFailedError(Exception):
    """The show's host did not give the episode, or stopped partway."""


class EpisodeUnplayableError(EpisodeFailedError):
    """The episode cannot be played as its host serves it. Asking again would not help."""


@dataclass(frozen=True, slots=True)
class Source:
    """Where ffmpeg gets an episode from: one of two ways.

    chunks: the file's bytes from the right place, passed to ffmpeg as they
    arrive. This is how an MP3 is played, from the byte mp3seek.py works out.

    url: an address ffmpeg reads from and seeks in to seek_ms itself. This is
    how every other kind of file is played: an MP4 keeps the index it cannot
    be played without anywhere in the file, often at the end, so it cannot be
    fed through a pipe. The address is never the show's host. It is this
    machine (episode.py's relay), which does the asking, so that ffmpeg is
    never the one following a stranger's redirects.

    release: called once ffmpeg is done with url, so the address stops working.

    cut: whether the host stopped partway through a file ffmpeg read from url.
    ffmpeg itself ends a download cut short as if the file had ended.
    """

    chunks: AsyncIterator[bytes] | None = None
    url: str | None = None
    seek_ms: int = 0
    release: Callable[[], None] | None = None
    cut: Callable[[], bool] | None = None


# An episode from start_ms in. Raises EpisodeFailedError when the host refuses,
# at once or partway through its bytes; the bytes end normally when the file does.
OpenEpisode = Callable[[Episode, int], Awaitable[Source]]


class Clock(Protocol):
    def __call__(self) -> int: ...  # milliseconds


def monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


@dataclass(frozen=True, slots=True)
class Listen:
    """One speaker tuned to one station, and what the stream needs to serve it."""

    station_id: str
    lead_ms: int  # how long after connecting this speaker makes its first sound
    now_ms: Clock  # epoch milliseconds: where on Static's timeline the listen starts
    schedule: Callable[[], Schedule | None]  # the current one, each time it is asked
    open_episode: OpenEpisode
    ffmpeg: str  # the ffmpeg binary
    opening: bytes = b""  # the station's name, spoken, as samples; empty for silence
    pace_ms: Clock = monotonic_ms  # what the stream is held to the pace of listening by


async def end_process(process: asyncio.subprocess.Process) -> None:
    """Stop an ffmpeg and wait until it has gone, without waiting for ever.

    Waiting for a process to exit does not return, on the Python that Home
    Assistant 2026.7 runs (3.14.6, and 3.14.4), while output it wrote is still
    sitting unread: the wait is for its pipes as well as for the process. That
    is the usual state of an ffmpeg being stopped early, since it is stopped
    because nobody wants the rest. So what is left of its output is read and
    thrown away first, and the wait is given a limit all the same.
    """
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    try:
        async with asyncio.timeout(END_TIMEOUT_S):
            if process.stdout is not None:
                while await process.stdout.read(_READ_BYTES):
                    pass
            await process.wait()
    except TimeoutError:
        _LOGGER.warning("An ffmpeg process did not end within %s s of being stopped", END_TIMEOUT_S)


def silence(ms: int) -> bytes:
    return bytes(ms * BYTES_PER_MS)


def _quiet(count: int) -> Iterator[bytes]:
    """count bytes of silence, a piece at a time.

    A failed episode leaves the rest of its slot silent, and a slot can be an
    hour: as one block that is hundreds of megabytes held in memory at once.
    """
    piece = PIECE_MS * BYTES_PER_MS
    for at in range(0, count, piece):
        yield bytes(min(piece, count - at))


class _Sent:
    """How much of the stream has gone out, against how long it has been going."""

    def __init__(self, listen: Listen) -> None:
        self.connected_ms = listen.now_ms()  # on Static's timeline
        self._lead_ms = listen.lead_ms
        self._pace_ms = listen.pace_ms
        self._started_ms = listen.pace_ms()
        self.bytes = 0

    @property
    def ms(self) -> int:
        return self.bytes // BYTES_PER_MS

    def ahead_ms(self) -> int:
        """How far the stream sent so far runs past the time it has been going."""
        return self.ms - (self._pace_ms() - self._started_ms)

    def late_ms(self) -> int:
        """How long ago the instant the stream has got to went by; 0 if it has not.

        The stream's next millisecond belongs to the instant a lead after it
        is sent (segments.py). Once that instant is behind the clock, nothing
        sent now can be heard on time: the speaker is at least this late.
        """
        return max(0, -(self._lead_ms + self.ahead_ms()))

    def leave_out(self, size: int) -> None:
        """Move on along the timeline by size bytes of stream without sending them."""
        self.bytes += size


# The kinds of file an episode can be, by ffmpeg's names for them. Anything
# else is refused before ffmpeg reads past its first bytes. A playlist (HLS,
# DASH, concat) is the one that matters: it is a list of other addresses, and
# ffmpeg would fetch them itself, unchecked, wherever they pointed.
AUDIO_FORMATS = "mp3,mov,aac,ogg,flac,wav,matroska"


def _decode_command(ffmpeg: str, gain_db: float, source: Source) -> list[str]:
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-format_whitelist", AUDIO_FORMATS,
    ]  # fmt: skip
    if source.url is None:
        command += ["-i", "pipe:0"]
    else:
        if source.url.startswith(("http://", "https://")):
            # Web addresses only, and no waiting for ever. ffmpeg follows a
            # redirect itself, unchecked, so the address it is given must never
            # answer with one: episode.py's relay turns each into an error.
            command += [
                "-protocol_whitelist", "http,https,tcp,tls",
                "-rw_timeout", str(URL_TIMEOUT_S * 1_000_000),
            ]  # fmt: skip
        command += ["-ss", f"{source.seek_ms / 1000:.3f}", "-i", source.url]
    return [
        *command, "-vn",
        "-af", f"volume={gain_db:.2f}dB",
        "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE),
        "-f", "s16le", "pipe:1",
    ]  # fmt: skip


class _Decoder:
    """ffmpeg turning one episode into samples, with nothing on disk."""

    def __init__(self, listen: Listen, episode: Episode, start_ms: int) -> None:
        self._listen = listen
        self._episode = episode
        self._start_ms = start_ms
        self._process: asyncio.subprocess.Process | None = None
        self._feeder: asyncio.Task[None] | None = None
        self._fetches_itself = False
        self._release: Callable[[], None] | None = None
        self._cut: Callable[[], bool] | None = None
        self._chunks: AsyncIterator[bytes] | None = None
        self._fed = 0  # bytes of the file passed to ffmpeg through its pipe
        self._decoded = 0  # bytes of samples ffmpeg has given back
        self.failed = False  # the host let us down, as opposed to the file ending

    def _warn(self, err: object) -> None:
        _LOGGER.warning("%s: %s", without_queries(self._episode.audio_url), without_queries(err))

    async def _open(self) -> None:
        """Ask for the episode and start ffmpeg on it. Slow when the host is."""
        source = await self._listen.open_episode(self._episode, self._start_ms)
        self._fetches_itself = source.url is not None
        self._release = source.release
        self._cut = source.cut
        self._chunks = source.chunks
        self._process = await asyncio.create_subprocess_exec(
            *_decode_command(self._listen.ffmpeg, self._episode.gain_db, source),
            stdin=asyncio.subprocess.DEVNULL if self._fetches_itself else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if source.chunks is not None:
            self._feeder = asyncio.create_task(self._feed(source.chunks))

    async def _feed(self, chunks: AsyncIterator[bytes]) -> None:
        """Pass the host's bytes to ffmpeg as fast as ffmpeg takes them."""
        assert self._process is not None and self._process.stdin is not None  # noqa: S101
        stdin = self._process.stdin
        try:
            async for data in chunks:
                stdin.write(data)
                self._fed += len(data)
                await stdin.drain()
        except EpisodeFailedError as err:
            self.failed = True
            self._warn(err)
        except BrokenPipeError, ConnectionResetError:
            pass  # ffmpeg has gone: the slot ended, or it could not read the file
        finally:
            with contextlib.suppress(OSError):
                stdin.close()

    async def read(self) -> bytes:
        """The next samples; empty when there are no more."""
        if self._process is None:
            try:
                await self._open()
            except (EpisodeFailedError, OSError) as err:
                # OSError: ffmpeg could not be started (out of processes or
                # files, say). That costs this episode, not the whole listen.
                self.failed = not isinstance(err, EpisodeUnplayableError)
                self._warn(err)
                return b""
        assert self._process is not None and self._process.stdout is not None  # noqa: S101
        data = await self._process.stdout.read(_READ_BYTES)
        self._decoded += len(data)
        if data:
            return data
        code = await self._process.wait()
        if self._fetches_itself:
            if code or (self._cut is not None and self._cut()):
                # ffmpeg did the fetching: its exit, and the relay's word on
                # whether the host stopped partway, say how it went.
                self.failed = True
                self._warn(f"ffmpeg could not fetch or read it (exit {code})")
        elif not self.failed and (code or (self._fed and not self._decoded)):
            # The host gave the bytes and ffmpeg made nothing of them. Asking
            # again would bring the same bytes, so this is not tried again.
            self._warn(f"ffmpeg could not read it (exit {code}, {self._fed} bytes given)")
        return data

    async def close(self) -> None:
        if self._feeder is not None:
            self._feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._feeder
        # End the download now. Left to itself it would stay open until the
        # garbage collector happened to find it.
        close = getattr(self._chunks, "aclose", None)
        if close is not None:
            with contextlib.suppress(Exception):
                await close()
        if self._process is not None:
            await end_process(self._process)
        if self._release is not None:
            self._release()
            self._release = None


@dataclass(slots=True)
class _Slot:
    """What is still owed of one episode's audio, in bytes of samples."""

    left: int
    bulletin: bool = False
    failed: bool = False  # the last try ended because the host let us down
    heard: int = 0  # bytes of the episode itself the last try gave, silence not counted
    waited_ms: int = 0  # how long a bulletin has been waited for with nothing sent

    def fill(self, sent: _Sent) -> bytes:
        """A step of silence if the speaker is about to run dry, else nothing."""
        if sent.ahead_ms() >= FILL_BELOW_MS:
            return b""
        if self.bulletin and sent.late_ms() and self.waited_ms < BULLETIN_WAIT_MS:
            # Behind the clock already, so silence would keep no place on it
            # and only take the bulletin's start. Called once a step.
            self.waited_ms += STEP_MS
            return b""
        step = min(self.left, STEP_MS * BYTES_PER_MS)
        self.left -= step
        return bytes(step)

    def catch_up(self, sent: _Sent) -> int:
        """Leave out what is late if the stream is behind: the bytes of samples to drop.

        Never in a bulletin, which is played on from where it is, however late.
        """
        late_ms = sent.late_ms()
        if self.bulletin or late_ms <= LATE_MS:
            return 0
        size = min(late_ms * BYTES_PER_MS, self.left)
        self.left -= size
        sent.leave_out(size)
        return size


async def _pause(sent: _Sent, slot: _Slot) -> AsyncGenerator[bytes]:
    """The wait before a retry, on the clock, covered with silence only if needed."""
    for _ in range(RETRY_MS // STEP_MS):
        if slot.left <= 0:
            return
        await asyncio.sleep(STEP_MS / 1000)
        if step := slot.fill(sent):
            yield step


async def _one_try(
    listen: Listen, sent: _Sent, segment: Segment, slot: _Slot
) -> AsyncGenerator[bytes]:
    """Decode the episode from where the slot has got to, until it ends or the slot does."""
    at_ms = segment.start_ms + segment.audio_ms - slot.left // BYTES_PER_MS
    decoder = _Decoder(listen, segment.episode, at_ms)
    skip = 0  # samples left out already: silence stood in for them, or they were late
    tail = b""  # bytes short of a whole sample frame, kept for the next read
    reading = asyncio.ensure_future(decoder.read())
    slot.heard = 0
    waited_ms = 0  # time waited on the host that nothing sent has covered yet
    try:
        while slot.left > 0:
            began_ms = listen.pace_ms()
            done, _ = await asyncio.wait({reading}, timeout=STEP_MS / 1000)
            waited_ms += listen.pace_ms() - began_ms
            if done:
                data = reading.result()
                if not data:
                    break
                reading = asyncio.ensure_future(decoder.read())
                skip += slot.catch_up(sent)
                # The part sample left from the last read comes before the stretch
                # left out, so it is joined first and dropped with it.
                data = tail + data
                dropped = min(skip, len(data))
                skip -= dropped
                data = data[dropped:]
                whole = len(data) - len(data) % FRAME_BYTES
                data, tail = data[:whole][: slot.left], data[whole:]
                if data:
                    slot.left -= len(data)
                    slot.heard += len(data)
                    waited_ms = 0
                    yield data
                    continue
                if waited_ms < STEP_MS:
                    continue
                # All the host sent was left out, and has been for a step: the
                # speaker needs something to play all the same.
            if step := slot.fill(sent):
                skip += len(step)
                waited_ms = max(0, waited_ms - STEP_MS)
                yield step
    finally:
        reading.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reading
        await decoder.close()
        slot.failed = decoder.failed


async def _episode_pcm(listen: Listen, sent: _Sent, segment: Segment) -> AsyncGenerator[bytes]:
    """Exactly segment.audio_ms of sound: the episode, and silence where it fails."""
    slot = _Slot(left=segment.audio_ms * BYTES_PER_MS, bulletin=segment.episode.is_bulletin)
    retries = 0
    for attempt in itertools.count():
        if attempt:
            async with contextlib.aclosing(_pause(sent, slot)) as pause:
                async for chunk in pause:
                    yield chunk
        if slot.left < MIN_AUDIO_MS * BYTES_PER_MS:
            break
        async with contextlib.aclosing(_one_try(listen, sent, segment, slot)) as attempt_pcm:
            async for chunk in attempt_pcm:
                yield chunk
        if not slot.failed:
            break  # the file ended, early or on time: stay quiet until the next one
        retries = 1 if slot.heard >= PROGRESS_MS * BYTES_PER_MS else retries + 1
        if retries > MAX_RETRIES:
            break
    for piece in _quiet(slot.left):
        yield piece


async def station_pcm(listen: Listen) -> AsyncGenerator[bytes]:
    """The stream for one listen, from its first sample, for as long as it is read.

    Samples are 16-bit little-endian, SAMPLE_RATE, CHANNELS. The caller counts
    nothing: every chunk yielded here has been counted already.
    """
    sent = _Sent(listen)

    async def counted(chunks: AsyncGenerator[bytes]) -> AsyncGenerator[bytes]:
        async with contextlib.aclosing(chunks):
            async for chunk in chunks:
                sent.bytes += len(chunk)
                yield chunk

    async def not_too_far_ahead() -> None:
        """Wait here while the stream is as far past the clock as it may run."""
        while sent.ahead_ms() > MAX_AHEAD_MS:
            await asyncio.sleep(STEP_MS / 1000)

    opening = listen.opening[: len(listen.opening) - len(listen.opening) % BYTES_PER_MS]
    opening += silence(max(0, OPENING_MS - len(opening) // BYTES_PER_MS))
    sent.bytes += len(opening)
    yield opening

    while True:
        schedule = listen.schedule()
        station = schedule.station(listen.station_id) if schedule is not None else None
        segment = None
        # No day check here: a file for another day is refused when it is
        # fetched, and the one in hand repeats until the next arrives.
        if schedule is not None and station is not None:
            late_ms = sent.late_ms()
            if late_ms > LATE_MS:
                # Behind the clock where an episode ends: live again from here.
                at_ms = heard_at_ms(sent.connected_ms, listen.lead_ms, sent.ms)
                sent.leave_out(catch_up_ms(schedule, station, at_ms, late_ms) * BYTES_PER_MS)
            at_ms = heard_at_ms(sent.connected_ms, listen.lead_ms, sent.ms)
            segment = segment_at(schedule, station, at_ms)
        if segment is None:
            while sent.ahead_ms() >= FILL_BELOW_MS:
                await asyncio.sleep(STEP_MS / 1000)
            sent.bytes += NO_SCHEDULE_MS * BYTES_PER_MS
            yield silence(NO_SCHEDULE_MS)
            continue
        if segment.audio_ms:
            async with contextlib.aclosing(counted(_episode_pcm(listen, sent, segment))) as pcm:
                async for chunk in pcm:
                    yield chunk
                    await not_too_far_ahead()
        quiet_ms = segment.silence_ms
        late_ms = sent.late_ms()
        if late_ms > LATE_MS:
            # The silence after an episode is the first thing a late stream
            # leaves out: it costs a listener nothing of any show.
            left_out_ms = min(late_ms, quiet_ms)
            sent.leave_out(left_out_ms * BYTES_PER_MS)
            quiet_ms -= left_out_ms
        for piece in _quiet(quiet_ms * BYTES_PER_MS):
            sent.bytes += len(piece)
            yield piece
            await not_too_far_ahead()
