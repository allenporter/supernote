"""Shared fixtures for database migration integration tests."""

import sqlite3
from collections.abc import Generator

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine


@pytest.fixture(scope="module", autouse=True)
def _fast_sqlite_pragmas() -> Generator[None]:
    """Disable fsyncs and keep temp tables in RAM for ephemeral migration test DBs."""

    def _on_connect(dbapi_conn: object, _connection_record: object) -> None:
        if isinstance(dbapi_conn, sqlite3.Connection):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA synchronous=OFF")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.close()

    event.listen(Engine, "connect", _on_connect)
    try:
        yield
    finally:
        event.remove(Engine, "connect", _on_connect)
