"""2.2.1: the leader's pinned PG lock connection must not sit idle in a transaction."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from llm_gateway import database
from llm_gateway.observability import leader


@pytest.mark.asyncio
async def test_pg_lock_connection_uses_autocommit(monkeypatch):
    result = MagicMock()
    result.scalar.return_value = True
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=result)
    conn.close = AsyncMock()
    conn.execution_options = AsyncMock(return_value=conn)
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=AsyncMock(return_value=conn))

    monkeypatch.setattr(database, "lock_engine", engine)
    monkeypatch.setattr(leader, "_pg_lock_conn", None)

    assert await leader._acquire_pg_advisory("obs:leader") is True
    conn.execution_options.assert_awaited_once_with(isolation_level="AUTOCOMMIT")
    # The lock query runs on the autocommit connection, after the option is set.
    assert conn.execute.await_count == 1
    assert leader._pg_lock_conn is conn
    monkeypatch.setattr(leader, "_pg_lock_conn", None)


@pytest.mark.asyncio
async def test_pg_lock_connection_closed_when_setup_fails(monkeypatch):
    conn = MagicMock()
    conn.close = AsyncMock()
    conn.execution_options = AsyncMock(side_effect=RuntimeError("boom"))
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=AsyncMock(return_value=conn))

    monkeypatch.setattr(database, "lock_engine", engine)
    monkeypatch.setattr(leader, "_pg_lock_conn", None)

    assert await leader._acquire_pg_advisory("obs:leader") is False
    conn.close.assert_awaited_once()
    assert leader._pg_lock_conn is None
