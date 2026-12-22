"""The station's name, spoken, to open a listen with.

A stream opens with a few seconds the speaker can start on at once while the
episode is fetched (segments.py). Rather than leave that silent, the station
is named in it, the same sentence the voice assistant answers with
(tuner.py), so that every change of station is announced with the name as
Static writes it.

The sentence is spoken in the voice the household's assistant already uses
(the preferred Assist pipeline's text-to-speech), or by Home Assistant's
default engine where there is no such pipeline. It is kept as samples for as
long as Home Assistant runs. It is this integration's own sound, not a show's,
so keeping it breaks no rule of Static's. A listen never waits for it: a name
not ready yet opens with silence and is ready for the next one. With no
text-to-speech set up, every listen opens with silence. A name that cannot be
spoken is logged once, as a warning, and not tried again for RETRY_AFTER_S.
The ffmpeg that turns the spoken sentence into samples is given up on with
the rest after SPEAK_TIMEOUT_S, and is ended then, not left running.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .schedule import Station
from .station_audio import BYTES_PER_MS, CHANNELS, SAMPLE_RATE, end_process
from .tuner import tuned_reply

_LOGGER = logging.getLogger(__name__)

SPEAK_TIMEOUT_S = 30
MAX_OPENING_MS = 6000  # a sentence longer than this is not a station's name
RETRY_AFTER_S = 600  # how long a name that could not be spoken is left before another try

_KEY = f"{DOMAIN}.openings"


async def _to_samples(ffmpeg: str, audio: bytes) -> bytes:
    """Any audio file's bytes as the stream's samples."""
    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", "pipe:0",
        "-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )  # fmt: skip
    try:
        samples, _ = await process.communicate(audio)
    finally:
        # Given up on, or called off as Home Assistant stops: nobody is left
        # to read what it writes, and it would wait on that for ever.
        if process.returncode is None:
            await end_process(process)
    return samples


def _voice(hass: HomeAssistant) -> tuple[str | None, str | None, dict[str, str] | None]:
    """The engine, language and voice the household's assistant speaks with.

    That is the preferred Assist pipeline's. Without one, Home Assistant's
    default engine is used (None), which may be a different voice.
    """
    if "assist_pipeline" not in hass.config.components:
        return None, None, None
    try:
        # From the module that defines it: the package does not export it.
        from homeassistant.components.assist_pipeline.pipeline import (  # noqa: PLC0415
            async_get_pipeline,
        )
    except ImportError:
        return None, None, None

    try:
        pipeline = async_get_pipeline(hass)
    except HomeAssistantError, KeyError:
        return None, None, None
    if not pipeline.tts_engine:
        return None, None, None
    options = {"voice": pipeline.tts_voice} if pipeline.tts_voice else None
    return pipeline.tts_engine, pipeline.tts_language, options


async def _speak(hass: HomeAssistant, ffmpeg: str, station: Station) -> bytes:
    """The sentence as samples; empty when there is nothing to speak it with.

    Raises when there is, and speaking fails.
    """
    if "tts" not in hass.config.components:
        return b""
    # Imported here: text-to-speech is optional, and absent on many installs.
    from homeassistant.components import tts  # noqa: PLC0415

    async with asyncio.timeout(SPEAK_TIMEOUT_S):
        engine, language, options = _voice(hass)
        # No engine to speak with is how many homes are set up, not a fault.
        if tts.async_resolve_engine(hass, engine) is None:
            return b""
        source = tts.generate_media_source_id(
            hass, tuned_reply(station), engine=engine, language=language, options=options
        )
        _, audio = await tts.async_get_media_source_audio(hass, source)
        samples = await _to_samples(ffmpeg, audio)
    if len(samples) > MAX_OPENING_MS * BYTES_PER_MS:
        return b""
    return samples


@dataclass(slots=True)
class _Openings:
    """Every station's opening, kept for as long as Home Assistant runs."""

    ready: dict[str, bytes | asyncio.Task[bytes]] = field(default_factory=dict)
    failed_at: dict[str, float] = field(default_factory=dict)  # name -> monotonic seconds
    warned: set[str] = field(default_factory=set)  # names whose failure was logged as a warning


def opening_for(hass: HomeAssistant, ffmpeg: str, station: Station) -> bytes:
    """The spoken opening for a station if it is ready, else silence for now."""
    openings: _Openings = hass.data.setdefault(_KEY, _Openings())
    ready = openings.ready
    name = station.display_name
    have = ready.get(name)
    if isinstance(have, bytes):
        return have
    if have is not None and not have.done():
        return b""  # being spoken now
    failed_at = openings.failed_at.get(name)
    if failed_at is not None and time.monotonic() - failed_at < RETRY_AFTER_S:
        return b""

    # Never tried, nothing to speak with last time, or failed a while ago: try,
    # without waiting for it.
    async def make() -> bytes:
        try:
            samples = await _speak(hass, ffmpeg, station)
        except (HomeAssistantError, TimeoutError, OSError, ValueError) as err:
            openings.failed_at[name] = time.monotonic()
            # Once at warning, so it is seen; after that the same news at debug.
            level = logging.DEBUG if name in openings.warned else logging.WARNING
            openings.warned.add(name)
            _LOGGER.log(level, "Could not speak the name of %s: %s", name, err)
            return b""
        openings.failed_at.pop(name, None)
        if samples:
            ready[name] = samples
        return samples

    task = hass.async_create_background_task(make(), f"{DOMAIN} opening {name}")
    # Home Assistant starts a task at once, so it may already be over.
    if not task.done():
        ready[name] = task
    have = ready.get(name)
    return have if isinstance(have, bytes) else b""
