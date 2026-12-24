"""An episode's bytes, from the show's own host, starting at the live point.

Static's rule is that every listen is a normal download from the show's own
host, so the show's own stats count it. This file is where that download is
asked for, and it follows the guide's "Playing from the middle":

- audioUrl itself is requested every time, never the address it redirects to,
  and its redirects are followed as they come.
- A listen that starts partway through sends "Range: bytes=N-". For an MP3, N
  comes from the file's own header (mp3seek.py), read with one or two small
  ranged requests first, as the reference player's MP3Seek.pm does.
- An address ending in .mp3 with a second or less to skip starts at the top
  without asking.
- A file that is not an MP3 (MP4, M4A, WAV) has to be seeked in by something
  that understands it, which is ffmpeg: an MP4 keeps the index it cannot be
  played without anywhere in the file, often at the end. ffmpeg makes its own
  Range requests, and it makes them to this machine: the relay at the bottom
  of this file passes each one on to audioUrl and the answer back.
- An MP3 whose header mp3seek.py cannot read (a tag past 4 MB, or no frame
  where the tag ends) is joined by its size, as the reference's last resort,
  _seek_by_size in ProtocolHandler.pm: N is the live moment's share of the
  bytes after the tag. Started at byte 0 instead, the listener would hear
  the top of the episode in the live moment's place. Only when the host
  does not say how big the file is does ffmpeg find the place itself,
  through the relay. That is the last resort because ffmpeg reads an MP3
  from its first byte to seek in it.
- A host with no ranges is played from the top, as the guide says. The one
  file that cannot be is an MP4 with its index at the end, which needs a seek
  to the end and back: that one fails at once instead of being downloaded
  whole for no sound. A host that refuses the first ranged read (a 403 or a
  503, say) is treated as one with no ranges, and played from the top: the
  guide's own sample reads the file's size from that first answer and,
  finding none, asks again with no Range, whatever the answer's status.
  With nothing read, the check for an MP4's index cannot be made then.

The host belongs to a third party and can redirect anywhere, and Home
Assistant sits inside a home network. So every request made here, the relay's
included, goes through one function that holds each hop to the same rule as a
feed (feed.py): http and https URLs only, public IP addresses only, and the
connection goes to an IP address that was checked. ffmpeg is never given a
show's URL and never follows a redirect, because it would check neither.

Nothing is kept: bytes are passed on as they arrive. On the MP3 path no more
is read than the speaker takes, so the download runs at about the pace of the
listening. On the relay path ffmpeg reads ahead and opens a new request for
each seek, so a file with its index at the end costs a few requests and part
of a download that is dropped.
"""

from __future__ import annotations

import ipaddress
import secrets
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import NamedTuple

import aiohttp
from aiohttp import web
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.http import HomeAssistantView
from yarl import URL

from .api import request_headers
from .const import DOMAIN
from .feed import REDIRECTS, FeedRefusedError, as_written, checked_get
from .mp3seek import (
    HEAD_BYTES,
    Mp3Info,
    RangeRequest,
    byte_for,
    first_frame,
    id3_size,
    plan_probe,
)
from .schedule import Episode
from .station_audio import EpisodeFailedError, EpisodeUnplayableError, OpenEpisode, Source

MIN_SEEK_MS = 1000  # the reference starts at the top with a second or less to skip
# Frames in a row before a file with no ID3 tag is taken for an MP3. Four bytes
# that look like one frame header turn up by chance in a third of all files'
# first 8 KB of compressed audio; a real MP3's head holds a hundred or more.
MIN_MP3_FRAMES = 3
MAX_REDIRECTS = 8  # a show's measurement services can add several hops
CONNECT_TIMEOUT_S = 10
READ_TIMEOUT_S = 30  # between two reads; a whole episode takes as long as it plays
RELAY_URL = "/api/static_radio/episode/{key}"
# Home Assistant's own default for where it listens. Compared with, never bound to.
_EVERY_IPV4 = "0.0.0.0"  # noqa: S104

