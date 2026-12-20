"""What a voice assistant can do with Static: tune it, and answer about it.

Four intents tune the speaker that was spoken to (tune.py does the work):

- StaticPlay comes back to the station that speaker was last on.
- StaticTune goes to the station named, by Static's own name for it.
- StaticNext and StaticPrevious move one place along the dial, which is a
  circle: next from the last station is the first.

Each answers with the station's name as Static writes it: every change of
station is announced (tuner.py). The stream then opens without saying it a
second time.

Four more answer questions and touch no audio:

- StaticStations names every station on the dial, in dial order, read from
  the schedule so a new station is named the day it appears.
- StaticWhatsOn says the station, the show and the episode, and mentions that
  the show has a Support link when it does.
- StaticSupportLink gives the show's Support link: spoken in a form that can
  be said aloud, and attached in full for an assistant that shows text.
- StaticSendSupportLink sends that link to the phone chosen on the Configure
  screen, as a notification that opens the show's Support page, and says so.
  With no phone chosen it reads the link out instead.

A question that names no station is about the station the speaker that was
spoken to is tuned to.

The three about a show also return the episode's page and the Support link as
whole addresses in the response's slots (episode_url, support_url). That is the
part of a reply an assistant with a language model receives, so it can pass on
the real link and not the shortened one that is spoken.

Static asks that the Support link be shown wherever now-playing is shown. A
speaker has no screen, so this is how the link reaches a listener who asks,
and how an assistant with a language model gets it to pass on. A community
bulletin never has a Support link.

Every reply is one sentence that ends in a period and never in a question
mark. The sentences that reach these intents are in sentences/en.yaml.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import probatio as vol
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import intent

from .const import CONF_NOTIFY_SERVICE, DOMAIN
from .coordinator import StaticCoordinator
from .feed import support_links
from .schedule import Episode, Station
from .tune import NOT_SET_UP, TuneError, async_tune, speaker_spoken_to, tuned_station
from .tuner import find_station, stations_reply, tuned_reply

INTENT_PLAY = "StaticPlay"
INTENT_TUNE = "StaticTune"
INTENT_NEXT = "StaticNext"
INTENT_PREVIOUS = "StaticPrevious"
INTENT_WHATS_ON = "StaticWhatsOn"
INTENT_SUPPORT_LINK = "StaticSupportLink"
INTENT_SEND_SUPPORT_LINK = "StaticSendSupportLink"
INTENT_STATIONS = "StaticStations"

SLOT_STATION = "station"
_SCHEMES = ("https://", "http://")

TITLE_MAX_CHARS = 120  # longest show name or episode title said, in characters
# What ends a sentence or a clause inside a title: a question or exclamation
# mark, a separator, an ellipsis, or a period with a space after it that
# follows two lowercase letters, a number, three capitals or a closing mark
# ("Live Well. Be Wise", "216. 1990", "the USA. Tonight", "(Part 2). Next";
# "Richard D. Wolff", "St. Louis" and "Version 3.5" keep theirs). One mark at
# a time, with nothing before it: a pattern that also took the spaces and
# commas around a mark read a long run of commas once from every place in
# it, 6 s for 16,000 characters.
_BREAK = re.compile(
    r"[?!¿¡‽\uff1f\uff01|•…]|\.{2,}"
    r"|(?:(?<=[a-zß-öø-ÿ]{2})|(?<=\d)|(?<=[A-Z]{3})|(?<=[*)\]\"'\u2019\u201d]))\.(?=\s)"
)
# Left off the end of a title, which is followed by a comma or the period.
_ENDS = " ,.:;-\u2013\u2014"


@callback
def async_setup_intents(hass: HomeAssistant) -> None:
    """Register the intents, once, when the integration is first loaded."""
    intent.async_register(hass, PlayHandler())
    intent.async_register(hass, TuneHandler())
    intent.async_register(hass, NextHandler())
    intent.async_register(hass, PreviousHandler())
    intent.async_register(hass, WhatsOnHandler())
    intent.async_register(hass, SupportLinkHandler())
    intent.async_register(hass, SendSupportLinkHandler())
    intent.async_register(hass, StationsHandler())


def spoken_link(url: str) -> str:
    """A web address as someone would read it out: no scheme, no www, no trailing slash.

    The query and fragment are left out too: tracking codes after a "?" are
    no use read aloud, and the whole address is in the response's slots.
    """
    url = re.split(r"[?#]", url, maxsplit=1)[0]
    for scheme in _SCHEMES:
        if url.lower().startswith(scheme):
            url = url[len(scheme) :]
            break
    if url.lower().startswith("www."):
        url = url[4:]
    return url.rstrip("/")


def _web(url: str) -> str | None:
    """The address if it is a web address, else None."""
    return url if url.lower().startswith(_SCHEMES) else None


def _plain(text: str) -> str:
    """A title made to sit inside a one-sentence reply that ends in a period.

    Shows write their own titles, so one can hold several sentences, a
    question, a "|" between parts, or hundreds of characters. Each break
    becomes a comma, the title loses the punctuation at its ends, and a long
    one is cut at a word.
    """
    parts = (part.strip(" ,") for part in _BREAK.split(" ".join(text.split())))
    text = ", ".join(part for part in parts if part).rstrip(_ENDS)
    if len(text) > TITLE_MAX_CHARS:
        cut = text[: TITLE_MAX_CHARS + 1]
        cut = cut.rsplit(" ", 1)[0] if " " in cut else cut[:TITLE_MAX_CHARS]
        text = cut.rstrip(_ENDS)
    return text


def _show(episode: Episode) -> str:
    """The show's name, as said in a reply."""
    return _plain(episode.feed_title) or "This show"


