"""Unit tests for `supernote.server.utils.ssrf`."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from aiohttp.resolver import DefaultResolver

from supernote.server.utils.ssrf import (
    PrivateAddressError,
    PublicAddressResolver,
    is_public_address,
    validate_public_host,
)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("::ffff:93.184.216.34", True),
        ("0.0.0.0", False),
        ("::", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("10.0.0.1", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("100.64.0.1", False),
        ("169.254.169.254", False),
        ("fe80::1%en0", False),
        ("::ffff:127.0.0.1", False),
        ("224.0.0.1", False),
        ("ff0e::1", False),
        ("64:ff9b::808:808", False),
        ("93.184.216.34%evil", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_address(address: str, expected: bool) -> None:
    """Only globally routable, non-multicast, non-reserved IPs are accepted."""
    assert is_public_address(address) is expected


@pytest.mark.parametrize(
    "host",
    [
        "arxiv.org",
        "93.184.216.34",
        "[2606:2800:220:1:248:1893:25c8:1946]",
    ],
)
def test_validate_public_host_allows_hostnames_and_public_ips(host: str) -> None:
    """Hostnames and public IP literals pass `validate_public_host`."""
    validate_public_host(host)


@pytest.mark.parametrize(
    "host",
    [
        "",
        "[]",
        "127.0.0.1",
        "[::1]",
        "[::ffff:127.0.0.1]",
        "[fe80::1%en0]",
        "169.254.169.254",
    ],
)
def test_validate_public_host_rejects_empty_and_private_ips(host: str) -> None:
    """Empty hosts and non-public IP literals raise `PrivateAddressError`."""
    with pytest.raises(PrivateAddressError):
        validate_public_host(host)


async def test_public_address_resolver_filters_private_addresses() -> None:
    """`PublicAddressResolver` keeps only public addresses from mixed DNS responses."""
    resolver = PublicAddressResolver()
    with patch.object(
        DefaultResolver,
        "resolve",
        new=AsyncMock(
            return_value=[
                {"host": "10.0.0.5", "port": 443},
                {"host": "93.184.216.34", "port": 443},
            ]
        ),
    ):
        results = await resolver.resolve("example.com", 443)
    await resolver.close()
    assert [r["host"] for r in results] == ["93.184.216.34"]


async def test_public_address_resolver_rejects_all_private_addresses() -> None:
    """`PublicAddressResolver` raises `PrivateAddressError` if no public IPs remain."""
    resolver = PublicAddressResolver()
    with (
        patch.object(
            DefaultResolver,
            "resolve",
            new=AsyncMock(return_value=[{"host": "169.254.169.254", "port": 443}]),
        ),
        pytest.raises(PrivateAddressError),
    ):
        await resolver.resolve("metadata.internal", 443)
    await resolver.close()
