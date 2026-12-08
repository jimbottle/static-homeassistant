"""Whether each speaker is playing Static, and putting it back after it drops off.

A speaker can drop off the network mid-stream, restart itself and come back
silent. A radio that was on should be on again, so this file watches each
tuned speaker and tunes it again when it returns.

It only does so when all of these hold:

- The speaker was playing Static when it went, as far as can be told: it was
  tuned here, or was seen playing a stream named "Static ...", and nobody has
  stopped it or played something else since.
- It came back within RESUME_WITHIN_S of first going. After longer than that,
  sound starting by itself would be a surprise and not a recovery. A speaker
  that flickers back for a moment and drops again is still gone.
- It has been back for SETTLE_S, long enough to take a request, and it is not
  already playing: one still playing Static never stopped, and one playing
  something else has been given it.
- It is not one that keeps dropping off just after it is put back. After
  SHORT_RESUMES_MAX resumes in a row that each lasted under SHORT_LISTEN_S,
  it is left off.

The resume is a fresh tune, so it lands on the live moment like any other.
It opens without the spoken name: nobody asked for a change of station.

What is known about a speaker lives in hass.data, one OnAir per speaker, so
it outlives a reload of the integration (saving the Configure screen, or
enabling one of its entities), as the speaker's stream does. It does not outlive a
restart, and is not meant to: after one, no stream is open, and taking every
speaker that comes back at startup for one that dropped off would start
Static by itself in every room.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Collection

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HassJob,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .const import DOMAIN
from .stream import UNLOADED_FOR_S

_LOGGER = logging.getLogger(__name__)

RESUME_WITHIN_S = 600  # a speaker gone longer than this, from when it first went, is left off
SETTLE_S = 5  # how long a speaker has to have been back before it is asked
GRACE_S = 20  # after a tune, how long "not playing yet" is not taken for "stopped"
SHORT_LISTEN_S = 60  # a resumed listen that ends sooner than this is a short one
SHORT_RESUMES_MAX = 3  # short resumes in a row after which a speaker is left off

ON_AIR_KEY = f"{DOMAIN}.on_air"  # speaker entity id -> its OnAir

_GONE = (STATE_UNAVAILABLE, STATE_UNKNOWN)
_PLAYING = ("playing", "buffering")
_OURS = "Static "  # how every station's stream names itself (stream.py's icy-name)


def _ours(title: object) -> bool:
    return bool(title) and str(title).startswith(_OURS)


class OnAir:
    """Whether one speaker is playing Static, and the watch that brings it back.

    The speaker's selector (select.py) attaches to it while it is loaded, to be
    told of a change and to do the tuning. Detached, it goes on watching.
    """

    def __init__(self, hass: HomeAssistant, speaker: str) -> None:
        self._hass = hass
        self._speaker = speaker
        self._retune: Callable[[], Awaitable[None]] | None = None
        self._changed: Callable[[], None] | None = None
        self._tuned_at = 0.0
        self._gone_at: float | None = None  # when it first went, while it is away
        self._resumed_at: float | None = None  # when a resume last tuned it
        self._short = 0  # resumed listens in a row that ended within SHORT_LISTEN_S
        self._resuming = False
        self._pending: CALLBACK_TYPE | None = None  # the resume, once it has settled
        self._looking: CALLBACK_TYPE | None = None  # the look when the grace ends
        self.on = False
        # Timers that a stopping Home Assistant may drop: nothing is resumed then.
        self._look_job = HassJob(self._look, cancel_on_shutdown=True)
        self._resume_job = HassJob(self._resume, cancel_on_shutdown=True)
        self._unwatch = async_track_state_change_event(hass, [speaker], self._speaker_changed)

    def attach(self, retune: Callable[[], Awaitable[None]], changed: Callable[[], None]) -> None:
        """retune puts the speaker back on its station; changed is told when `on` changes."""
        self._retune = retune
        self._changed = changed

    def detach(self, changed: Callable[[], None]) -> None:
        """The selector that attached with changed is going. What is known is kept."""
        if self._changed == changed:
            self._retune = None
            self._changed = None

    def starting(self) -> None:
        """The speaker is about to be handed a station: what it does meanwhile is not a stop.

        The look at the end of the grace is set now, so a hand-over that fails
        still ends with the speaker looked at again.
        """
        self._tuned_at = time.monotonic()
        self._cancel_look()
        self._looking = async_call_later(self._hass, GRACE_S, self._look_job)

    def tuned(self) -> None:
        """The speaker has just been handed a station."""
        now = time.monotonic()
        self._tuned_at = now
        self._gone_at = None
        if self._resuming:
            self._resumed_at = now
        else:
            self._resumed_at = None
            self._short = 0
        self._cancel_look()
        self._looking = async_call_later(self._hass, GRACE_S, self._look_job)
        self._set(True)

    def stop(self) -> None:
        """Stop watching, for good."""
        self._unwatch()
        self._cancel()
        self._cancel_look()

    def _set(self, on: bool) -> None:
        if on != self.on:
            self.on = on
            if self._changed is not None:
                self._changed()

    def _cancel(self) -> None:
        if self._pending is not None:
            self._pending()
            self._pending = None

    def _cancel_look(self) -> None:
        if self._looking is not None:
            self._looking()
            self._looking = None

    def _judge(self, state: State) -> None:
        """What a speaker that is here, and not just tuned, is doing now."""
        title = state.attributes.get("media_title")
        if state.state in _PLAYING and _ours(title):
            if not self.on:
                # Played again from its media card, or reconnected by itself.
                self._resumed_at = None
                self._short = 0
            self._set(True)
        elif state.state not in _PLAYING or title:
            self._set(False)  # someone stopped it, or put something else on

    @callback
    def _speaker_changed(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        now = time.monotonic()
        if new is None or new.state in _GONE:
            self._cancel()
            if self.on and self._gone_at is None:
                self._gone_at = now
                short = self._resumed_at is not None and now - self._resumed_at < SHORT_LISTEN_S
                self._short = self._short + 1 if short else 0
            return
        if self._gone_at is not None:
            if self._pending is not None:
                return  # back, and waiting to settle
            if now - self._gone_at > RESUME_WITHIN_S:
                self._gone_at = None
                self._set(False)
            elif self._short >= SHORT_RESUMES_MAX:
                _LOGGER.warning(
                    "%s keeps dropping off just after it is put back on Static, so it is "
                    "left off until it is tuned again",
                    self._speaker,
                )
                self._gone_at = None
                self._set(False)
            else:
                self._pending = async_call_later(self._hass, SETTLE_S, self._resume_job)
            return
        if now - self._tuned_at <= GRACE_S:
            return  # still starting
        self._judge(new)

    @callback
    def _look(self, _now: object) -> None:
        """The grace is over: a speaker stopped inside it, or that never started, is off."""
        self._looking = None
        if not self.on or self._gone_at is not None:
            return
        state = self._hass.states.get(self._speaker)
        if state is not None and state.state not in _GONE:
            self._judge(state)

    @callback
    def _resume(self, _now: object) -> None:
        self._pending = None
        state = self._hass.states.get(self._speaker)
        if state is None or state.state in _GONE:
            return
        gone_at, self._gone_at = self._gone_at, None
        if not self.on:
            return
        if gone_at is not None and time.monotonic() - gone_at > RESUME_WITHIN_S:
            self._set(False)
            return
        if state.state in _PLAYING:
            title = state.attributes.get("media_title")
            if title and not _ours(title):
                self._set(False)  # something else was put on as it came back
            return  # still playing Static: it never stopped
        if self._retune is None:
            return  # its selector is being reloaded, and has no station to hand it yet
        self._hass.async_create_task(self._tune_again(), f"static_radio resume {self._speaker}")

    async def _tune_again(self) -> None:
        if self._retune is None:
            return
        self._resuming = True
        try:
            await self._retune()
        except HomeAssistantError as err:
            _LOGGER.warning("Could not put %s back on Static: %s", self._speaker, err)
            self._set(False)
        finally:
            self._resuming = False


@callback
def on_air_for(hass: HomeAssistant, speaker: str) -> OnAir:
    """The OnAir of a speaker, made the first time it is asked for."""
    kept: dict[str, OnAir] = hass.data.setdefault(ON_AIR_KEY, {})
    if speaker not in kept:
        kept[speaker] = OnAir(hass, speaker)
    return kept[speaker]


@callback
def is_on_air(hass: HomeAssistant, speaker: str) -> bool:
    """Whether a speaker is playing Static, as far as can be told."""
    found: OnAir | None = hass.data.get(ON_AIR_KEY, {}).get(speaker)
    return found is not None and found.on


@callback
def forget_others(hass: HomeAssistant, keep: Collection[str]) -> None:
    """Stop watching every speaker that is not in keep."""
    kept: dict[str, OnAir] = hass.data.get(ON_AIR_KEY, {})
    for speaker in [s for s in kept if s not in keep]:
        kept.pop(speaker).stop()


@callback
def forget_after_unload(hass: HomeAssistant) -> None:
    """The entry has unloaded: forget every speaker if it is still unloaded a little later.

    A reload has the entry back by then, and keeps what is known. A removal or
    a switch-off does not.
    """

    @callback
    def look(_now: object) -> None:
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            forget_others(hass, ())

    # With Home Assistant stopping, all of it goes anyway.
    if hass.data.get(ON_AIR_KEY) and not hass.is_stopping:
        async_call_later(hass, UNLOADED_FOR_S, HassJob(look, cancel_on_shutdown=True))