@dataclass(frozen=True, slots=True)
class _OnAir:
    """What a question was about, once the station has been worked out."""

    station: Station
    episode: Episode
    support_url: str | None


class _StaticHandler(intent.IntentHandler):
    """Shared by the three that answer: find the station, then what is live on it."""

    @property
    def slot_schema(self) -> dict[Any, Any]:
        return {vol.Optional(SLOT_STATION): cv.string}

    def _reply(
        self, intent_obj: intent.Intent, sentence: str, on_air: _OnAir | None = None
    ) -> intent.IntentResponse:
        """One spoken sentence, with the show's links attached when there is a show."""
        response: intent.IntentResponse = intent_obj.create_response()
        response.async_set_speech(sentence)
        if on_air is not None:
            links = {
                "episode_url": _web(on_air.episode.episode_url),
                "support_url": on_air.support_url,
            }
            # Home Assistant keeps these slots in the result a language model
            # is given, and drops the card.
            response.async_set_speech_slots({k: v for k, v in links.items() if v})
        return response

    async def _on_air(self, intent_obj: intent.Intent) -> _OnAir | str:
        """What is on the station asked about, or the sentence to say instead."""
        hass = intent_obj.hass
        slots = self.async_validate_slots(intent_obj.slots)
        loaded = hass.config_entries.async_loaded_entries(DOMAIN)
        if not loaded:
            return NOT_SET_UP
        coordinator: StaticCoordinator = loaded[0].runtime_data

        said = slots.get(SLOT_STATION, {}).get("value")
        if said:
            station = find_station(coordinator.data.stations, str(said))
            if station is None:
                # Only Static's own names are stations; say what they are.
                return stations_reply(coordinator.data.stations)
        else:
            # No station named: the one this speaker is tuned to, if it can be told.
            try:
                station = tuned_station(hass, speaker_spoken_to(intent_obj, on_static=True))
            except TuneError:
                station = None
            if station is None:
                return "Say which Static station, for example Static News."
        found = coordinator.live(station.station_id)
        if found is None:
            return "Static's schedule is not available right now."

        links = await support_links(hass)
        link = await links.for_episode(found.episode, coordinator.schedule_has_links)
        return _OnAir(station, found.episode, link)


class _TuneHandler(intent.IntentHandler):
    """Shared by the four that tune: do it on the speaker spoken to, and name the station."""

    by = 0  # places along the dial: 1 for next, -1 for previous

    @property
    def slot_schema(self) -> dict[Any, Any]:
        return {vol.Optional(SLOT_STATION): cv.string}

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        hass = intent_obj.hass
        slots = self.async_validate_slots(intent_obj.slots)
        said = slots.get(SLOT_STATION, {}).get("value")
        response: intent.IntentResponse = intent_obj.create_response()
        try:
            # Next and previous move what is already playing; play and tune start sound.
            speaker = speaker_spoken_to(intent_obj, on_static=self.by != 0)
            # The reply names the station, so the stream does not say it again.
            station = await async_tune(
                hass, speaker, name=str(said) if said else None, by=self.by, say=False
            )
        except TuneError as err:
            response.async_set_speech(str(err))
        except HomeAssistantError:
            response.async_set_speech("Static could not be started on that speaker.")
        else:
            response.async_set_speech(tuned_reply(station))
        return response


class PlayHandler(_TuneHandler):
    """Plays Static on the speaker spoken to, on the station it was last on."""

    intent_type = INTENT_PLAY
    description = (
        "Starts Static Radio, a live radio service, on the speaker that was spoken to, "
        "on the station that speaker was last tuned to. Static is live: it cannot be "
        "paused, rewound or skipped."
    )


class TuneHandler(_TuneHandler):
    """Tunes the speaker spoken to, to the station named."""

    intent_type = INTENT_TUNE
    description = (
        "Tunes the speaker that was spoken to, to a Static Radio station, live. Give the "
        "station's own name, such as News, Nature or Sleep."
    )


class NextHandler(_TuneHandler):
    """Moves the speaker spoken to one station along the dial."""

    intent_type = INTENT_NEXT
    by = 1
    description = "Tunes the speaker that was spoken to, to the next Static Radio station."


class PreviousHandler(_TuneHandler):
    """Moves the speaker spoken to one station back along the dial."""

    intent_type = INTENT_PREVIOUS
    by = -1
    description = "Tunes the speaker that was spoken to, to the previous Static Radio station."


