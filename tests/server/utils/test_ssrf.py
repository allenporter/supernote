"""Unit tests for `supernote.server.utils.ssrf`."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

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
        ("127.0.0.1", False),
        ("::1", False),
        ("10.0.0.1", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("::ffff:127.0.0.1", False),
        ("224.0.0.1", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_address(address: str, expected: bool) -> None:
    """Only globally routable, non-multicast, non-reserved IPs are accepted."""
    assert is_public_address(address) is expected


def test_validate_public_host_rejects_private_ip_literals_and_allows_hostnames() -> (
    None
):
    """Private IP literals raise `PrivateAddressError`; public IPs and hostnames pass."""
    validate_public_host("arxiv.org")
    validate_public_host("93.184.216.34")
    with pytest.raises(PrivateAddressError):
        validate_public_host("127.0.0.1")
    with pytest.raises(PrivateAddressError):
        validate_public_host("[::1]")
    with pytest.raises(PrivateAddressError):
        validate_public_host("169.254.169.254")


async def test_public_address_resolver_filters_private_and_rejects_all_private() -> (
    None
):
    """`PublicAddressResolver` filters out private IPs and raises if none remain."""
    resolver = PublicAddressResolver()
    with patch.object(
        resolver._resolver,
        "resolve",
        new=AsyncMock(
            return_value=[
                {"host": "10.0.0.5", "port": 443},
                {"host": "93.184.216.34", "port": 443},
            ]
        ),
    ):
        results = await resolver.resolve("example.com", 443)
        assert [r["host"] for r in results] == ["93.184.216.34"]

    with (
        patch.object(
            resolver._resolver,
            "resolve",
            new=AsyncMock(return_value=[{"host": "169.254.169.254", "port": 443}]),
        ),
        pytest.raises(PrivateAddressError),
    ):
        await resolver.resolve("metadata.internal", 443)

    await resolver.close()
