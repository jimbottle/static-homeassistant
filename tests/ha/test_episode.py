"""episode.py asks a show's host for an episode the way Static's guide says to.

The host is the harness's mock, serving a tone generated on the spot, and
names resolve through a table the test controls. Nothing reaches a network.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import PropertyMock, patch

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component
from pytest_homeassistant.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.static_radio.episode import (
    MAX_REDIRECTS,
    EpisodeRelayView,
    _byte_by_size,
    _from_this_machine,
    episode_opener,
)
from custom_components.static_radio.mp3seek import HEAD_BYTES, Mp3Info, plan_probe
from custom_components.static_radio.schedule import Episode
from custom_components.static_radio.station_audio import EpisodeFailedError, Source

FFMPEG = shutil.which("ffmpeg")
if FFMPEG is None and os.environ.get("CI"):
    raise RuntimeError("these tests need ffmpeg, and CI is meant to have it")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")

PUBLIC = "93.184.216.34"
V6 = "2606:2800:220:1:248:1893:25c8:1946"
NAMES = {
    "shows.example": [PUBLIC],
    "xn--bcher-kva.example": [PUBLIC],
    "both.example": [V6, PUBLIC],
    "count.example": ["93.184.216.35"],
    "inside.example": ["10.0.0.5"],
}
URL = "https://shows.example/one.mp3"
AT = f"https://{PUBLIC}/one.mp3"
TONE_MS = 20_000


@pytest.fixture(scope="module")
def tone() -> bytes:
    command = [
        FFMPEG or "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={TONE_MS / 1000}",
        "-b:a", "64k", "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1",
    ]  # fmt: skip
    return subprocess.run(  # noqa: S603
        command, capture_output=True, check=True, stdin=subprocess.DEVNULL, timeout=120
    ).stdout


@pytest.fixture(autouse=True)
def _names() -> Iterator[None]:
    async def resolve(_hass: HomeAssistant, host: str) -> list[str]:
        return NAMES.get(host, [host])

    with patch("custom_components.static_radio.feed._resolve", resolve):
        yield


def an_episode(url: str = URL) -> Episode:
    return Episode(
        episode_id="one", audio_url=url, duration_ms=TONE_MS, title="One", feed_title="A Show",
        episode_url="", feed_url="", image_url="", gain_db=0.0, is_bulletin=False,
        support_url=None, placement_id=None,
    )  # fmt: skip


def serve(
    mock: AiohttpClientMocker, at: str, data: bytes, *, ranges: bool = True, sized: bool = True
) -> None:
    """A host that answers Range the way real ones do, or ignores it.

    sized: whether its answer to a range says how big the whole file is.
    """

    async def answer(method: str, url: object, _data: object) -> AiohttpClientMockResponse:
        asked = mock.mock_calls[-1][3].get("Range")
        if not ranges or asked is None:
            return AiohttpClientMockResponse(method, url, response=data)
        first, _, last = asked.removeprefix("bytes=").partition("-")
        if int(first) >= len(data):
            return AiohttpClientMockResponse(
                method, url, status=416, headers={"Content-Range": f"bytes */{len(data)}"}
            )
        end = min(int(last), len(data) - 1) if last else len(data) - 1
        return AiohttpClientMockResponse(
            method, url, status=206, response=data[int(first) : end + 1],
            headers={"Content-Range": f"bytes {first}-{end}/{len(data) if sized else '*'}"},
        )  # fmt: skip

    mock.get(at, side_effect=answer)


async def read(hass: HomeAssistant, episode: Episode, start_ms: int) -> bytes:
    opener = episode_opener(hass, async_get_clientsession(hass), "0.0.0")
    source = await opener(episode, start_ms)
    assert source.chunks is not None
    return b"".join([chunk async for chunk in source.chunks])


async def test_from_the_top_is_one_plain_request(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    serve(aioclient_mock, AT, tone)
    assert await read(hass, an_episode(), 0) == tone
    assert aioclient_mock.call_count == 1
    sent = aioclient_mock.mock_calls[0][3]
    assert "Range" not in sent
    assert sent["Host"] == "shows.example"
    assert sent["User-Agent"] == "HomeAssistant-Static/0.0.0"
    assert sent["Accept-Language"] == "en"


async def test_a_second_or_less_in_starts_at_the_top_without_asking(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    serve(aioclient_mock, AT, tone)
    assert await read(hass, an_episode(), 1000) == tone
    assert aioclient_mock.call_count == 1


async def test_partway_in_reads_the_header_then_asks_from_the_right_byte(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    serve(aioclient_mock, AT, tone)
    got = await read(hass, an_episode(), 10_000)
    ranges = [call[3].get("Range") for call in aioclient_mock.mock_calls]
    assert ranges[0] == "bytes=0-32767"
    start = int(ranges[-1].removeprefix("bytes=").rstrip("-"))
    # Halfway through a constant-bitrate file is halfway through its bytes.
    assert start == pytest.approx(len(tone) / 2, rel=0.02)
    assert got == tone[start:]
    assert len(ranges) == 2


async def test_a_host_without_ranges_is_played_from_the_top(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    serve(aioclient_mock, AT, tone, ranges=False)
    assert await read(hass, an_episode(), 10_000) == tone
    assert "Range" not in aioclient_mock.mock_calls[-1][3]


async def test_redirects_are_followed_and_audio_url_itself_is_asked_each_time(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    counted = "https://count.example/r/shows.example/one.mp3"
    aioclient_mock.get(
        "https://93.184.216.35/r/shows.example/one.mp3", status=302, headers={"Location": URL}
    )
    serve(aioclient_mock, AT, tone)
    assert await read(hass, an_episode(counted), 0) == tone
    assert await read(hass, an_episode(counted), 0) == tone
    hosts = [call[3]["Host"] for call in aioclient_mock.mock_calls]
    assert hosts == ["count.example", "shows.example"] * 2


async def test_a_signed_redirect_is_asked_exactly_as_given(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    """A CDN signs its query: decoding %2F there makes it answer 403."""
    signed = f"{URL}?type=audio%2Fmpeg&sig=a%2Bb~c"
    aioclient_mock.get("https://93.184.216.35/r/one.mp3", status=302, headers={"Location": signed})
    serve(aioclient_mock, f"{AT}?type=audio%2Fmpeg&sig=a%2Bb~c", tone)
    assert await read(hass, an_episode("https://count.example/r/one.mp3"), 0) == tone
    asked = str(aioclient_mock.mock_calls[-1][1])
    assert asked.endswith("?type=audio%2Fmpeg&sig=a%2Bb~c"), asked


@pytest.mark.parametrize(
    "location",
    [
        "https://inside.example/one.mp3",
        "http://127.0.0.1:8123/api/",
        "file:///etc/passwd",
        "https://user:secret@shows.example/one.mp3",  # a name and password are not sent anywhere
    ],
)
async def test_a_redirect_into_the_house_fails_the_episode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, location: str
) -> None:
    aioclient_mock.get(AT, status=302, headers={"Location": location})
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(), 0)
    assert aioclient_mock.call_count == 1


@pytest.mark.parametrize(
    "location",
    ["http://[::1/one.mp3", "https://shows.example:abc/one.mp3"],
)
async def test_a_redirect_that_is_not_an_address_at_all_fails_the_episode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, location: str
) -> None:
    # Left as the ValueError it starts as, this would end the whole stream, and
    # a player that reconnects would ask the show's host again each time.
    aioclient_mock.get(AT, status=302, headers={"Location": location})
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(), 0)


@pytest.mark.parametrize(
    "audio_url",
    ["http://[::1/one.mp3", "https://shows.example:abc/one.mp3", "https://a\\b@c/one.mp3"],
)
@pytest.mark.parametrize("start_ms", [0, 600_000])
async def test_an_audio_url_that_is_not_an_address_fails_the_episode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, audio_url: str, start_ms: int
) -> None:
    # The schedule's own audioUrl, not a redirect: the same rule holds.
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(audio_url), start_ms)
    assert aioclient_mock.call_count == 0


async def test_a_redirect_loop_gives_up(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(AT, status=302, headers={"Location": URL})
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(), 0)
    assert aioclient_mock.call_count == MAX_REDIRECTS + 1


@pytest.mark.parametrize("status", [403, 404, 500, 503])
async def test_a_refusal_fails_the_episode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, status: int
) -> None:
    aioclient_mock.get(AT, status=status)
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(), 0)


async def test_a_dropped_connection_fails_the_episode(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.get(AT, exc=TimeoutError())
    with pytest.raises(EpisodeFailedError):
        await read(hass, an_episode(), 0)


# -- files that are not MP3s: ffmpeg seeks in them, through this machine ------------

M4A = b"\x00\x00\x00\x20ftypM4A " + bytes(range(256)) * 300  # an MP4's first bytes, then filler
M4A_URL = "https://shows.example/one.m4a"
M4A_AT = f"https://{PUBLIC}/one.m4a"


async def _relay(
    hass: HomeAssistant,
    hass_client_no_auth: ClientSessionGenerator,
    start_ms: int,
    url: str = M4A_URL,
) -> tuple[TestClient[Any, Any], str, Source]:
    """Open an episode ffmpeg has to seek in; give back the client, the relay's path, the source."""
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(EpisodeRelayView(hass, "0.0.0"))
    client = await hass_client_no_auth()
    opener = episode_opener(hass, async_get_clientsession(hass), "0.0.0")
    source = await opener(an_episode(url), start_ms)
    assert source.chunks is None
    assert source.url is not None
    assert source.url.startswith("http://127.0.0.1:")  # never the show's host
    return client, "/" + source.url.split("/", 3)[3], source


