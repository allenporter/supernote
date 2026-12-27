"""Tests for the Supernote session API."""

import asyncio
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client import Supernote
from supernote.client.api import DEFAULT_HTTP_TIMEOUT
from supernote.client.auth import ConstantAuth
from supernote.client.device import DeviceClient
from supernote.client.exceptions import SmsVerificationRequired, UnauthorizedException
from supernote.client.extended import ExtendedClient
from supernote.client.login_client import LoginClient
from supernote.client.web import WebClient
from supernote.models.user import UserQueryByIdVO


async def test_supernote_init() -> None:
    """Test Supernote session initialization."""
    async with aiohttp.ClientSession() as session:
        sn = Supernote(host="http://test", session=session)
        assert sn._client.host == "http://test"
        assert isinstance(sn.web, WebClient)
        assert isinstance(sn.device, DeviceClient)
        assert isinstance(sn.extended, ExtendedClient)
        assert sn._session == session


async def test_supernote_with_token() -> None:
    """Test Supernote with a token."""
    sn = Supernote.from_token("test-token", host="http://test")
    assert sn.token == "test-token"
    assert isinstance(sn._client.get_auth(), ConstantAuth)


async def test_supernote_immutability() -> None:
    """Test that Supernote objects are immutable."""
    sn1 = Supernote(host="http://test")
    auth = ConstantAuth("token1")
    sn2 = sn1.with_auth(auth)

    assert sn1.token is None
    assert sn2.token == "token1"
    assert sn1 is not sn2


async def test_supernote_context_manager() -> None:
    """Test Supernote as a context manager."""
    # Test with internal session management
    sn = Supernote(host="http://test")
    session = sn._session
    assert not session.closed
    async with sn:
        pass
    assert session.closed


async def test_supernote_external_session() -> None:
    """Test Supernote with external session management."""
    async with aiohttp.ClientSession() as session:
        sn = Supernote(session=session, host="http://test")
        async with sn:
            pass
        assert not session.closed


async def test_query_user_success(
    aiohttp_client: AiohttpClient,
) -> None:
    """Test successful user query."""

    async def handler_csrf(request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "test-token"})

    async def handler_query_user(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "success": True,
                "userName": "test-user",
                "email": "test@example.com",
                "totalCapacity": "100",
            }
        )

    app = web.Application()
    app.router.add_get("/api/csrf", handler_csrf)
    app.router.add_post("/api/user/query", handler_query_user)

    test_client = await aiohttp_client(app)
    base_url = str(test_client.make_url(""))

    async with Supernote.from_token(
        "test-token", host=base_url, session=test_client.session
    ) as sn:
        user_resp = await sn.web.query_user()
        assert isinstance(user_resp, UserQueryByIdVO)
        assert user_resp.success
        assert user_resp.user_name == "test-user"


async def test_supernote_owned_session_sets_default_timeout() -> None:
    """Owned ClientSession is configured with a finite default HTTP timeout."""
    async with Supernote(host="http://test") as sn:
        assert sn._session.timeout == aiohttp.ClientTimeout(total=DEFAULT_HTTP_TIMEOUT)


async def test_supernote_external_session_preserves_timeout() -> None:
    """Caller-supplied ClientSession keeps its own timeout configuration."""
    custom_timeout = aiohttp.ClientTimeout(total=12.5)
    async with aiohttp.ClientSession(timeout=custom_timeout) as session:
        async with Supernote(host="http://test", session=session) as sn:
            assert sn._session is session
            assert sn._session.timeout == custom_timeout


@pytest.mark.parametrize(
    "exc",
    [
        UnauthorizedException("invalid password"),
        SmsVerificationRequired("verification code required", timestamp="1700000000"),
        asyncio.CancelledError(),
    ],
)
async def test_supernote_login_closes_owned_session_on_failure(
    exc: BaseException,
) -> None:
    """Supernote.login closes its owned ClientSession when login raises."""
    created_sessions: list[aiohttp.ClientSession] = []

    async def failing_login(self: LoginClient, email: str, password: str) -> str:
        created_sessions.append(self._client._websession)
        raise exc

    with patch.object(LoginClient, "login", autospec=True, side_effect=failing_login):
        with pytest.raises(type(exc)):
            await Supernote.login("user@example.com", "secret", host="http://test")

    assert len(created_sessions) == 1
    assert created_sessions[0].closed


async def test_supernote_login_preserves_external_session_on_failure() -> None:
    """Supernote.login leaves a caller-supplied ClientSession open when login raises."""
    async with aiohttp.ClientSession() as session:
        with patch.object(
            LoginClient,
            "login",
            autospec=True,
            side_effect=UnauthorizedException("invalid password"),
        ):
            with pytest.raises(UnauthorizedException):
                await Supernote.login(
                    "user@example.com",
                    "secret",
                    host="http://test",
                    session=session,
                )
        assert not session.closed