class StationsHandler(intent.IntentHandler):
    """Names every station on Static's dial."""

    intent_type = INTENT_STATIONS
    description = (
        "Lists every Static Radio station, by Static's own names, in the order of "
        "Static's dial. Use this when asked what stations Static has."
    )

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        response: intent.IntentResponse = intent_obj.create_response()
        loaded = intent_obj.hass.config_entries.async_loaded_entries(DOMAIN)
        if not loaded:
            response.async_set_speech(NOT_SET_UP)
            return response
        coordinator: StaticCoordinator = loaded[0].runtime_data
        response.async_set_speech(stations_reply(coordinator.data.stations))
        return response


class WhatsOnHandler(_StaticHandler):
    """Says what is on a station."""

    intent_type = INTENT_WHATS_ON
    description = (
        "Says what is playing right now on a Static Radio station: the show and the "
        "episode. Give the station's name, such as News, Nature or Sleep. The result's "
        "speech_slots hold episode_url, the episode's page, and support_url, the show's "
        "Support link, when there is one; show them together, the second labeled Support."
    )

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        on_air = await self._on_air(intent_obj)
        if isinstance(on_air, str):
            return self._reply(intent_obj, on_air)
        name = on_air.station.display_name
        episode = on_air.episode
        if episode.is_bulletin:
            return self._reply(
                intent_obj, f"Static {name} is playing a community bulletin.", on_air
            )
        playing = ", ".join(
            part for part in (_plain(episode.feed_title), _plain(episode.title)) if part
        )
        sentence = f"Static {name} is playing {playing or 'a show with no title'}"
        if on_air.support_url:
            sentence += ", and the show has a Support link"
        return self._reply(intent_obj, sentence + ".", on_air)


class SupportLinkHandler(_StaticHandler):
    """Gives the Support link of the show on a station."""

    intent_type = INTENT_SUPPORT_LINK
    description = (
        "Gives the Support link for the show playing right now on a Static Radio "
        "station: the page where a listener can support the people who make the show. "
        "Give the station's name. The whole link is support_url in the result's "
        "speech_slots; pass that on exactly, labeled Support."
    )

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        on_air = await self._on_air(intent_obj)
        if isinstance(on_air, str):
            return self._reply(intent_obj, on_air)
        name = on_air.station.display_name
        if on_air.episode.is_bulletin:
            return self._reply(
                intent_obj,
                f"Static {name} is playing a community bulletin, which has no Support link.",
                on_air,
            )
        show = _show(on_air.episode)
        if on_air.support_url is None:
            return self._reply(intent_obj, f"{show} has no Support link.", on_air)
        response = self._reply(
            intent_obj, f"You can support {show} at {spoken_link(on_air.support_url)}.", on_air
        )
        # The whole address, for an assistant that shows text or passes it on.
        response.async_set_card("Support", on_air.support_url)
        return response


class SendSupportLinkHandler(_StaticHandler):
    """Sends the Support link of the show on a station to the listener's phone."""

    intent_type = INTENT_SEND_SUPPORT_LINK
    description = (
        "Sends the Support link for the show playing right now on a Static Radio "
        "station to the listener's phone as a notification. Give the station's name. "
        "Use this only when the listener asks for the link to be sent."
    )

    async def async_handle(self, intent_obj: intent.Intent) -> intent.IntentResponse:
        on_air = await self._on_air(intent_obj)
        if isinstance(on_air, str):
            return self._reply(intent_obj, on_air)
        name = on_air.station.display_name
        if on_air.episode.is_bulletin:
            return self._reply(
                intent_obj,
                f"Static {name} is playing a community bulletin, which has no Support link.",
                on_air,
            )
        show = _show(on_air.episode)
        link = on_air.support_url
        if link is None:
            return self._reply(intent_obj, f"{show} has no Support link.", on_air)

        hass = intent_obj.hass
        entry = hass.config_entries.async_loaded_entries(DOMAIN)[0]
        phone = entry.options.get(CONF_NOTIFY_SERVICE)
        if not phone or not hass.services.has_service("notify", phone):
            return self._reply(
                intent_obj,
                f"No phone is set up for Static links, but you can support {show} "
                f"at {spoken_link(link)}.",
                on_air,
            )
        try:
            await hass.services.async_call(
                "notify",
                phone,
                {
                    "title": f"Support {show}",
                    "message": f"Support: {link}",
                    # Tapping the notification opens the show's Support page,
                    # on Android (clickAction) and on iOS (url).
                    "data": {"clickAction": link, "url": link},
                },
                blocking=True,
            )
        except HomeAssistantError, vol.Invalid:
            # A phone that cannot be reached, or an action that takes other
            # fields: the listener still gets the link, read out.
            return self._reply(
                intent_obj,
                f"I could not send it to your phone, but you can support {show} "
                f"at {spoken_link(link)}.",
                on_air,
            )
        return self._reply(intent_obj, f"I sent the Support link for {show} to your phone.", on_air)