_CHUNK_BYTES = 32 * 1024
_MP3_NAMES = (".mp3",)
_BOX_BYTES = 8  # an MP4 box's size and name, ahead of what it holds
# ValueError: a redirect to something that is not an address at all, or a host
# name no lookup will take. Whatever a show's host sends, it fails that episode.
_FAILURES = (aiohttp.ClientError, TimeoutError, FeedRefusedError, OSError, ValueError)
_TIMEOUT = aiohttp.ClientTimeout(
    total=None, sock_connect=CONNECT_TIMEOUT_S, sock_read=READ_TIMEOUT_S
)
_RELAYS_KEY = f"{DOMAIN}.episode_relays"  # key -> the _Relay it stands for
# What of a host's answer ffmpeg needs in order to seek. Not its Content-Type:
# ffmpeg works out what a file is from the file, not from what a host calls it.
_PASSED_ON = ("Content-Range", "Content-Length", "Accept-Ranges")


def _total_bytes(response: aiohttp.ClientResponse) -> int | None:
    """The file's size, from a ranged answer's Content-Range."""
    _, _, total = response.headers.get("Content-Range", "").rpartition("/")
    return int(total) if total.isdigit() else None


async def _get(
    hass: HomeAssistant, session: aiohttp.ClientSession, url: str, headers: Mapping[str, str]
) -> aiohttp.ClientResponse:
    """Ask url, following its redirects by hand, each hop checked. The caller releases it."""
    target = as_written(url)
    for _ in range(MAX_REDIRECTS + 1):
        response = await checked_get(hass, session, target, headers, timeout=_TIMEOUT)
        location = response.headers.get("Location")
        if response.status not in REDIRECTS or not location:
            return response
        response.release()
        target = target.join(as_written(location))
    raise FeedRefusedError("too many redirects")


class _Host:
    """Asks a show's host for an episode, by the rules at the top of this file."""

    def __init__(self, hass: HomeAssistant, session: aiohttp.ClientSession, version: str) -> None:
        self._hass = hass
        self._session = session
        self._headers = request_headers(version)

    async def get(self, url: str, headers: Mapping[str, str]) -> aiohttp.ClientResponse:
        return await _get(self._hass, self._session, url, {**self._headers, **headers})

    async def ranged(self, url: str, start: int, length: int) -> _Read | None:
        """Up to length bytes of the file from start, or None when the host refuses.

        A host without ranges answers with the whole file. From start 0 its
        first bytes are just as good, and they are read all the same, so that
        open() can see what kind of file it is.
        """
        response = await self.get(url, {"Range": f"bytes={start}-{start + length - 1}"})
        try:
            ranges = response.status == HTTPStatus.PARTIAL_CONTENT
            if not ranges and (response.status != HTTPStatus.OK or start):
                return None
            # One read returns what has arrived so far, which over a real
            # network is often less than was asked for.
            data = b""
            while len(data) < length and (more := await response.content.read(length - len(data))):
                data += more
            return _Read(data, _total_bytes(response) if ranges else None, ranges)
        finally:
            response.release()

    async def chunks(self, url: str, at: int) -> AsyncIterator[bytes]:
        """The file's bytes from byte `at`, as they arrive."""
        response = None
        try:
            response = await self.get(url, {"Range": f"bytes={at}-"} if at else {})
            if at and response.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE:
                return  # the file is shorter than its header says: nothing is left of it
            if response.status not in (HTTPStatus.OK, HTTPStatus.PARTIAL_CONTENT):
                raise EpisodeFailedError(f"the host answered {response.status}")
            async for chunk in response.content.iter_chunked(_CHUNK_BYTES):
                yield chunk
        except _FAILURES as err:
            raise EpisodeFailedError(str(err) or type(err).__name__) from err
        finally:
            if response is not None:
                response.close()

    async def mp3_byte(
        self, episode: Episode, head: bytes, total: int | None, at_ms: int
    ) -> int | None:
        """Where in an MP3 at_ms is: 0 at the top, None when the file gives no way to tell."""
        if at_ms <= MIN_SEEK_MS:
            return 0
        info: Mp3Info | RangeRequest | None = plan_probe(head, total)
        if isinstance(info, RangeRequest):
            frames = await self.ranged(episode.audio_url, info.start, info.length)
            info = first_frame(frames.data, info.start, total) if frames else None
        if info is None:
            return _byte_by_size(id3_size(head), total, at_ms, episode.duration_ms)
        return byte_for(info, at_ms / 1000, episode.duration_ms / 1000)

    def relayed(self, url: str, seek_ms: int) -> Source:
        """An address on this machine that stands for url, for ffmpeg to seek in."""
        http = self._hass.http
        if http is None:
            raise EpisodeFailedError("Home Assistant's web server is not running")
        relays: dict[str, _Relay] = self._hass.data.setdefault(_RELAYS_KEY, {})
        key = secrets.token_urlsafe(24)
        relay = relays[key] = _Relay(url)
        scheme = "https" if http.ssl_certificate else "http"
        host = _relay_host(http.server_host)
        local = f"{scheme}://{host}:{http.server_port}{RELAY_URL.format(key=key)}"

        def release() -> None:
            relays.pop(key, None)

        return Source(url=local, seek_ms=seek_ms, release=release, cut=lambda: relay.cut)

    async def open(self, episode: Episode, start_ms: int) -> Source:
        url = episode.audio_url
        try:
            if URL(url).path.lower().endswith(_MP3_NAMES) and start_ms <= MIN_SEEK_MS:
                return Source(chunks=self.chunks(url, 0))
            head = await self.ranged(url, 0, HEAD_BYTES)
            if head is None or not head.ranges:  # no ranges: from the top
                if head is not None and _index_at_end(head.data):
                    raise EpisodeUnplayableError(
                        "the host does not answer Range requests, and the file keeps its "
                        "index at its end, so it cannot be played from the top"
                    )
                return Source(chunks=self.chunks(url, 0))
            if _is_mp3(head.data, head.total):
                at = await self.mp3_byte(episode, head.data, head.total, start_ms)
                if at is not None:
                    return Source(chunks=self.chunks(url, at))
                # A tag, no frame that can be read, and no size to go by. From
                # byte 0 this would be the top of the episode, not the live
                # moment, so ffmpeg is left to find the place.
        except _FAILURES as err:
            raise EpisodeFailedError(str(err) or type(err).__name__) from err
        return self.relayed(url, start_ms if start_ms > MIN_SEEK_MS else 0)


