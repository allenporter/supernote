"""Unit tests for `supernote.cli.cloud.seed`."""

import pytest

from supernote.cli.cloud.seed import async_cloud_seed
from tests.cli.conftest import CliServerEnv


async def test_async_cloud_seed_registers_new_user_and_seeds_tasks(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_seed` registers a missing user via `AdminClient(Client(...))` and seeds tasks."""
    await async_cloud_seed(
        url=cli_env.url,
        email="seed-user@example.com",
        password="seedpassword123",
    )
    out = capsys.readouterr().out
    assert "attempting registration via AdminClient" in out
    assert "✓ Logged in as seed-user@example.com" in out
    assert "Created Group: Work & Projects" in out
