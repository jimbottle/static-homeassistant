"""Asks a show's own host for its RSS feed, carefully.

support.py reads a show's Support link from its feed when the schedule carries
none. The feed's address comes from Static's schedule and its host belongs to
a third party, who can answer with a redirect to anywhere. Home Assistant sits
inside a home network, so this file is the one place a feed is requested, and
it keeps four rules:

- Only http and https URLs, and only hosts that resolve to public IP
  addresses. A host that resolves to this machine, the home network, a
  link-local or a cloud metadata IP address is not asked, on the first request
  or after any redirect.
- The connection goes to an IP address that was checked, not to whatever the
  name resolves to a moment later. Every one the name resolves to is checked,
  and they are tried in turn until one connects.
- Redirects are followed by hand, a few at most, each one checked the same way.
- Only the start of the feed is read: up to the first episode or 256 KB,
  whichever comes first, inside one time limit for the whole exchange.

episode.py asks a show's host for audio through the same checked_get.

It also keeps the one SupportLinks for the life of Home Assistant, so the
once-a-day floor on each feed survives a reload.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
from collections.abc import Mapping
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration
from yarl import URL

from .api import Fetch, Response, log_request
from .const import DOMAIN
from .support import CHANNEL_MAX_BYTES, SupportLinks

FEED_TIMEOUT_S = 20  # for the whole exchange, redirects included
MAX_REDIRECTS = 5
REDIRECTS = frozenset({301, 302, 303, 307, 308})
_CHUNK_BYTES = 16 * 1024
_FIRST_ITEM = b"<item"

# NAT64: an IPv4 address in the last 32 bits, reached through the network's
# translator. It is as public as the IPv4 address it carries.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# IPv4-translated (SIIT), the same idea: as public as the IPv4 address it carries.
_V4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
# IPv4-compatible IPv6 (deprecated): ::7f00:1 is 127.0.0.1 over a tunnel.
_V4_COMPATIBLE = ipaddress.ip_network("::/96")
# A connection that never got as far as the host: the next address may.
_UNREACHABLE = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)

_SUPPORT_KEY = f"{DOMAIN}.support"


class FeedRefusedError(Exception):
    """The URL, or the IP address its host resolves to, is not one this integration will ask."""


def is_public(address: str) -> bool:
    """True for an IP address on the public internet."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64 or ip in _V4_TRANSLATED:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif (
            ip.sixtofour is not None
            or ip.teredo is not None
            or ip in _V4_COMPATIBLE
            or ip.is_site_local
        ):
            return False
    return ip.is_global and not ip.is_multicast


async def _resolve(hass: HomeAssistant, host: str) -> list[str]:
    """Every IP address a host name resolves to. A literal IP address resolves to itself."""
    found = await hass.loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in found]


def as_written(address: str) -> URL:
    """A URL exactly as the host wrote it.

    Hosts sign their redirects (libsyn's CDN puts type=audio%2Fmpeg inside the
    signed query), and yarl's default decodes %2F to /, which the host then
    answers with 403. An address with spaces or other characters a URL cannot
    carry is not already encoded, so that one is encoded here.
    """
    if address.isascii() and address.isprintable() and " " not in address:
        return URL(address, encoded=True)
    return URL(address)


async def public_addresses(hass: HomeAssistant, host: str) -> list[str]:
    """Every IP address the host resolves to, in order. Refuses unless all of them are public."""
    try:
        addresses = await _resolve(hass, host)
    except OSError as err:
        raise FeedRefusedError(f"{host} does not resolve") from err
    if not addresses or not all(is_public(address) for address in addresses):
        raise FeedRefusedError(f"{host} is not a public address")
    return addresses


async def checked_get(
    hass: HomeAssistant,
    session: aiohttp.ClientSession,
    url: URL,
    headers: Mapping[str, str],
    **options: Any,
) -> aiohttp.ClientResponse:
    """One GET of url at a checked IP address, its redirect not followed. The caller releases it.

    The addresses are tried in the order the name resolves to them, moving on
    only when one cannot be connected to: a machine with a public IPv6 address
    and no working IPv6 route still reaches a host that has both. The host is
    named in the Host header and, over https, for the certificate check.
    options go to session.get as they are (episode.py gives its timeout).
    """
    if url.scheme not in ("http", "https") or not url.raw_host or url.user or url.password:
        raise FeedRefusedError("not a plain web address")
    name = url.raw_host
    *first, last = await public_addresses(hass, name)
    sent = {**headers, "Host": url.host_port_subcomponent or name}
    log_request(url, sent)

    async def at(address: str) -> aiohttp.ClientResponse:
        return await session.get(
            url.with_host(address),
            headers=sent,
            allow_redirects=False,
            server_hostname=name if url.scheme == "https" else None,
            **options,
        )

    for address in first:
        with contextlib.suppress(*_UNREACHABLE):
            return await at(address)
    return await at(last)


async def _read_start(response: aiohttp.ClientResponse) -> bytes:
    """The feed up to its first episode, or CHANNEL_MAX_BYTES of it."""
    start = b""
    async for chunk in response.content.iter_chunked(_CHUNK_BYTES):
        # Look again from a few bytes back, in case the tag straddles two chunks.
        seen = max(0, len(start) - len(_FIRST_ITEM))
        start += chunk
        if len(start) >= CHANNEL_MAX_BYTES or _FIRST_ITEM in start[seen:]:
            break
    return start[:CHANNEL_MAX_BYTES]


def feed_fetch(hass: HomeAssistant, session: aiohttp.ClientSession) -> Fetch:
    """The one GET support.py asks for, with the rules at the top of this file."""

    async def one_hop(url: URL, headers: Mapping[str, str]) -> Response | URL:
        """Request one URL. A Response to return, or the URL it redirects to."""
        async with await checked_get(hass, session, url, headers) as response:
            location = response.headers.get("Location")
            if response.status in REDIRECTS and location:
                return url.join(as_written(location))
            return Response(response.status, dict(response.headers), await _read_start(response))

    async def fetch(url: str, headers: Mapping[str, str]) -> Response:
        target = as_written(url)
        async with asyncio.timeout(FEED_TIMEOUT_S):
            for _ in range(MAX_REDIRECTS + 1):
                answer = await one_hop(target, headers)
                if isinstance(answer, Response):
                    return answer
                target = answer
        raise FeedRefusedError("too many redirects")

    return fetch


async def support_links(hass: HomeAssistant) -> SupportLinks:
    """The Support link lookup, made once and kept while Home Assistant runs."""
    links: SupportLinks | None = hass.data.get(_SUPPORT_KEY)
    if links is None:
        integration = await async_get_integration(hass, DOMAIN)
        links = SupportLinks(
            feed_fetch(hass, async_get_clientsession(hass)), str(integration.version)
        )
        hass.data[_SUPPORT_KEY] = links
    return links