@dataclass(slots=True)
class _Relay:
    """An episode decoded through the relay: its audioUrl, and whether its host stopped partway."""

    url: str
    cut: bool = False


class _Read(NamedTuple):
    """The bytes a ranged request gave."""

    data: bytes
    total: int | None  # the file's size, when the host said
    ranges: bool  # False: the host ignored Range and answered from the first byte


def _is_mp3(head: bytes, total: int | None) -> bool:
    """Whether a file's first bytes are an MP3's, and not another format's by chance."""
    if head.startswith(b"ID3"):
        return True
    info = plan_probe(head, total)
    return isinstance(info, Mp3Info) and info.walked >= MIN_MP3_FRAMES


def _byte_by_size(audio_start: int, total: int | None, at_ms: int, duration_ms: int) -> int | None:
    """Where at_ms is by the file's size alone, as the reference's _seek_by_size.

    The share of the episode's published length that has gone by, taken of
    the bytes after the tag: right for a constant-bitrate file, close for the
    rest. None when the host did not say how big the file is, or the tag says
    the audio starts past its end.
    """
    if total is None or total <= audio_start or duration_ms <= 0:
        return None
    return audio_start + (total - audio_start) * at_ms // duration_ms


def _index_at_end(head: bytes) -> bool:
    """Whether an MP4's first bytes put its audio (mdat) before its index (moov).

    ffmpeg can play such a file only by reading to the end for the index and
    seeking back, which a pipe cannot do: from a host without ranges it would
    download the whole file and play none of it.
    """
    if head[4:8] != b"ftyp":
        return False
    at = 0
    while at + _BOX_BYTES <= len(head):
        size = int.from_bytes(head[at : at + 4])
        kind = head[at + 4 : at + 8]
        if kind == b"moov":
            return False
        if kind == b"mdat":
            return True
        if size == 1 and at + 16 <= len(head):  # a 64-bit size follows the name
            size = int.from_bytes(head[at + 8 : at + 16])
        if size < _BOX_BYTES:  # a box that runs to the end of the file, or not a box at all
            return False
        at += size
    return False


