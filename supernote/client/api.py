"""High-level `Supernote` session facade and authentication entry point.

This module defines `supernote.client.api.Supernote` (re-exported as `supernote.client.Supernote`),
an async context manager that coordinates `aiohttp.ClientSession` lifecycle, token authentication
(`Supernote.login`, `Supernote.from_token`, `Supernote.from_auth`), and convenient properties for
`supernote.client.device.DeviceClient`, `supernote.client.web.WebClient`, and
`supernote.client.login_client.LoginClient`. See `supernote.client` for end-to-end SDK usage examples.
"""

from typing import Self

import aiohttp

from .auth import AbstractAuth, ConstantAuth
from .client import Client
from .device import DeviceClient
from .extended import ExtendedClient
from .login_client import LoginClient
from .web import WebClient

DEFAULT_HTTP_TIMEOUT = 60


class Supernote:
    """A session-managed entry point for Supernote clients.

    Example:
        ```python
        async with await Supernote.login("email@example.com", "password", host="http://localhost:8080") as sn:
            # Access Web and Device APIs directly through the session object
            result = await sn.device.list_folder("/")

            # sn.token contains the access token for use with `Supernote.from_token`
            print(sn.token)

        # Or authenticate with a static API key (`sn_...`) or existing JWT token:
        async with Supernote.from_token("sn_...", host="http://localhost:8080") as sn:
            result = await sn.device.list_folder("/")
        ```
    """

    def __init__(
        self,
        host: str | None = None,
        session: aiohttp.ClientSession | None = None,
        auth: AbstractAuth | None = None,
        close_session: bool | None = None,
    ):
        """Initialize the Supernote session wrapper."""
        if close_session is not None:
            self._close_session = close_session
        else:
            self._close_session = session is None
        self._session = (
            session
            if session is not None
            else aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=DEFAULT_HTTP_TIMEOUT)
            )
        )
        self._client = Client(self._session, host=host, auth=auth)
        self._web = WebClient(self._client)
        self._device = DeviceClient(self._client)
        self._extended = ExtendedClient(self._client)
        self._login_client = LoginClient(self._client)

    @classmethod
    async def login(
        cls,
        email: str,
        password: str,
        host: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> "Supernote":
        """Log in and return an authenticated Supernote instance."""
        # Create a temporary unauthenticated instance to perform login
        sn = cls(session=session, host=host)
        login_client = LoginClient(sn.client)
        try:
            token = await login_client.login(email, password)
        except BaseException:
            await sn.close()
            raise
        # Return a new authenticated instance sharing the same session
        return sn.with_auth(ConstantAuth(token))

    @classmethod
    def from_token(
        cls,
        token: str,
        host: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> "Supernote":
        """Return an authenticated Supernote instance using an existing token."""
        return cls.from_auth(ConstantAuth(token), host=host, session=session)

    @classmethod
    def from_auth(
        cls,
        auth: AbstractAuth,
        host: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> "Supernote":
        """Return an authenticated Supernote instance using existing credentials."""
        return cls(host=host, session=session, auth=auth)

    async def close(self) -> None:
        """Close the underlying HTTP session if owned by this instance."""
        if self._close_session:
            await self._session.close()

    async def __aenter__(self) -> Self:
        """Enter the async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        """Exit the async context manager."""
        await self.close()

    @property
    def web(self) -> WebClient:
        """Return the web client."""
        return self._web

    @property
    def device(self) -> DeviceClient:
        """Return the device client."""
        return self._device

    @property
    def extended(self) -> ExtendedClient:
        """Return the extended server API client."""
        return self._extended

    @property
    def login_client(self) -> LoginClient:
        """Return the login client."""
        return self._login_client

    @property
    def client(self) -> Client:
        """Return the lower level base client."""
        return self._client

    @property
    def token(self) -> str | None:
        """Return the current access token if authenticated with ConstantAuth."""
        auth = self._client.get_auth()
        if isinstance(auth, ConstantAuth):
            return auth.token
        return None

    def with_auth(self, auth: AbstractAuth) -> Self:
        """Return a new Supernote instance with the given authentication credentials."""
        return self.__class__(
            session=self._session,
            host=self._client.host,
            auth=auth,
            close_session=self._close_session,
        )
