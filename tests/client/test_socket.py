"""Tests for supernote.client.socket module."""

import logging
from unittest.mock import AsyncMock, patch

import pytest

from supernote.client.socket import SupernoteSocketClient
from supernote.models.socket import SocketHandshakeParams


async def test_socket_connect_redacts_token_and_sign_in_debug_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify SupernoteSocketClient.connect masks token and sign in DEBUG logs while sending real values."""
    socket_client = SupernoteSocketClient("http://localhost:8080")
    params = SocketHandshakeParams(
        token="raw-jwt-access-token-secret",
        type="ANDROID",
        random="1700000000000",
        sign="hmac-signature-secret-value",
    )

    with (
        patch.object(
            socket_client._sio, "connect", new_callable=AsyncMock
        ) as mock_connect,
        caplog.at_level(logging.DEBUG, logger="supernote.client.socket"),
    ):
        await socket_client.connect(params)

    mock_connect.assert_awaited_once_with(
        "http://localhost:8080/?token=raw-jwt-access-token-secret&type=ANDROID&random=1700000000000&sign=hmac-signature-secret-value",
        socketio_path="socket.io",
        transports=["polling", "websocket"],
        wait_timeout=10,
    )
    assert "raw-jwt-access-token-secret" not in caplog.text
    assert "hmac-signature-secret-value" not in caplog.text
    assert "token=***" in caplog.text
    assert "sign=***" in caplog.text
    assert "type=ANDROID" in caplog.text
    assert "random=1700000000000" in caplog.text