def _relay_host(bound: list[str] | None) -> str:
    """Where ffmpeg finds this machine's web server, as a URL's host.

    Home Assistant listens on every address unless http's server_host names
    some. The IPv6 wildcard on its own takes no IPv4 connections.
    """
    addresses = bound or [_EVERY_IPV4]
    if {_EVERY_IPV4, "127.0.0.1"} & set(addresses):
        return "127.0.0.1"
    if {"::", "::1"} & set(addresses):
        return "[::1]"
    return f"[{addresses[0]}]" if ":" in addresses[0] else addresses[0]


def episode_opener(
    hass: HomeAssistant, session: aiohttp.ClientSession, version: str
) -> OpenEpisode:
    """The one way an episode is asked for, with the rules at the top of this file."""
    return _Host(hass, session, version).open


def _ip(address: object) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """An IP address as text, with any zone and IPv4 mapping taken off; None if it is not one."""
    try:
        ip = ipaddress.ip_address(str(address or "").split("%")[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _from_this_machine(request: web.Request) -> bool:
    """A caller on this machine: from a loopback address, or from the address it called.

    Home Assistant told to listen on one address of this machine is reached
    there, and a connection from this machine to it comes from it too.
    """
    caller = _ip(request.remote)
    if caller is None:
        return False
    if caller.is_loopback:
        return True
    transport = request.transport
    called = transport.get_extra_info("sockname") if transport is not None else None
    return called is not None and caller == _ip(called[0])


async def _pass_on(
    relay: _Relay,
    request: web.Request,
    upstream: aiohttp.ClientResponse,
    response: web.StreamResponse,
) -> None:
    """Copy the host's answer to ffmpeg, after the status line has gone."""
    chunks = upstream.content.iter_chunked(_CHUNK_BYTES)
    while True:
        try:
            chunk = await anext(chunks)
        except StopAsyncIteration:
            return
        except _FAILURES:
            # The host stopped partway. ffmpeg is told by a cut connection,
            # and the decoder by the relay itself, because ffmpeg ends a short
            # file as if it were whole.
            relay.cut = True
            if request.transport is not None:
                request.transport.abort()
            return
        try:
            await response.write(chunk)
        except ConnectionError:
            return  # ffmpeg stopped reading: a seek, or the end of the slot


class EpisodeRelayView(HomeAssistantView):
    """Passes ffmpeg's requests for one episode on to its audioUrl, checked.

    Only this machine may ask, only with a key handed out for one episode
    being decoded right now, and the answer is never a redirect: the checking
    function follows those itself, and anything it will not follow becomes an
    error here.
    """

    requires_auth = False
    url = RELAY_URL
    name = "api:static_radio:episode"

    def __init__(self, hass: HomeAssistant, version: str) -> None:
        self._hass = hass
        self._headers = request_headers(version)

    async def get(self, request: web.Request, key: str) -> web.StreamResponse:
        relays: dict[str, _Relay] = self._hass.data.get(_RELAYS_KEY, {})
        relay = relays.get(key)
        if relay is None or not _from_this_machine(request):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        url = relay.url
        asked = {"Range": request.headers["Range"]} if "Range" in request.headers else {}
        try:
            upstream = await _get(
                self._hass, async_get_clientsession(self._hass), url, {**self._headers, **asked}
            )
        except _FAILURES:
            return web.Response(status=HTTPStatus.BAD_GATEWAY)
        try:
            if upstream.status in REDIRECTS:
                return web.Response(status=HTTPStatus.BAD_GATEWAY)
            response = web.StreamResponse(
                status=upstream.status,
                headers={k: upstream.headers[k] for k in _PASSED_ON if k in upstream.headers},
            )
            await response.prepare(request)
            await _pass_on(relay, request, upstream, response)
            return response
        except (*_FAILURES, ConnectionError):
            return web.Response(status=HTTPStatus.BAD_GATEWAY)
        finally:
            upstream.close()