async def test_a_file_that_is_not_an_mp3_is_reached_through_this_machine_only(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, source = await _relay(hass, hass_client_no_auth, 600_000)
    assert source.seek_ms == 600_000

    # What ffmpeg does to seek: ask for a stretch from the middle.
    answer = await client.get(path, headers={"Range": "bytes=1000-1999"})
    assert answer.status == 206
    assert answer.headers["Content-Range"] == f"bytes 1000-1999/{len(M4A)}"
    assert await answer.read() == M4A[1000:2000]
    sent = aioclient_mock.mock_calls[-1][3]
    assert sent["Range"] == "bytes=1000-1999"
    assert sent["Host"] == "shows.example"  # audioUrl itself, each time
    assert sent["User-Agent"] == "HomeAssistant-Static/0.0.0"

    # Once ffmpeg is done, the address stops working.
    assert source.release is not None
    source.release()
    assert (await client.get(path)).status == 404


async def test_one_chance_frame_header_does_not_make_a_file_an_mp3(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    # Compressed audio holds four bytes that read as an MP3 frame header about
    # one time in three. Taken for an MP3, the file would be cut at a made-up
    # byte and its slot left silent.
    chance = M4A[:64] + b"\xff\xfb\x90\x00" + M4A[64:]
    assert isinstance(plan_probe(chance[:HEAD_BYTES], len(chance)), Mp3Info)
    serve(aioclient_mock, M4A_AT, chance)
    _client, _path, source = await _relay(hass, hass_client_no_auth, 600_000)
    assert source.seek_ms == 600_000


def _id3(size: int) -> bytes:
    """An ID3v2 tag's ten-byte header, saying that size bytes of tag follow it."""
    return b"ID3\x04\x00\x00" + bytes((size >> shift) & 0x7F for shift in (21, 14, 7, 0))


# Before the tone's first frame: an ID3 tag of this size, then this much that is no frame.
UNREADABLE = {
    # Cover art past the size mp3seek.py reads through, as MP3Seek.pm.
    "a tag too big to read past": (5 * 1024 * 1024, 0, 1),
    # More than the 8 KB searched for a frame: a second tag behind the first.
    "no frame where the tag ends": (100, 10_000, 1),
    "a tag longer than the first read, and no frame where it ends": (100_000, 10_000, 2),
}


@pytest.mark.parametrize("shape", UNREADABLE)
async def test_an_mp3_whose_header_cannot_be_read_is_joined_by_its_size(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes, shape: str
) -> None:
    # Played from its first byte, the listener would hear the top of the
    # episode in the live moment's place.
    tag, junk, header_reads = UNREADABLE[shape]
    data = _id3(tag) + bytes(tag) + bytes(junk) + tone
    serve(aioclient_mock, AT, data)

    got = await read(hass, an_episode(), 10_000)

    ranges = [call[3].get("Range") for call in aioclient_mock.mock_calls]
    assert len(ranges) == header_reads + 1
    # Halfway through the episode is halfway through the bytes after the tag.
    start = 10 + tag + (junk + len(tone)) // 2
    assert ranges[-1] == f"bytes={start}-"
    assert got == data[start:]


def test_a_place_by_size_needs_the_size_and_some_audio() -> None:
    assert _byte_by_size(110, 1110, 5_000, 10_000) == 610
    assert _byte_by_size(110, None, 5_000, 10_000) is None  # the host did not say
    assert _byte_by_size(110, 110, 5_000, 10_000) is None  # the tag is the whole file
    assert _byte_by_size(110, 1110, 5_000, 0) is None


@pytest.mark.parametrize(
    ("data", "sized", "header_reads"),
    [
        # No frame where the tag ends, and a host that does not say how big the file is.
        pytest.param(_id3(100) + bytes(10_000) + M4A[:50_000], False, 1, id="no size given"),
        # A size, but a tag that says the audio starts past the end of the file.
        pytest.param(_id3(100_000) + M4A[:50_000], True, 2, id="a tag longer than the file"),
    ],
)
async def test_a_tagged_file_with_no_size_to_go_by_is_left_to_ffmpeg(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
    data: bytes,
    sized: bool,
    header_reads: int,
) -> None:
    """Not from the top, all the same: ffmpeg finds the place, through the relay."""
    serve(aioclient_mock, AT, data, sized=sized)
    _client, _path, source = await _relay(hass, hass_client_no_auth, 600_000, URL)
    assert source.seek_ms == 600_000
    assert aioclient_mock.call_count == header_reads  # and nothing downloaded


async def test_a_tagged_file_from_the_top_is_not_asked_for_its_frames(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    """With nothing to skip there is no byte to work out, whatever the file is named."""
    data = _id3(100_000) + bytes(100_000) + tone
    serve(aioclient_mock, f"https://{PUBLIC}/one", data)
    assert await read(hass, an_episode("https://shows.example/one"), 0) == data
    ranges = [call[3].get("Range") for call in aioclient_mock.mock_calls]
    assert ranges == ["bytes=0-32767", None]


async def test_each_of_the_relays_requests_asks_audio_url_itself_and_follows_its_redirect(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """ffmpeg seeks with a request per stretch: every one is counted by the show's own host."""
    counted = "https://count.example/r/shows.example/one.m4a"
    aioclient_mock.get(
        "https://93.184.216.35/r/shows.example/one.m4a", status=302, headers={"Location": M4A_URL}
    )
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, _ = await _relay(hass, hass_client_no_auth, 600_000, url=counted)
    before = len(aioclient_mock.mock_calls)

    for first, last in ((1000, 1999), (60_000, 60_999)):
        answer = await client.get(path, headers={"Range": f"bytes={first}-{last}"})
        assert answer.status == 206
        assert await answer.read() == M4A[first : last + 1]
    calls = aioclient_mock.mock_calls[before:]
    assert [call[3]["Host"] for call in calls] == ["count.example", "shows.example"] * 2
    assert [call[3]["Range"] for call in calls] == ["bytes=1000-1999"] * 2 + [
        "bytes=60000-60999"
    ] * 2


async def test_a_redirect_into_the_house_is_refused_by_the_relay_too(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """The host answers honestly while it is looked over, then turns on the listener."""
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, _ = await _relay(hass, hass_client_no_auth, 600_000)
    aioclient_mock.clear_requests()
    aioclient_mock.get(M4A_AT, status=302, headers={"Location": "http://192.168.1.1/admin"})

    answer = await client.get(path, headers={"Range": "bytes=0-99"})

    assert answer.status == 502
    assert "Location" not in answer.headers
    # The house was not asked.
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [M4A_AT]


async def test_the_relay_knows_nothing_without_a_key(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    serve(aioclient_mock, M4A_AT, M4A)
    client, _, _ = await _relay(hass, hass_client_no_auth, 0)
    before = aioclient_mock.call_count
    assert (await client.get("/api/static_radio/episode/not-a-key")).status == 404
    assert aioclient_mock.call_count == before


@pytest.mark.parametrize(
    ("remote", "allowed"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("::ffff:127.0.0.1", True),
        ("192.168.1.20", False),  # the home network is not this machine
        ("172.30.32.2", False),
        ("93.184.216.34", False),
        ("", False),
        (None, False),
    ],
)
def test_only_this_machine_may_use_the_relay(remote: str | None, allowed: bool) -> None:
    request = SimpleNamespace(remote=remote, transport=None)
    assert _from_this_machine(request) is allowed  # type: ignore[arg-type]


def test_only_this_machine_may_use_the_relay_at_the_address_it_listens_on() -> None:
    """Home Assistant told to listen on one LAN address is called there, from there."""
    called = SimpleNamespace(get_extra_info=lambda _name: ("192.168.1.10", 8123))
    mine = SimpleNamespace(remote="192.168.1.10", transport=called)
    neighbor = SimpleNamespace(remote="192.168.1.20", transport=called)
    assert _from_this_machine(mine) is True  # type: ignore[arg-type]
    assert _from_this_machine(neighbor) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("server_host", "relay_host"),
    [
        (None, "127.0.0.1"),
        (["0.0.0.0", "::"], "127.0.0.1"),  # noqa: S104 - Home Assistant's default
        (["192.168.1.10"], "192.168.1.10"),
        (["::"], "[::1]"),
        (["fd00::10"], "[fd00::10]"),
    ],
)
async def test_the_relay_is_where_home_assistant_listens(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
    server_host: list[str] | None,
    relay_host: str,
) -> None:
    serve(aioclient_mock, M4A_AT, M4A)
    assert await async_setup_component(hass, "http", {})
    hass.http.server_host = server_host
    opener = episode_opener(hass, async_get_clientsession(hass), "0.0.0")
    source = await opener(an_episode(M4A_URL), 0)
    assert source.url is not None
    assert source.url.startswith(f"http://{relay_host}:{hass.http.server_port}/api/")


async def test_a_caller_from_elsewhere_gets_nothing_from_the_relay(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, _ = await _relay(hass, hass_client_no_auth, 600_000)
    before = aioclient_mock.call_count
    with patch.object(
        web.BaseRequest, "remote", new_callable=PropertyMock, return_value="192.168.1.20"
    ):
        answer = await client.get(path, headers={"Range": "bytes=0-99"})
    assert answer.status == 404
    assert aioclient_mock.call_count == before


class _CutResponse(AiohttpClientMockResponse):  # type: ignore[misc]
    """A host's answer that stops partway through its body."""

    def __init__(self, *args: Any, sent: bytes, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sent = sent

    @property
    def content(self) -> Any:
        sent = self._sent

        async def iter_chunked(_size: int) -> AsyncIterator[bytes]:
            yield sent
            raise aiohttp.ClientPayloadError("the host closed the connection")

        return SimpleNamespace(iter_chunked=iter_chunked)


async def test_a_host_that_stops_partway_cuts_the_relays_answer_short(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """Not a clean end, and nothing else written into the audio: ffmpeg sees a cut."""
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, source = await _relay(hass, hass_client_no_auth, 600_000)
    assert source.cut is not None
    assert not source.cut()
    aioclient_mock.clear_requests()
    whole = f"bytes 1000-{len(M4A) - 1}/{len(M4A)}"

    async def cut(method: str, url: object, _data: object) -> AiohttpClientMockResponse:
        return _CutResponse(
            method, url, status=206, sent=M4A[1000:5000],
            headers={"Content-Range": whole, "Content-Length": str(len(M4A) - 1000)},
        )  # fmt: skip

    aioclient_mock.get(M4A_AT, side_effect=cut)
    answer = await client.get(path, headers={"Range": "bytes=1000-"})
    assert answer.status == 206
    got = bytearray()
    async with asyncio.timeout(5):  # the connection ends at once, and does not hang
        with pytest.raises(aiohttp.ClientPayloadError):
            async for chunk in answer.content.iter_any():
                got += chunk
    assert bytes(got) == M4A[1000:5000]
    assert source.cut()  # the decoder is told, since ffmpeg would take it for the end


async def test_ffmpeg_hanging_up_is_not_a_cut(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client_no_auth: ClientSessionGenerator,
) -> None:
    """ffmpeg drops a connection whenever it seeks: that is not the host stopping short."""
    serve(aioclient_mock, M4A_AT, M4A)
    client, path, source = await _relay(hass, hass_client_no_auth, 600_000)
    answer = await client.get(path, headers={"Range": "bytes=0-"})
    assert answer.status == 206
    await answer.content.read(1000)
    answer.close()
    await asyncio.sleep(0.1)
    assert source.cut is not None
    assert not source.cut()


async def test_the_host_is_named_for_its_certificate_and_in_the_host_header(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    serve(aioclient_mock, AT, tone)
    session = async_get_clientsession(hass)
    asked: list[dict[str, Any]] = []
    request = session._request  # the harness puts its mock here

    async def recorded(method: str, url: Any, **options: Any) -> Any:
        asked.append(options)
        return await request(method, url, **options)

    object.__setattr__(session, "_request", recorded)  # as the harness itself sets it
    try:
        await read(hass, an_episode(), 0)
    finally:
        object.__setattr__(session, "_request", request)
    assert asked[0]["server_hostname"] == "shows.example"
    assert asked[0]["headers"]["Host"] == "shows.example"


@pytest.mark.parametrize(
    ("audio_url", "at", "host"),
    [
        # A name in another script goes out the one way a header can carry it.
        ("https://bücher.example/one.mp3", f"https://{PUBLIC}/one.mp3", "xn--bcher-kva.example"),
        (
            "https://[2606:4700::1111]:8443/one.mp3",
            "https://[2606:4700::1111]:8443/one.mp3",
            "[2606:4700::1111]:8443",
        ),
    ],
)
async def test_the_host_header_is_one_a_server_can_read(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes,
    audio_url: str, at: str, host: str,
) -> None:  # fmt: skip
    serve(aioclient_mock, at, tone)
    assert await read(hass, an_episode(audio_url), 0) == tone
    assert aioclient_mock.mock_calls[0][3]["Host"] == host


async def test_an_address_that_cannot_be_reached_gives_way_to_the_next(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    """A public IPv6 address with no IPv6 route out: the host's IPv4 address still works."""
    unreachable = aiohttp.ClientConnectorError(
        SimpleNamespace(host=V6, port=443, ssl=True),  # type: ignore[arg-type]
        OSError(101, "Network is unreachable"),
    )
    aioclient_mock.get(f"https://[{V6}]/one.mp3", exc=unreachable)
    serve(aioclient_mock, AT, tone)
    assert await read(hass, an_episode("https://both.example/one.mp3"), 0) == tone
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [f"https://[{V6}]/one.mp3", AT]


async def test_a_range_past_the_end_of_a_short_file_is_its_end_not_a_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, tone: bytes
) -> None:
    """The file is shorter than its header says: there is nothing left to play."""

    async def answer(method: str, url: object, _data: object) -> AiohttpClientMockResponse:
        asked = aioclient_mock.mock_calls[-1][3].get("Range")
        if asked == "bytes=0-32767":
            return AiohttpClientMockResponse(
                method, url, status=206, response=tone[:32768],
                headers={"Content-Range": f"bytes 0-32767/{len(tone)}"},
            )  # fmt: skip
        return AiohttpClientMockResponse(method, url, status=416)

    aioclient_mock.get(AT, side_effect=answer)
    assert await read(hass, an_episode(), 10_000) == b""
    assert aioclient_mock.call_count == 2


def _mp4(*boxes: tuple[bytes, int]) -> bytes:
    """An MP4's top-level boxes, each its name and the size it claims, as far as 64 KB."""
    made = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom"
    for kind, size in boxes:
        made += size.to_bytes(4) + kind + bytes(min(size, 32_000) - 8)
    return made + bytes(64 * 1024 - len(made))


async def test_an_mp4_with_its_index_at_the_end_from_a_host_without_ranges_is_not_downloaded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Through a pipe ffmpeg would read the whole file for its index and play none of it."""
    serve(aioclient_mock, M4A_AT, _mp4((b"free", 16), (b"mdat", 5_000_000)), ranges=False)
    with pytest.raises(EpisodeFailedError, match="index at its end"):
        await read(hass, an_episode(M4A_URL), 0)
    assert aioclient_mock.call_count == 1


async def test_an_mp4_with_its_index_first_from_a_host_without_ranges_plays_from_the_top(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    faststart = _mp4((b"moov", 2000), (b"mdat", 5_000_000))
    serve(aioclient_mock, M4A_AT, faststart, ranges=False)
    assert await read(hass, an_episode(M4A_URL), 600_000) == faststart
    assert "Range" not in aioclient_mock.mock_calls[-1][3]
