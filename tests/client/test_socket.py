"""Tests for supernote.client.socket module."""

import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from supernote.client.socket import SupernoteSocketClient
from supernote.models.socket import (
    BaseSocketMessageData,
    SocketHandshakeParams,
    SocketIoEvent,
    SocketMessageData,
)


@pytest.fixture
def socket_client() -> SupernoteSocketClient:
    """Return a SupernoteSocketClient pointed at a local test host."""
    return SupernoteSocketClient("http://localhost:8080")


@pytest.fixture
def handshake_params() -> SocketHandshakeParams:
    """Return sample signed handshake parameters."""
    return SocketHandshakeParams(
        token="raw-jwt-access-token-secret",
        type="ANDROID",
        random="1700000000000",
        sign="hmac-signature-secret-value",
    )


async def _collect_messages(
    client: SupernoteSocketClient,
) -> list[BaseSocketMessageData]:
    return [msg async for msg in client.messages()]


async def test_socket_connect_debug_log_omits_token_and_sign(
    socket_client: SupernoteSocketClient,
    handshake_params: SocketHandshakeParams,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify SupernoteSocketClient.connect logs host/type and omits token and sign."""
    with (
        patch.object(
            socket_client._sio, "connect", new_callable=AsyncMock
        ) as mock_connect,
        caplog.at_level(logging.DEBUG, logger="supernote.client.socket"),
    ):
        await socket_client.connect(handshake_params)

    mock_connect.assert_awaited_once_with(
        "http://localhost:8080/?token=raw-jwt-access-token-secret&type=ANDROID&random=1700000000000&sign=hmac-signature-secret-value",
        socketio_path="socket.io",
        transports=["polling", "websocket"],
        wait_timeout=10,
    )
    assert "http://localhost:8080" in caplog.text
    assert "type=ANDROID" in caplog.text
    assert "raw-jwt-access-token-secret" not in caplog.text
    assert "hmac-signature-secret-value" not in caplog.text


async def test_messages_exits_promptly_on_server_disconnect(
    socket_client: SupernoteSocketClient,
) -> None:
    """Verify a blocked messages() consumer terminates promptly on server disconnect."""
    await socket_client._sio._trigger_event("connect", "/")
    assert socket_client.is_connected

    consumer = asyncio.create_task(_collect_messages(socket_client))
    await asyncio.sleep(0)
    assert not consumer.done()

    await socket_client._sio._trigger_event("disconnect", "/")

    received = await asyncio.wait_for(consumer, timeout=1.0)
    assert received == []
    assert not socket_client.is_connected


async def test_messages_exits_promptly_on_client_disconnect(
    socket_client: SupernoteSocketClient,
) -> None:
    """Verify a blocked messages() consumer terminates when disconnect() is called directly."""
    await socket_client._sio._trigger_event("connect", "/")

    consumer = asyncio.create_task(_collect_messages(socket_client))
    await asyncio.sleep(0)
    assert not consumer.done()

    with patch.object(socket_client._sio, "disconnect", new_callable=AsyncMock):
        await socket_client.disconnect()

    received = await asyncio.wait_for(consumer, timeout=1.0)
    assert received == []
    assert not socket_client.is_connected


async def test_messages_yields_queued_messages_before_disconnect_exit(
    socket_client: SupernoteSocketClient,
) -> None:
    """Verify messages queued before disconnect are yielded in order before messages() exits."""
    await socket_client._sio._trigger_event("connect", "/")

    first = SocketMessageData(code="200", msg="first", msg_type="FILE-SYN")
    second = SocketMessageData(code="200", msg="second", msg_type="FILE-SYN")
    await socket_client._sio._trigger_event(
        SocketIoEvent.SERVER_MESSAGE.value, "/", first.to_json()
    )
    await socket_client._sio._trigger_event(
        SocketIoEvent.SERVER_MESSAGE.value, "/", second.to_json()
    )
    await socket_client._sio._trigger_event("disconnect", "/")

    received = await asyncio.wait_for(_collect_messages(socket_client), timeout=1.0)
    assert received == [first, second]


async def test_messages_receives_messages_after_reconnect(
    socket_client: SupernoteSocketClient,
    handshake_params: SocketHandshakeParams,
) -> None:
    """Verify reconnecting after a disconnect allows a new messages() loop to stream events."""
    first = SocketMessageData(code="200", msg="before-reconnect", msg_type="FILE-SYN")
    second = SocketMessageData(code="200", msg="after-reconnect", msg_type="FILE-SYN")

    await socket_client._sio._trigger_event("connect", "/")
    first_consumer = asyncio.create_task(_collect_messages(socket_client))
    await asyncio.sleep(0)
    await socket_client._sio._trigger_event(
        SocketIoEvent.SERVER_MESSAGE.value, "/", first.to_json()
    )
    await socket_client._sio._trigger_event("disconnect", "/")
    assert await asyncio.wait_for(first_consumer, timeout=1.0) == [first]

    with patch.object(socket_client._sio, "connect", new_callable=AsyncMock):
        await socket_client.connect(handshake_params)
    await socket_client._sio._trigger_event("connect", "/")

    second_consumer = asyncio.create_task(_collect_messages(socket_client))
    await asyncio.sleep(0)
    await socket_client._sio._trigger_event(
        SocketIoEvent.SERVER_MESSAGE.value, "/", second.to_json()
    )
    await socket_client._sio._trigger_event("disconnect", "/")
    assert await asyncio.wait_for(second_consumer, timeout=1.0) == [second]


async def test_reconnect_clears_unconsumed_disconnect_sentinel(
    socket_client: SupernoteSocketClient,
    handshake_params: SocketHandshakeParams,
) -> None:
    """Verify reconnecting after an unconsumed disconnect does not end the next messages() loop."""
    after_reconnect = SocketMessageData(
        code="200", msg="after-unconsumed-disconnect", msg_type="FILE-SYN"
    )

    await socket_client._sio._trigger_event("connect", "/")
    await socket_client._sio._trigger_event("disconnect", "/")

    with patch.object(socket_client._sio, "connect", new_callable=AsyncMock):
        await socket_client.connect(handshake_params)
    await socket_client._sio._trigger_event("connect", "/")

    consumer = asyncio.create_task(_collect_messages(socket_client))
    await asyncio.sleep(0)
    assert not consumer.done()

    await socket_client._sio._trigger_event(
        SocketIoEvent.SERVER_MESSAGE.value, "/", after_reconnect.to_json()
    )
    await socket_client._sio._trigger_event("disconnect", "/")

    assert await asyncio.wait_for(consumer, timeout=1.0) == [after_reconnect]
