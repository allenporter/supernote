"""SSRF-hardened DNS resolution and public IP validation for outbound HTTP fetches.

Provides `is_public_address`, `validate_public_host`, `PrivateAddressError`,
and `PublicAddressResolver` (an `aiohttp` `AbstractResolver`) so outbound
server-side fetches (such as OAuth Client ID Metadata Documents or server-side
URL fetches) reject loopback, LAN, link-local, multicast, reserved, and cloud
metadata targets.

Note: `aiohttp.TCPConnector` bypasses its `resolver` for IP literals. Callers
must pair `PublicAddressResolver` with `validate_public_host` on the initial
URL host and on every redirect target (using `allow_redirects=False`).
"""

from __future__ import annotations

import ipaddress
import socket

from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver

__all__ = [
    "PrivateAddressError",
    "PublicAddressResolver",
    "is_public_address",
    "validate_public_host",
]


class PrivateAddressError(OSError):
    """A host resolved only to special-use or non-public addresses."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def is_public_address(address: str) -> bool:
    """Return True iff `address` is a globally routable, non-multicast, non-reserved IP."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return _is_public_ip(ip)


def validate_public_host(host: str) -> None:
    """Reject an empty host or non-public literal IP; hostnames pass through to DNS."""
    cleaned = host.strip("[]")
    if not cleaned:
        raise PrivateAddressError("host is empty")
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return
    if not _is_public_ip(ip):
        raise PrivateAddressError(f"{cleaned} is not a public address")


class PublicAddressResolver(AbstractResolver):
    """Resolves hostnames to public addresses only, so the address checked is the one used.

    Because `aiohttp.TCPConnector` skips resolver lookups for IP literals, pair
    this resolver with `validate_public_host` on the initial URL and on every
    redirect target (with `allow_redirects=False`).
    """

    def __init__(self) -> None:
        self._resolver = DefaultResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        results = await self._resolver.resolve(host, port, family)
        public = [result for result in results if is_public_address(result["host"])]
        if not public:
            raise PrivateAddressError(f"{host} does not resolve to a public address")
        return public

    async def close(self) -> None:
        await self._resolver.close()
