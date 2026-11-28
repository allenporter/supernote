"""SSRF-hardened DNS resolution and public IP validation for outbound HTTP fetches.

Provides `is_public_address`, `validate_public_host`, `PrivateAddressError`,
and `PublicAddressResolver` (an `aiohttp` `AbstractResolver`) so outbound
server-side fetches (such as OAuth Client ID Metadata Documents and
`upload_from_url`) pin DNS resolution to globally routable, non-multicast,
non-reserved IP addresses and never connect to loopback, LAN, link-local, or
cloud metadata endpoints.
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


def is_public_address(address: str) -> bool:
    """Return True iff `address` is a globally routable, non-multicast, non-reserved IP."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def validate_public_host(host: str) -> None:
    """Reject a literal IP host if it is not a public address (hostnames pass through to DNS)."""
    cleaned = host.strip("[]")
    try:
        ipaddress.ip_address(cleaned.split("%", 1)[0])
    except ValueError:
        return
    if not is_public_address(cleaned):
        raise PrivateAddressError(f"{cleaned} is not a public address")


class PublicAddressResolver(AbstractResolver):
    """Resolves hosts to public addresses only, so the address checked is the one used."""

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
