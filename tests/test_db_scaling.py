"""Regression tests for the 2.2.0 database-scaling and multi-replica work.

Covers ``database.py`` (pool config, multi-host / PgBouncer URLs, failover hook,
read replica), the observability leader lock engine, ``init_db`` bootstrap,
``alembic/env.py``, push-state cleanup and dedupe in the observability poller /
ingest, the shared Licencia seat, and cache-bus publishing from ``_save_setting``.

Nothing here connects to Postgres or Redis: engines are only constructed (never
connected), Postgres behaviour is checked through fakes, and Redis is an
in-memory fake. Every test names the pre-change behaviour it would catch.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

from llm_gateway import database as db
from llm_gateway.auth.models import Role
from llm_gateway.auth.users import current_active_user
from llm_gateway.models import AuditLog, SpendRecord, SystemSetting
from llm_gateway.observability import api as obs_api
from llm_gateway.observability import ingest
from llm_gateway.observability import leader as leader_mod
from llm_gateway.observability.collect import poller

# tests/ is on sys.path (it is not a package); reuse the existing fixtures/helpers.
from test_live_hub_and_ingest import (  # noqa: F401
    FakeIngestSession,
    _ingest_app,
    _make_push_body,
    _make_sample,
    _reset_ingest_and_poller,  # autouse: clean ingest + poller module state
)
from test_push_multireplica import FakeRedis, _node_push_body, _push

REPO = Path(__file__).resolve().parents[1]

PG_URL = "postgresql+asyncpg://gateway:s3cret@pg-main:5432/gateway_db"
PG_MULTI_URL = "postgresql+asyncpg://gateway:p%40ss@/gateway_db?host=pg-a:5432&host=pg-b:5432"
PGB_URL = "postgresql+asyncpg://gateway:s3cret@pgbouncer:6432/gateway_db"
REPLICA_URL = "postgresql+asyncpg://gateway:s3cret@pg-replica:5432/gateway_db"


# =========================================================================== #
# 1. _int_env / _pool_kwargs
# =========================================================================== #
@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, 10),        # unset -> default
        ("25", 25),
        (" 7 ", 7),        # int() tolerates whitespace
        ("1", 1),          # lower bound is inclusive
        ("500", 500),      # upper bound is inclusive
        ("0", 1),          # below range -> clamped up
        ("-4", 1),
        ("100000", 500),   # above range -> clamped down
        ("abc", 10),       # invalid -> default, not a crash at import time
        ("", 10),
        ("1.5", 10),
    ],
)
def test_int_env_bounds_and_invalid_values(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("X_SCALING_INT", raising=False)
    else:
        monkeypatch.setenv("X_SCALING_INT", raw)
    assert db._int_env("X_SCALING_INT", 10, 1, 500) == expected


def test_int_env_warns_on_non_integer(monkeypatch, caplog):
    monkeypatch.setenv("X_SCALING_INT", "lots")
    with caplog.at_level(logging.WARNING, logger=db.logger.name):
        assert db._int_env("X_SCALING_INT", 10, 1, 500) == 10
    assert any("X_SCALING_INT" in r.getMessage() for r in caplog.records)


_POOL_VARS = ("DB_POOL_SIZE", "DB_MAX_OVERFLOW", "DB_POOL_TIMEOUT", "DB_POOL_RECYCLE")


def test_pool_kwargs_defaults(monkeypatch):
    for name in _POOL_VARS:
        monkeypatch.delenv(name, raising=False)
    assert db._pool_kwargs() == {
        "pool_size": 10,
        "max_overflow": 20,
        "pool_timeout": 5,
        "pool_recycle": 1800,
        "pool_pre_ping": True,
    }


def test_pool_kwargs_read_the_environment(monkeypatch):
    """Old code hard-coded pool_size=10, max_overflow=20, pool_timeout=5 and no recycle."""
    monkeypatch.setenv("DB_POOL_SIZE", "3")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "4")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "7")
    monkeypatch.setenv("DB_POOL_RECYCLE", "600")
    kw = db._pool_kwargs()
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_timeout"], kw["pool_recycle"]) == (3, 4, 7, 600)


def test_pool_kwargs_clamp_and_always_pre_ping(monkeypatch):
    monkeypatch.setenv("DB_POOL_SIZE", "0")          # min 1
    monkeypatch.setenv("DB_MAX_OVERFLOW", "-5")      # min 0
    monkeypatch.setenv("DB_POOL_TIMEOUT", "99999")   # max 300
    monkeypatch.setenv("DB_POOL_RECYCLE", "1")       # min 30
    kw = db._pool_kwargs()
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_timeout"], kw["pool_recycle"]) == (1, 0, 300, 30)
    assert kw["pool_pre_ping"] is True


# =========================================================================== #
# 2. _with_session_attrs
# =========================================================================== #
def test_multi_host_asyncpg_url_gets_target_session_attrs(monkeypatch):
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    out = db._with_session_attrs(PG_MULTI_URL, "read-write")
    url = make_url(out)
    assert url.query["target_session_attrs"] == "read-write"
    assert url.query["host"] == ("pg-a:5432", "pg-b:5432")
    assert url.password == "p@ss"  # credentials survive the re-render
    assert url.database == "gateway_db"


def test_single_host_url_is_returned_unchanged(monkeypatch):
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    assert db._with_session_attrs(PG_URL, "read-write") == PG_URL


def test_existing_target_session_attrs_is_never_overridden(monkeypatch):
    url = "postgresql+asyncpg://u:p@/db?host=a:5432&host=b:5432&target_session_attrs=prefer-standby"
    monkeypatch.setenv("DATABASE_TARGET_SESSION_ATTRS", "primary")
    assert db._with_session_attrs(url, "read-write") == url


def test_target_session_attrs_env_overrides_the_default(monkeypatch):
    monkeypatch.setenv("DATABASE_TARGET_SESSION_ATTRS", "primary")
    out = make_url(db._with_session_attrs(PG_MULTI_URL, "read-write"))
    assert out.query["target_session_attrs"] == "primary"


def test_default_differs_per_caller_for_multi_host_urls(monkeypatch):
    """The read replica asks for prefer-standby, the primary for read-write."""
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    out = make_url(db._with_session_attrs(PG_MULTI_URL, "prefer-standby"))
    assert out.query["target_session_attrs"] == "prefer-standby"


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg2://u:p@/db?host=a:5432&host=b:5432",
        "sqlite+aiosqlite:///:memory:",
        "postgresql://u:p@/db?host=a:5432&host=b:5432",
    ],
)
def test_non_asyncpg_urls_are_unchanged(monkeypatch, url):
    monkeypatch.setenv("DATABASE_TARGET_SESSION_ATTRS", "read-write")
    assert db._with_session_attrs(url, "read-write") == url


def test_multi_host_url_round_trips_through_the_asyncpg_dialect(monkeypatch):
    """The rendered URL must reach asyncpg as a host list plus target_session_attrs."""
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    url = make_url(db._with_session_attrs(PG_MULTI_URL, "read-write"))
    _args, opts = url.get_dialect()().create_connect_args(url)
    assert opts["host"] == ["pg-a", "pg-b"]
    assert opts["port"] == [5432, 5432]
    assert opts["target_session_attrs"] == "read-write"
    assert opts["password"] == "p@ss" and opts["user"] == "gateway" and opts["database"] == "gateway_db"


# =========================================================================== #
# 3. _pgbouncer_kwargs
# =========================================================================== #
def test_pgbouncer_kwargs_disable_asyncpg_statement_caching():
    url, connect_args = db._pgbouncer_kwargs(PGB_URL)
    assert make_url(url).query["prepared_statement_cache_size"] == "0"
    assert connect_args["statement_cache_size"] == 0
    assert callable(connect_args["prepared_statement_name_func"])
    # credentials and target survive the re-render
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.password) == ("pgbouncer", 6432, "s3cret")


def test_pgbouncer_prepared_statement_names_are_unique():
    _url, connect_args = db._pgbouncer_kwargs(PGB_URL)
    names = {connect_args["prepared_statement_name_func"]() for _ in range(200)}
    assert len(names) == 200  # a shared name is what PgBouncer rejects ("already exists")
    assert all(n.startswith("__asyncpg_") and n.endswith("__") for n in names)


def test_pgbouncer_cache_size_overrides_an_existing_value():
    url, _ = db._pgbouncer_kwargs(PGB_URL + "?prepared_statement_cache_size=100")
    assert make_url(url).query["prepared_statement_cache_size"] == "0"


def test_pgbouncer_kwargs_leave_non_asyncpg_urls_alone():
    url = "postgresql+psycopg2://u:p@pgbouncer:6432/db"
    assert db._pgbouncer_kwargs(url) == (url, {})


def test_pgbouncer_url_reaches_the_dialect_with_the_cache_off():
    url, _ = db._pgbouncer_kwargs(PGB_URL)
    parsed = make_url(url)
    _args, opts = parsed.get_dialect()().create_connect_args(parsed)
    assert opts["prepared_statement_cache_size"] == 0


# =========================================================================== #
# 4. _is_read_only_error + the failover hook
# =========================================================================== #
class _PgError(Exception):
    """Stand-in for a driver error carrying an SQLSTATE under either attribute name."""

    def __init__(self, message="", *, sqlstate=None, pgcode=None):
        super().__init__(message)
        if sqlstate is not None:
            self.sqlstate = sqlstate
        if pgcode is not None:
            self.pgcode = pgcode


def test_read_only_error_by_sqlstate():
    assert db._is_read_only_error(_PgError("x", sqlstate="25006")) is True


def test_read_only_error_by_pgcode():
    assert db._is_read_only_error(_PgError("x", pgcode="25006")) is True


def test_read_only_error_by_message():
    assert db._is_read_only_error(RuntimeError("cannot execute INSERT in a read-only transaction")) is True


def test_read_only_error_real_asyncpg_exception():
    from asyncpg.exceptions import ReadOnlySQLTransactionError

    assert db._is_read_only_error(ReadOnlySQLTransactionError("boom")) is True


def test_read_only_error_found_through_cause():
    inner = _PgError("", sqlstate="25006")
    outer = RuntimeError("write failed")
    outer.__cause__ = inner
    assert db._is_read_only_error(outer) is True


def test_read_only_error_found_through_sqlalchemy_orig():
    wrapped = DBAPIError("INSERT INTO t VALUES (1)", {}, _PgError("", sqlstate="25006"))
    assert db._is_read_only_error(wrapped) is True


def test_read_only_error_found_two_levels_down():
    leaf = _PgError("", pgcode="25006")
    mid = DBAPIError("INSERT", {}, leaf)
    top = RuntimeError("outer")
    top.__cause__ = mid
    assert db._is_read_only_error(top) is True


@pytest.mark.parametrize(
    "exc",
    [
        None,
        ValueError("boom"),
        _PgError("unique violation", sqlstate="23505"),
        _PgError("serialization", pgcode="40001"),
        DBAPIError("SELECT 1", {}, _PgError("connection refused")),
        RuntimeError("the transaction is read only, apparently"),  # similar words, not the PG message
    ],
)
def test_read_only_error_false_for_everything_else(exc):
    assert db._is_read_only_error(exc) is False


def test_read_only_error_terminates_on_a_cyclic_cause_chain():
    e = RuntimeError("loop")
    e.__cause__ = e
    assert db._is_read_only_error(e) is False


async def _run_failing_statement(eng, message: str):
    """Run a statement whose DBAPI call raises ``message``; return (error, invalidated)."""
    import sqlite3

    @event.listens_for(eng.sync_engine, "do_execute", retval=True)
    def _boom(cursor, statement, parameters, context):
        raise sqlite3.OperationalError(message)

    async with eng.connect() as conn:
        with pytest.raises(Exception) as caught:
            await conn.execute(text("select 1"))
        return caught.value, conn.invalidated


async def test_failover_hook_turns_read_only_errors_into_disconnects():
    """After a failover the old primary is read-only; the pool must drop that connection."""
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    db._install_failover_hook(eng)
    err, invalidated = await _run_failing_statement(eng, "cannot execute INSERT in a read-only transaction")
    assert invalidated is True
    assert getattr(err, "connection_invalidated", False) is True
    await eng.dispose()


async def test_failover_hook_ignores_other_errors():
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    db._install_failover_hook(eng)
    err, invalidated = await _run_failing_statement(eng, "no such table: nope")
    assert invalidated is False
    assert getattr(err, "connection_invalidated", False) is False
    await eng.dispose()


# =========================================================================== #
# 5. Engine builders (constructed, never connected)
# =========================================================================== #
@pytest.fixture
def created(monkeypatch):
    """Record every engine ``database`` builds: (url, kwargs, engine)."""
    calls: list[tuple[str, dict, object]] = []
    real = db.create_async_engine

    def _rec(url, **kw):
        eng = real(url, **kw)
        calls.append((url, kw, eng))
        return eng

    monkeypatch.setattr(db, "create_async_engine", _rec)
    return calls


def test_build_engine_with_pgbouncer_uses_nullpool_and_pgbouncer_connect_args(monkeypatch, created):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", PGB_URL)
    eng = db._build_engine()
    (url, kw, built), = created
    assert built is eng
    assert eng.pool.__class__ is NullPool
    assert kw["poolclass"] is NullPool
    assert make_url(url).query["prepared_statement_cache_size"] == "0"
    assert kw["connect_args"]["statement_cache_size"] == 0
    assert kw["connect_args"]["prepared_statement_name_func"]() != kw["connect_args"]["prepared_statement_name_func"]()
    assert eng.url.host == "pgbouncer"


def test_build_engine_direct_postgres_uses_env_pool_settings_and_session_attrs(monkeypatch):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", "")
    monkeypatch.setattr(db, "_DIRECT_URL", PG_MULTI_URL)
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    monkeypatch.setenv("DB_POOL_SIZE", "3")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "4")
    monkeypatch.setenv("DB_POOL_TIMEOUT", "7")
    monkeypatch.setenv("DB_POOL_RECYCLE", "600")
    eng = db._build_engine()
    pool = eng.pool
    assert (pool.size(), pool._max_overflow, pool.timeout(), pool._recycle) == (3, 4, 7, 600)
    assert pool._pre_ping is True
    assert eng.url.query["target_session_attrs"] == "read-write"


def test_build_engine_sqlite_gets_no_pool_arguments(monkeypatch):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", "")
    monkeypatch.setattr(db, "_DIRECT_URL", "sqlite+aiosqlite:///:memory:")
    eng = db._build_engine()  # would raise TypeError if pool_size leaked through
    assert eng.dialect.name == "sqlite"


def test_pg_engines_install_the_failover_hook(monkeypatch):
    installed = []
    monkeypatch.setattr(db, "_install_failover_hook", installed.append)
    monkeypatch.setattr(db, "_PGBOUNCER_URL", "")
    monkeypatch.setattr(db, "_DIRECT_URL", PG_URL)
    direct = db._build_engine()
    monkeypatch.setattr(db, "_PGBOUNCER_URL", PGB_URL)
    pooled = db._build_engine()
    assert installed == [direct, pooled]


def test_lock_engine_is_separate_and_direct_when_pgbouncer_is_set(monkeypatch, created):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", PGB_URL)
    monkeypatch.setattr(db, "_DIRECT_URL", PG_URL)
    main = db._build_engine()
    created.clear()
    lock = db._build_lock_engine(main)
    assert lock is not main
    assert lock.pool.__class__ is not NullPool  # session locks need a real, pinned connection
    assert lock.url.host == "pg-main" and lock.url.port == 5432  # direct URL, not PgBouncer
    (_, kw, _), = created
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_pre_ping"]) == (1, 1, True)


def test_lock_engine_is_the_main_engine_without_pgbouncer(monkeypatch):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", "")
    monkeypatch.setattr(db, "_DIRECT_URL", PG_URL)
    main = db._build_engine()
    assert db._build_lock_engine(main) is main


def test_lock_engine_is_the_main_engine_on_sqlite_even_with_pgbouncer(monkeypatch):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", PGB_URL)
    monkeypatch.setattr(db, "_DIRECT_URL", "sqlite+aiosqlite:///:memory:")
    sentinel = object()
    assert db._build_lock_engine(sentinel) is sentinel


def test_lock_engine_uses_multi_host_session_attrs(monkeypatch):
    monkeypatch.setattr(db, "_PGBOUNCER_URL", PGB_URL)
    monkeypatch.setattr(db, "_DIRECT_URL", PG_MULTI_URL)
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    lock = db._build_lock_engine(object())
    assert lock.url.query["target_session_attrs"] == "read-write"


def test_read_engine_is_the_main_engine_without_a_read_url(monkeypatch):
    monkeypatch.setattr(db, "_READ_URL", "")
    sentinel = object()
    assert db._build_read_engine(sentinel) is sentinel


def test_read_engine_ignores_a_sqlite_read_url(monkeypatch):
    monkeypatch.setattr(db, "_READ_URL", "sqlite+aiosqlite:///:memory:")
    sentinel = object()
    assert db._build_read_engine(sentinel) is sentinel


def test_read_engine_is_separate_with_a_read_url_and_uses_pool_env(monkeypatch):
    monkeypatch.setattr(db, "_READ_URL", REPLICA_URL)
    monkeypatch.setenv("DB_POOL_SIZE", "6")
    main = object()
    eng = db._build_read_engine(main)
    assert eng is not main
    assert eng.url.host == "pg-replica"
    assert eng.pool.size() == 6 and eng.pool._pre_ping is True


def test_read_engine_multi_host_url_prefers_the_standby(monkeypatch):
    monkeypatch.setattr(db, "_READ_URL", PG_MULTI_URL)
    monkeypatch.delenv("DATABASE_TARGET_SESSION_ATTRS", raising=False)
    eng = db._build_read_engine(object())
    assert eng.url.query["target_session_attrs"] == "prefer-standby"


def test_read_engine_falls_back_to_the_main_engine_when_construction_fails(monkeypatch):
    monkeypatch.setattr(db, "_READ_URL", REPLICA_URL)

    def _boom(*a, **k):
        raise RuntimeError("bad url")

    monkeypatch.setattr(db, "create_async_engine", _boom)
    sentinel = object()
    assert db._build_read_engine(sentinel) is sentinel


def test_module_engines_default_to_one_engine_on_sqlite():
    """The test environment has no replica or PgBouncer: everything shares one engine."""
    assert db.lock_engine is db.engine
    assert db.read_engine is db.engine


# =========================================================================== #
# 6. replica_usable / replica_status
# =========================================================================== #
class FakeReadEngine:
    """Async-context-manager ``connect()`` whose connection returns a canned lag row."""

    def __init__(self, row=(True, 0.0), connect_error=None, execute_error=None):
        self.row = row
        self.connect_error = connect_error
        self.execute_error = execute_error
        self.connects = 0
        self.statements: list[object] = []

    def connect(self):
        self.connects += 1
        eng = self

        class _Conn:
            async def execute(self, stmt):
                eng.statements.append(stmt)
                await asyncio.sleep(0)  # yield, so concurrent callers really interleave
                if eng.execute_error:
                    raise eng.execute_error
                return SimpleNamespace(one=lambda: eng.row)

        class _Ctx:
            async def __aenter__(self):
                if eng.connect_error:
                    raise eng.connect_error
                return _Conn()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


@pytest.fixture
def replica_state(monkeypatch):
    """Fresh health state and lock for each test."""
    state = {"ok": False, "checked_at": float("-inf"), "lag_s": None, "error": None}
    monkeypatch.setattr(db, "_replica_state", state)
    monkeypatch.setattr(db, "_replica_lock", asyncio.Lock())
    monkeypatch.delenv("DATABASE_READ_MAX_LAG_S", raising=False)
    return state


def _use_fake_replica(monkeypatch, fake) -> None:
    monkeypatch.setattr(db, "read_engine", fake)


async def test_replica_unusable_when_read_engine_is_the_primary(replica_state):
    assert db.read_engine is db.engine
    assert await db.replica_usable() is False
    assert replica_state["checked_at"] == float("-inf")  # never even checked


async def test_replica_usable_when_lag_is_within_the_limit(monkeypatch, replica_state):
    fake = FakeReadEngine(row=(True, 2.5))
    _use_fake_replica(monkeypatch, fake)
    assert await db.replica_usable() is True
    assert fake.statements == [db._LAG_SQL]
    assert replica_state["lag_s"] == 2.5 and replica_state["error"] is None


async def test_replica_usable_at_exactly_the_limit(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(row=(True, 30)))
    assert await db.replica_usable() is True  # lag <= max


async def test_replica_unusable_when_lag_exceeds_the_limit(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(row=(True, 30.5)))
    assert await db.replica_usable() is False
    assert replica_state["lag_s"] == 30.5


async def test_replica_max_lag_is_configurable(monkeypatch, replica_state):
    monkeypatch.setenv("DATABASE_READ_MAX_LAG_S", "100")
    _use_fake_replica(monkeypatch, FakeReadEngine(row=(True, 60)))
    assert await db.replica_usable() is True
    assert db.replica_status()["max_lag_s"] == 100.0


async def test_replica_max_lag_invalid_env_falls_back_to_30(monkeypatch, replica_state):
    monkeypatch.setenv("DATABASE_READ_MAX_LAG_S", "soon")
    _use_fake_replica(monkeypatch, FakeReadEngine(row=(True, 31)))
    assert await db.replica_usable() is False
    assert db.replica_status()["max_lag_s"] == 30.0


async def test_replica_null_lag_counts_as_caught_up(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(row=(True, None)))
    assert await db.replica_usable() is True
    assert replica_state["lag_s"] == 0.0


async def test_replica_unusable_when_connect_fails(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(connect_error=ConnectionRefusedError("replica down")))
    assert await db.replica_usable() is False
    assert "replica down" in replica_state["error"]
    assert replica_state["lag_s"] is None


async def test_replica_unusable_when_the_lag_query_fails(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(execute_error=RuntimeError("canceling statement")))
    assert await db.replica_usable() is False
    assert "canceling statement" in replica_state["error"]


async def test_replica_error_text_is_truncated(monkeypatch, replica_state):
    _use_fake_replica(monkeypatch, FakeReadEngine(connect_error=RuntimeError("x" * 1000)))
    await db.replica_usable()
    assert len(replica_state["error"]) == 200


async def test_replica_result_is_cached_for_the_ttl(monkeypatch, replica_state):
    fake = FakeReadEngine(row=(True, 1.0))
    _use_fake_replica(monkeypatch, fake)

    assert await db.replica_usable() is True
    assert await db.replica_usable() is True
    assert await db.replica_usable() is True
    assert fake.connects == 1  # one probe serves every caller inside the TTL

    # age the cached result past the TTL -> probed again
    replica_state["checked_at"] -= db._REPLICA_CHECK_TTL_S + 1
    assert await db.replica_usable() is True
    assert fake.connects == 2


async def test_replica_failure_is_cached_too(monkeypatch, replica_state):
    """A dead replica must not be probed on every request."""
    fake = FakeReadEngine(connect_error=ConnectionRefusedError("down"))
    _use_fake_replica(monkeypatch, fake)
    for _ in range(5):
        assert await db.replica_usable() is False
    assert fake.connects == 1


async def test_replica_recovers_after_the_ttl(monkeypatch, replica_state):
    fake = FakeReadEngine(connect_error=ConnectionRefusedError("down"))
    _use_fake_replica(monkeypatch, fake)
    assert await db.replica_usable() is False

    fake.connect_error = None
    replica_state["checked_at"] -= db._REPLICA_CHECK_TTL_S + 1
    assert await db.replica_usable() is True
    assert replica_state["error"] is None


async def test_concurrent_callers_share_one_probe(monkeypatch, replica_state):
    fake = FakeReadEngine(row=(True, 0.5))
    _use_fake_replica(monkeypatch, fake)
    results = await asyncio.gather(*(db.replica_usable() for _ in range(25)))
    assert results == [True] * 25
    assert fake.connects == 1


async def test_replica_flip_to_bad_logs_a_warning_once(monkeypatch, replica_state, caplog):
    fake = FakeReadEngine(row=(True, 1.0))
    _use_fake_replica(monkeypatch, fake)
    await db.replica_usable()

    fake.row = (True, 500.0)
    replica_state["checked_at"] -= db._REPLICA_CHECK_TTL_S + 1
    with caplog.at_level(logging.WARNING, logger=db.logger.name):
        assert await db.replica_usable() is False
    assert any("behind" in r.getMessage() for r in caplog.records)


def test_replica_status_without_a_replica(replica_state):
    assert db.replica_status() == {
        "configured": False,
        "in_use": False,
        "lag_s": None,
        "max_lag_s": 30.0,
        "error": None,
    }


async def test_replica_status_reflects_the_last_check(monkeypatch, replica_state):
    fake = FakeReadEngine(row=(True, 4.0))
    _use_fake_replica(monkeypatch, fake)
    await db.replica_usable()
    assert db.replica_status() == {
        "configured": True,
        "in_use": True,
        "lag_s": 4.0,
        "max_lag_s": 30.0,
        "error": None,
    }

    fake.connect_error = RuntimeError("gone")
    replica_state["checked_at"] -= db._REPLICA_CHECK_TTL_S + 1
    await db.replica_usable()
    status = db.replica_status()
    assert status["configured"] is True and status["in_use"] is False
    assert status["lag_s"] is None and "gone" in status["error"]


def test_replica_status_never_claims_use_without_a_replica(replica_state):
    replica_state["ok"] = True  # stale flag must not leak through when no replica exists
    status = db.replica_status()
    assert status["configured"] is False and status["in_use"] is False


# =========================================================================== #
# 7. get_read_session / get_read_session_context + routed endpoints
# =========================================================================== #
async def test_get_read_session_yields_the_primary_session_without_a_replica(replica_state):
    primary = object()
    agen = db.get_read_session(primary)
    assert await agen.__anext__() is primary
    await agen.aclose()


async def test_get_read_session_uses_the_replica_session_when_usable(monkeypatch):
    primary, replica = object(), object()
    state = {"entered": 0, "exited": 0}

    @asynccontextmanager
    async def _replica_ctx():
        state["entered"] += 1
        yield replica
        state["exited"] += 1

    async def _usable():
        return True

    monkeypatch.setattr(db, "replica_usable", _usable)
    monkeypatch.setattr(db, "_read_session", _replica_ctx)

    agen = db.get_read_session(primary)
    assert await agen.__anext__() is replica
    assert state == {"entered": 1, "exited": 0}
    with pytest.raises(StopAsyncIteration):
        await agen.__anext__()
    assert state == {"entered": 1, "exited": 1}  # the replica session is closed afterwards


async def test_get_read_session_falls_back_to_the_primary_when_unusable(monkeypatch):
    primary = object()

    async def _unusable():
        return False

    def _never():
        raise AssertionError("replica session must not be opened")

    monkeypatch.setattr(db, "replica_usable", _unusable)
    monkeypatch.setattr(db, "_read_session", _never)
    agen = db.get_read_session(primary)
    assert await agen.__anext__() is primary
    await agen.aclose()


async def test_get_session_override_still_applies_to_read_routes():
    """Read routes sit on ``Depends(get_session)``, so test/app overrides keep working.

    A standalone ``Depends(get_read_session)`` that opened its own session would
    bypass ``dependency_overrides[get_session]`` and hit the real engine.
    """
    app = FastAPI()

    @app.get("/probe")
    async def probe(session=Depends(db.get_read_session)):
        return {"tag": session.tag}

    async def _override():
        yield SimpleNamespace(tag="overridden-primary")

    app.dependency_overrides[db.get_session] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/probe")
    assert r.json() == {"tag": "overridden-primary"}


def test_get_read_session_context_follows_the_last_health_check(monkeypatch, replica_state):
    primary_marker, replica_marker = object(), object()
    monkeypatch.setattr(db, "_async_session", lambda: primary_marker)
    monkeypatch.setattr(db, "_read_session", lambda: replica_marker)

    # no replica configured: primary, whatever the stale flag says
    replica_state["ok"] = True
    assert db.get_read_session_context() is primary_marker

    monkeypatch.setattr(db, "read_engine", object())
    replica_state["ok"] = False
    assert db.get_read_session_context() is primary_marker
    replica_state["ok"] = True
    assert db.get_read_session_context() is replica_marker


class _CountingSession(AsyncSession):
    """Counts statements so a test can tell which database served a request."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.calls = 0

    async def execute(self, *a, **k):
        self.calls += 1
        return await super().execute(*a, **k)

    async def scalar(self, *a, **k):
        self.calls += 1
        return await super().scalar(*a, **k)

    async def scalars(self, *a, **k):
        self.calls += 1
        return await super().scalars(*a, **k)

    async def get(self, *a, **k):
        self.calls += 1
        return await super().get(*a, **k)


@pytest.fixture
async def two_databases():
    """A primary and a 'replica': two independent in-memory SQLite databases."""
    from llm_gateway.observability.store import get_live_stats

    get_live_stats().clear_minute_rollups()
    engines, sessions = [], []
    for _ in range(2):
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with eng.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        engines.append(eng)
        sessions.append(_CountingSession(eng, expire_on_commit=False))
    yield SimpleNamespace(primary=sessions[0], replica=sessions[1])
    get_live_stats().clear_minute_rollups()
    for s in sessions:
        await s.close()
    for e in engines:
        await e.dispose()


def _routed_app(dbs, monkeypatch, *, replica_usable: bool) -> FastAPI:
    from llm_gateway.routers import audit, dashboard, reports, spend

    monkeypatch.setattr(db, "read_engine", object())  # a replica is "configured"

    async def _usable():
        return replica_usable

    @asynccontextmanager
    async def _replica_session():
        yield dbs.replica

    monkeypatch.setattr(db, "replica_usable", _usable)
    monkeypatch.setattr(db, "_read_session", _replica_session)

    app = FastAPI()
    for router in (audit.router, dashboard.router, spend.router, reports.router, obs_api.router):
        app.include_router(router)
    user = SimpleNamespace(id="u-mgr", role=Role.MANAGER, is_superuser=False)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _primary():
        yield dbs.primary

    app.dependency_overrides[db.get_session] = _primary
    return app


READ_ROUTES = [
    "/admin/dashboard/overview",
    "/admin/dashboard/spend",
    "/admin/dashboard/top-models",
    "/admin/dashboard/summary",
    "/admin/dashboard/traffic-24h",
    "/admin/audit",
    "/admin/audit/event-types",
    "/admin/audit/compliance-report",
    "/admin/spend/summary",
    "/admin/spend/by-model",
    "/admin/reports/data",
    "/admin/observability/history?timeframe=1h",
    "/admin/observability/gpu-history?timeframe=1h",
]


@pytest.mark.parametrize("path", READ_ROUTES)
async def test_read_routes_use_the_replica_when_it_is_usable(two_databases, monkeypatch, path):
    app = _routed_app(two_databases, monkeypatch, replica_usable=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(path)
    assert r.status_code == 200, r.text
    assert two_databases.replica.calls > 0, "read route did not touch the replica"
    assert two_databases.primary.calls == 0, "read route leaked onto the primary"


@pytest.mark.parametrize("path", READ_ROUTES)
async def test_read_routes_use_the_primary_when_the_replica_is_unusable(two_databases, monkeypatch, path):
    app = _routed_app(two_databases, monkeypatch, replica_usable=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get(path)
    assert r.status_code == 200, r.text
    assert two_databases.primary.calls > 0
    assert two_databases.replica.calls == 0


async def test_audit_list_returns_the_replica_rows_when_usable(two_databases, monkeypatch):
    for sess, event_type in ((two_databases.primary, "from_primary"), (two_databases.replica, "from_replica")):
        sess.add(AuditLog(event_type=event_type, identity="admin", resource="r", decision="deny"))
        await sess.commit()
    for usable, expected in ((True, "from_replica"), (False, "from_primary")):
        app = _routed_app(two_databases, monkeypatch, replica_usable=usable)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            body = (await c.get("/admin/audit")).json()
        assert [i["event_type"] for i in body["items"]] == [expected]


async def test_spend_summary_returns_the_replica_rows_when_usable(two_databases, monkeypatch):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    two_databases.primary.add(SpendRecord(owner_id="primary-owner", model="m", provider="p", cost_usd=1.0, created_at=now))
    two_databases.replica.add(SpendRecord(owner_id="replica-owner", model="m", provider="p", cost_usd=2.0, created_at=now))
    await two_databases.primary.commit()
    await two_databases.replica.commit()

    app = _routed_app(two_databases, monkeypatch, replica_usable=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        rows = (await c.get("/admin/spend/summary")).json()
    assert [r["owner_id"] for r in rows] == ["replica-owner"]


async def test_pricing_reads_and_writes_stay_on_the_primary_even_with_a_usable_replica(two_databases, monkeypatch):
    """Read-your-writes: an admin editing prices must not read a lagging replica."""
    app = _routed_app(two_databases, monkeypatch, replica_usable=True)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        created = await c.post(
            "/admin/pricing",
            json={"model": "m-1", "provider": "p", "input_cost_per_1m": 1.0, "output_cost_per_1m": 2.0},
        )
        assert created.status_code == 201, created.text
        listed = await c.get("/admin/pricing")
        assert listed.status_code == 200 and [p["model"] for p in listed.json()] == ["m-1"]
    assert two_databases.replica.calls == 0


async def test_dashboard_overview_and_audit_work_with_the_standard_client_fixture(client):
    """Same ``client`` fixture other router tests use (full app, get_session overridden)."""
    overview = await client.get("/admin/dashboard/overview")
    assert overview.status_code == 200, overview.text
    assert {"headline", "alerts", "cache", "security", "backends"} <= set(overview.json())
    audit = await client.get("/admin/audit")
    assert audit.status_code == 200 and audit.json()["total"] == 0


# =========================================================================== #
# 8. leader._acquire_pg_advisory uses database.lock_engine
# =========================================================================== #
class _FakeLockEngine:
    def __init__(self, dialect: str, *, acquired: bool = True, connect_error: Exception | None = None):
        self.dialect = SimpleNamespace(name=dialect)
        self.acquired = acquired
        self.connect_error = connect_error
        self.connects = 0
        self.executed: list[tuple[str, dict | None]] = []
        self.conn_closed = False

    async def connect(self):
        self.connects += 1
        if self.connect_error:
            raise self.connect_error
        eng = self

        class _Conn:
            async def execution_options(self, **kw):
                eng.isolation_level = kw.get("isolation_level")
                return self

            async def execute(self, stmt, params=None):
                eng.executed.append((str(stmt), params))
                return SimpleNamespace(scalar=lambda: eng.acquired)

            async def close(self):
                eng.conn_closed = True

        return _Conn()


@pytest.fixture
def pristine_lock_state(monkeypatch):
    monkeypatch.setattr(leader_mod, "_pg_lock_conn", None)


async def test_advisory_lock_is_skipped_on_a_non_postgres_lock_engine(monkeypatch, pristine_lock_state):
    monkeypatch.setattr(db, "lock_engine", _FakeLockEngine("sqlite"))
    assert await leader_mod._acquire_pg_advisory("obs_leader") is None


async def test_advisory_lock_acquired_through_the_lock_engine(monkeypatch, pristine_lock_state):
    lock = _FakeLockEngine("postgresql")
    monkeypatch.setattr(db, "lock_engine", lock)
    assert await leader_mod._acquire_pg_advisory("obs_leader") is True
    (sql, params), = lock.executed
    assert "pg_try_advisory_lock(hashtext(:name))" in sql and params == {"name": "obs_leader"}
    assert leader_mod._pg_lock_conn is not None  # the connection stays pinned while we lead


async def test_advisory_lock_held_elsewhere_returns_false_and_releases_the_connection(monkeypatch, pristine_lock_state):
    lock = _FakeLockEngine("postgresql", acquired=False)
    monkeypatch.setattr(db, "lock_engine", lock)
    assert await leader_mod._acquire_pg_advisory("obs_leader") is False
    assert lock.conn_closed is True and leader_mod._pg_lock_conn is None


async def test_advisory_lock_never_touches_the_main_engine_behind_pgbouncer(monkeypatch, pristine_lock_state):
    """With PgBouncer the main engine pools per transaction: a session lock on it is wrong.

    Pre-change code imported ``engine`` and would have used the pooled one here.
    """
    pooled = _FakeLockEngine("postgresql", connect_error=AssertionError("main engine must not be used"))
    direct = _FakeLockEngine("postgresql")
    monkeypatch.setattr(db, "engine", pooled)
    monkeypatch.setattr(db, "lock_engine", direct)
    assert await leader_mod._acquire_pg_advisory("obs_leader") is True
    assert direct.connects == 1 and pooled.connects == 0


async def test_advisory_lock_errors_read_as_false_unless_asked_to_raise(monkeypatch, pristine_lock_state):
    monkeypatch.setattr(db, "lock_engine", _FakeLockEngine("postgresql", connect_error=ConnectionError("pg down")))
    assert await leader_mod._acquire_pg_advisory("obs_leader") is False
    with pytest.raises(ConnectionError):
        await leader_mod._acquire_pg_advisory("obs_leader", raise_errors=True)


# =========================================================================== #
# 9. init_db bootstrap
# =========================================================================== #
class _RecordingConn:
    def __init__(self, log: list[str], migrated: bool, fail_on: str | None = None):
        self.log, self.migrated, self.fail_on = log, migrated, fail_on

    async def execute(self, stmt):
        sql = str(stmt)
        self.log.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("permission denied")
        return SimpleNamespace(scalar=lambda: self.migrated)

    async def run_sync(self, fn, *a, **k):
        self.log.append(f"run_sync:{getattr(fn, '__name__', fn)}")


class _RecordingEngine:
    def __init__(self, name: str, log: list[str], migrated: bool, fail_on: str | None = None):
        self.name, self.log, self.migrated, self.fail_on = name, log, migrated, fail_on
        self.began = 0

    @asynccontextmanager
    async def begin(self):
        self.began += 1
        self.log.append(f"begin:{self.name}")
        yield _RecordingConn(self.log, self.migrated, self.fail_on)


def _pg_init_env(monkeypatch, *, migrated: bool, separate_lock_engine: bool = True, fail_on: str | None = None):
    log: list[str] = []
    main = _RecordingEngine("main", log, migrated, fail_on)
    lock = _RecordingEngine("lock", log, migrated, fail_on) if separate_lock_engine else main
    monkeypatch.setattr(db, "_DIRECT_URL", PG_URL)
    monkeypatch.setattr(db, "engine", main)
    monkeypatch.setattr(db, "lock_engine", lock)
    monkeypatch.delenv("DB_CREATE_ALL", raising=False)
    return log, main, lock


async def test_init_db_on_sqlite_still_creates_tables(monkeypatch):
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(db, "_DIRECT_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(db, "engine", eng)
    await db.init_db()
    async with eng.connect() as conn:
        names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    assert names and set(SQLModel.metadata.tables) <= names
    await eng.dispose()


async def test_init_db_skips_create_all_on_a_migrated_postgres(monkeypatch):
    log, main, lock = _pg_init_env(monkeypatch, migrated=True)
    await db.init_db()
    assert not any(s.startswith("run_sync") for s in log), log
    assert not any("advisory" in s for s in log), log
    assert any("to_regclass('alembic_version')" in s for s in log)
    # and the check ran on the direct lock engine, never the pooled one
    assert lock.began == 1 and main.began == 0


async def test_init_db_creates_tables_once_under_an_advisory_lock_on_a_fresh_postgres(monkeypatch):
    log, _main, lock = _pg_init_env(monkeypatch, migrated=False)
    await db.init_db()
    steps = [s for s in log if "to_regclass" in s or "advisory" in s or s.startswith("run_sync")]
    assert len(steps) == 3, log
    assert "to_regclass('alembic_version')" in steps[0]
    assert "pg_advisory_xact_lock(hashtext('llm_gateway_create_all'))" in steps[1]
    assert steps[2] == "run_sync:create_all"
    assert lock.began == 1


async def test_init_db_create_all_can_be_forced_on_a_migrated_postgres(monkeypatch):
    log, _main, _lock = _pg_init_env(monkeypatch, migrated=True)
    monkeypatch.setenv("DB_CREATE_ALL", "true")
    await db.init_db()
    assert any("pg_advisory_xact_lock" in s for s in log)
    assert "run_sync:create_all" in log


async def test_init_db_create_all_flag_is_case_insensitive(monkeypatch):
    log, _main, _lock = _pg_init_env(monkeypatch, migrated=True)
    monkeypatch.setenv("DB_CREATE_ALL", "TRUE")
    await db.init_db()
    assert "run_sync:create_all" in log


async def test_init_db_false_flag_does_not_force(monkeypatch):
    log, _main, _lock = _pg_init_env(monkeypatch, migrated=True)
    monkeypatch.setenv("DB_CREATE_ALL", "false")
    await db.init_db()
    assert "run_sync:create_all" not in log


async def test_init_db_uses_the_main_engine_when_there_is_no_separate_lock_engine(monkeypatch):
    log, main, lock = _pg_init_env(monkeypatch, migrated=False, separate_lock_engine=False)
    await db.init_db()
    assert main is lock and main.began == 1
    assert "run_sync:create_all" in log


async def test_init_db_swallows_bootstrap_errors(monkeypatch, caplog):
    """A replica must still start when the safety-net DDL is denied (migrate service owns the schema)."""
    _pg_init_env(monkeypatch, migrated=False, fail_on="pg_advisory_xact_lock")
    with caplog.at_level(logging.WARNING, logger=db.logger.name):
        await db.init_db()  # must not raise
    assert any("create_all safety check failed" in r.getMessage() for r in caplog.records)


# =========================================================================== #
# 10. alembic/env.py
# =========================================================================== #
def _run_python(code: str, *args: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "REDIS_URL": "", **(env_extra or {})}
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )


_SQLITE_MIGRATION_DRIVER = """
import json, os, sys
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine

db_path = sys.argv[1]
statements = []

@event.listens_for(Engine, "before_cursor_execute")
def _record(conn, cursor, statement, parameters, context, executemany):
    statements.append(statement)

def version():
    eng = create_engine(f"sqlite:///{db_path}")
    with eng.connect() as c:
        row = c.execute(text("select version_num from alembic_version")).fetchall()
    eng.dispose()
    return [r[0] for r in row]

cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))
script = ScriptDirectory.from_config(cfg)
head = script.get_current_head()
previous = script.get_revision(head).down_revision

command.upgrade(cfg, "head")
after_up = version()
eng = create_engine(f"sqlite:///{db_path}")
tables = sorted(inspect(eng).get_table_names())
eng.dispose()
command.upgrade(cfg, "head")          # second run: must be a no-op
after_second_up = version()
command.downgrade(cfg, "-1")
after_down = version()
command.upgrade(cfg, "head")
after_reup = version()

print("RESULT=" + json.dumps({
    "head": head, "previous": previous,
    "after_up": after_up, "after_second_up": after_second_up,
    "after_down": after_down, "after_reup": after_reup,
    "tables": tables,
    "advisory_statements": [s for s in statements if "advisory" in s.lower()],
}))
"""


def test_alembic_upgrade_downgrade_on_sqlite_is_unchanged_by_the_advisory_lock(tmp_path):
    """env.py only takes the migration lock on Postgres; SQLite must still migrate as before.

    Runs in a subprocess: env.py imports ``src.llm_gateway.models``, which would
    re-declare every table on this process's SQLModel metadata.
    """
    result = _run_python(
        _SQLITE_MIGRATION_DRIVER,
        str(tmp_path / "mig.db"),
        env_extra={"DATABASE_URL": f"sqlite:///{tmp_path / 'mig.db'}"},
    )
    assert result.returncode == 0, result.stderr[-3000:]
    line = next(ln for ln in result.stdout.splitlines() if ln.startswith("RESULT="))
    data = json.loads(line[len("RESULT="):])

    assert data["after_up"] == [data["head"]]
    assert data["after_second_up"] == [data["head"]]      # idempotent re-run
    assert data["after_down"] == [data["previous"]]       # downgrade -1 steps back exactly one
    assert data["after_reup"] == [data["head"]]
    assert {"apikey", "owner", "auditlog", "systemsetting", "alembic_version"} <= set(data["tables"])
    assert data["advisory_statements"] == []              # no Postgres-only SQL on SQLite


_ENV_PY_DRIVER = """
import contextlib, json, runpy, sys, types

dialect, mode = sys.argv[1], sys.argv[2]
events = []

class Conn:
    def __init__(self):
        self.dialect = types.SimpleNamespace(name=dialect)
    def execute(self, stmt, *a, **k):
        events.append(["execute", str(stmt)])
    def commit(self):
        events.append(["commit"])
    def rollback(self):
        events.append(["rollback"])
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        return False

class AsyncConn:
    # env.py runs migrations on the app's async driver via run_sync.
    async def __aenter__(self):
        return self
    async def __aexit__(self, *exc):
        return False
    async def run_sync(self, fn):
        return fn(Conn())

class Engine:
    def connect(self):
        return AsyncConn()
    async def dispose(self):
        events.append(["dispose"])

import sqlalchemy.ext.asyncio
sqlalchemy.ext.asyncio.async_engine_from_config = lambda *a, **k: Engine()

class Cfg:
    config_file_name = None
    config_ini_section = "alembic"
    def set_main_option(self, *a): pass
    def get_main_option(self, *a): return "x"
    def get_section(self, *a): return {"sqlalchemy.url": "x"}

def run_migrations():
    events.append(["migrate"])
    if mode == "fail":
        raise RuntimeError("migration blew up")

stub = types.SimpleNamespace(
    config=Cfg(),
    configure=lambda **kw: events.append(["configure"]),
    begin_transaction=contextlib.nullcontext,
    run_migrations=run_migrations,
    is_offline_mode=lambda: False,
)
import alembic
alembic.context = stub
sys.modules["alembic.context"] = stub

error = None
try:
    runpy.run_path("alembic/env.py", run_name="alembic_env_under_test")
except Exception as exc:
    error = f"{type(exc).__name__}: {exc}"
print("RESULT=" + json.dumps({"events": events, "error": error}))
"""


def _env_py_events(dialect: str, mode: str) -> dict:
    result = _run_python(_ENV_PY_DRIVER, dialect, mode, env_extra={"DATABASE_URL": "sqlite:///unused.db"})
    assert result.returncode == 0, result.stderr[-3000:]
    line = next(ln for ln in result.stdout.splitlines() if ln.startswith("RESULT="))
    return json.loads(line[len("RESULT="):])


def test_env_py_serialises_postgres_migrations_with_an_advisory_lock():
    """Pre-change env.py ran ``do_run_migrations`` without any lock."""
    out = _env_py_events("postgresql", "ok")
    assert out["error"] is None
    kinds = [e[0] for e in out["events"]]
    assert kinds == ["execute", "commit", "configure", "migrate", "rollback", "execute", "commit", "dispose"], out
    lock_sql, unlock_sql = out["events"][0][1], out["events"][5][1]
    assert "pg_advisory_lock(hashtext('llm_gateway_migrate'))" in lock_sql
    assert "pg_advisory_unlock(hashtext('llm_gateway_migrate'))" in unlock_sql  # same key as the lock


def test_env_py_releases_the_lock_when_a_migration_fails():
    out = _env_py_events("postgresql", "fail")
    assert out["error"] == "RuntimeError: migration blew up"  # the failure still surfaces
    kinds = [e[0] for e in out["events"]]
    assert kinds == ["execute", "commit", "configure", "migrate", "rollback", "execute", "commit"], out
    assert "pg_advisory_unlock" in out["events"][5][1]


def test_env_py_takes_no_lock_off_postgres():
    out = _env_py_events("sqlite", "ok")
    assert out["error"] is None
    assert [e[0] for e in out["events"]] == ["configure", "migrate", "dispose"], out


# =========================================================================== #
# 11. forget_push_state + delete routes
# =========================================================================== #
@pytest.fixture
def fake_redis(monkeypatch) -> FakeRedis:
    r = FakeRedis()

    async def _get():
        return r

    monkeypatch.setattr(poller, "_get_redis", _get)
    return r


@pytest.fixture
def no_redis(monkeypatch) -> None:
    async def _none():
        return None

    monkeypatch.setattr(poller, "_get_redis", _none)


@pytest.fixture(autouse=True)
def _fresh_remote_state(monkeypatch):
    monkeypatch.setattr(poller, "_remote_sig", None, raising=False)
    monkeypatch.setattr(poller, "_revision", 0)
    # is_leader() falls back to _last_leader, which any earlier test that ran a real poll
    # tick (test_obs_poller) leaves True on SQLite: pin it so "follower" really means follower.
    monkeypatch.setattr(leader_mod, "_last_leader", False)
    leader_mod.set_leader_override(None)
    yield
    leader_mod.set_leader_override(None)


def _both_keys(r: FakeRedis, name: str = "box1") -> None:
    r.kv[f"obs:push_host:{name}"] = json.dumps({"name": name, "gpus": []})
    r.kv[f"obs:push_node:{name}"] = json.dumps({"name": name, "cpu_pct": 1.0})


async def test_forget_push_state_node_deletes_only_the_node_key(fake_redis):
    _both_keys(fake_redis)
    await poller.forget_push_state("box1", "node")
    assert set(fake_redis.kv) == {"obs:push_host:box1"}


async def test_forget_push_state_host_deletes_only_the_gpu_host_key(fake_redis):
    _both_keys(fake_redis)
    await poller.forget_push_state("box1", "host")
    assert set(fake_redis.kv) == {"obs:push_node:box1"}


async def test_forget_push_state_defaults_to_the_gpu_host_key(fake_redis):
    _both_keys(fake_redis)
    await poller.forget_push_state("box1")
    assert set(fake_redis.kv) == {"obs:push_node:box1"}


async def test_forget_push_state_leaves_other_hosts_alone(fake_redis):
    _both_keys(fake_redis, "box1")
    _both_keys(fake_redis, "box2")
    await poller.forget_push_state("box1", "host")
    assert set(fake_redis.kv) == {"obs:push_node:box1", "obs:push_host:box2", "obs:push_node:box2"}


async def test_forget_push_state_without_redis_is_a_noop(no_redis):
    assert await poller.forget_push_state("box1", "node") is None


async def test_forget_push_state_swallows_redis_errors(monkeypatch):
    class _DeleteBroken(FakeRedis):
        async def delete(self, *keys):
            raise ConnectionError("redis down")

    async def _get():
        return _DeleteBroken()

    monkeypatch.setattr(poller, "_get_redis", _get)
    assert await poller.forget_push_state("box1", "node") is None  # must not raise


class _DeleteSession:
    """Session double for the delete routes: one existing row (or none)."""

    def __init__(self, row):
        self.row = row
        self.deleted: list[object] = []
        self.commits = 0

    async def get(self, model, key):
        return self.row

    async def execute(self, stmt, *a, **k):
        return SimpleNamespace(rowcount=0)

    async def delete(self, obj):
        self.deleted.append(obj)

    async def commit(self):
        self.commits += 1


def _admin_app(session) -> FastAPI:
    app = FastAPI()
    app.include_router(obs_api.router)
    user = SimpleNamespace(id="u-admin", role=Role.ADMIN, is_superuser=True)
    app.dependency_overrides[current_active_user] = lambda: user

    async def _sess():
        yield session

    app.dependency_overrides[db.get_session] = _sess
    return app


async def _delete(app, path: str):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.delete(path)


async def test_delete_gpu_host_forgets_pushed_state_and_live_entry(monkeypatch, fake_redis):
    """Old code left the Redis snapshot (60s TTL) and the live entry: the host reappeared."""
    _both_keys(fake_redis)
    monkeypatch.setattr(poller, "_hosts", {"box1": {"name": "box1"}, "other": {"name": "other"}})
    session = _DeleteSession(SimpleNamespace(name="box1"))

    r = await _delete(_admin_app(session), "/admin/observability/gpu-hosts/box1")

    assert r.status_code == 200 and r.json() == {"deleted": "box1"}
    assert set(poller._hosts) == {"other"}
    assert set(fake_redis.kv) == {"obs:push_node:box1"}  # the same-named node host is untouched
    assert session.deleted and session.commits == 1


async def test_delete_node_host_forgets_pushed_state_and_live_entry(monkeypatch, fake_redis):
    _both_keys(fake_redis)
    monkeypatch.setattr(poller, "_nodes", {"box1": {"name": "box1"}, "other": {"name": "other"}})
    session = _DeleteSession(SimpleNamespace(name="box1"))

    r = await _delete(_admin_app(session), "/admin/observability/node-hosts/box1")

    assert r.status_code == 200 and r.json() == {"deleted": "box1"}
    assert set(poller._nodes) == {"other"}
    assert set(fake_redis.kv) == {"obs:push_host:box1"}  # the same-named GPU host is untouched


@pytest.mark.parametrize("kind", ["gpu-hosts", "node-hosts"])
async def test_delete_unknown_host_is_404_and_forgets_nothing(monkeypatch, fake_redis, kind):
    _both_keys(fake_redis)
    monkeypatch.setattr(poller, "_hosts", {"box1": {"name": "box1"}})
    monkeypatch.setattr(poller, "_nodes", {"box1": {"name": "box1"}})

    r = await _delete(_admin_app(_DeleteSession(None)), f"/admin/observability/{kind}/box1")

    assert r.status_code == 404
    assert len(fake_redis.kv) == 2 and "box1" in poller._hosts and "box1" in poller._nodes


# =========================================================================== #
# 12. sync_remote_revision: leader vs follower
# =========================================================================== #
def _targets(r: FakeRedis, stamp: str) -> None:
    r.kv[poller.TARGETS_KEY] = json.dumps({"instance": "leader", "generated_at": stamp})


async def test_leader_ignores_its_own_targets_publish_but_still_tracks_pushes(fake_redis):
    """Counting the leader's own TARGETS_KEY write would rebuild the live view every tick."""
    leader_mod.set_leader_override(True)
    assert await poller.sync_remote_revision() is True  # first sighting
    base = poller.revision()

    _targets(fake_redis, "t1")
    assert await poller.sync_remote_revision() is False
    _targets(fake_redis, "t2")
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == base

    fake_redis.kv["obs:push_host:gpu-a"] = json.dumps({"name": "gpu-a", "fetched_at": "t1"})
    assert await poller.sync_remote_revision() is True  # a push landed on another replica
    fake_redis.kv["obs:push_node:node-1"] = json.dumps({"name": "node-1", "fetched_at": "t1"})
    assert await poller.sync_remote_revision() is True
    assert poller.revision() == base + 2

    _targets(fake_redis, "t3")
    assert await poller.sync_remote_revision() is False
    assert poller.revision() == base + 2


async def test_follower_tracks_targets_changes(fake_redis):
    leader_mod.set_leader_override(False)
    await poller.sync_remote_revision()
    base = poller.revision()

    _targets(fake_redis, "t1")
    assert await poller.sync_remote_revision() is True
    _targets(fake_redis, "t2")
    assert await poller.sync_remote_revision() is True
    assert await poller.sync_remote_revision() is False  # unchanged
    assert poller.revision() == base + 2


async def test_losing_leadership_starts_counting_targets_again(fake_redis):
    leader_mod.set_leader_override(True)
    _targets(fake_redis, "t1")
    await poller.sync_remote_revision()
    base = poller.revision()
    assert await poller.sync_remote_revision() is False

    leader_mod.set_leader_override(False)  # now another replica leads: its targets matter
    assert await poller.sync_remote_revision() is True
    assert poller.revision() == base + 1


# =========================================================================== #
# 13. ingest dedupe is keyed per kind
# =========================================================================== #
def _same_name_session(name: str = "box1"):
    def row(token, source, url):
        return SimpleNamespace(name=name, token_hash=ingest.hash_agent_token(token), enabled=True,
                               source=source, url=url)

    return FakeIngestSession(gpu_hosts=[row("gpu-token", "agent", f"http://{name}:9835")],
                             node_hosts=[row("node-token", "linux_agent", f"http://{name}:9100")])


async def test_node_push_is_not_deduplicated_against_a_gpu_host_with_the_same_name(fake_redis):
    """Old dedupe counter was keyed by name alone: node seq=1 after GPU seq=5 was dropped."""
    app = _ingest_app(_same_name_session())

    r1 = await _push(app, "gpu-token", _make_push_body("box1", seq=5, samples=[_make_sample(5, 71.0)]))
    r2 = await _push(app, "node-token", _node_push_body("box1", seq=1, cpu=9.0))

    assert r1.status_code == 200 and r1.json()["ack_seq"] == 5
    assert r2.status_code == 200, r2.text
    assert r2.json().get("deduplicated") is not True
    assert r2.json()["ack_seq"] == 1
    assert set(fake_redis.kv) == {"obs:push_host:box1", "obs:push_node:box1"}
    assert json.loads(fake_redis.kv["obs:push_node:box1"])["cpu_pct"] == 9.0
    assert json.loads(fake_redis.kv["obs:push_host:box1"])["gpus"][0]["util_pct"] == 71.0


async def test_each_kind_keeps_its_own_dedupe_counter(fake_redis):
    app = _ingest_app(_same_name_session())
    await _push(app, "gpu-token", _make_push_body("box1", seq=5, samples=[_make_sample(5)]))
    await _push(app, "node-token", _node_push_body("box1", seq=3))

    gpu_again = await _push(app, "gpu-token", _make_push_body("box1", seq=5, samples=[_make_sample(5)]))
    node_again = await _push(app, "node-token", _node_push_body("box1", seq=3))
    node_older = await _push(app, "node-token", _node_push_body("box1", seq=2))
    node_newer = await _push(app, "node-token", _node_push_body("box1", seq=4))

    assert gpu_again.json() == {**gpu_again.json(), "ack_seq": 5, "deduplicated": True}
    assert node_again.json()["deduplicated"] is True and node_again.json()["ack_seq"] == 3
    assert node_older.json()["deduplicated"] is True and node_older.json()["ack_seq"] == 3
    assert node_newer.json().get("deduplicated") is not True and node_newer.json()["ack_seq"] == 4


async def test_pushed_node_sample_cannot_override_gateway_owned_fields(fake_redis):
    """Sample extras are spread first so name/status/mode/source always come from the gateway."""
    import gzip

    sess = FakeIngestSession(node_hosts=[SimpleNamespace(
        name="node-1", token_hash=ingest.hash_agent_token("nt"), enabled=True,
        source="linux_agent", url="http://node-1:9100")])
    body = gzip.compress(json.dumps({
        "host": "node-1", "agent_version": "2.2.0", "seq": 1, "sent_at": "2026-12-08T08:00:00+00:00",
        "samples": [{"seq": 1, "ts": "2026-12-08T08:00:00+00:00", "cpu_pct": 4.0,
                     "name": "impostor", "status": "error", "mode": "pull", "source": "evil"}],
    }).encode())

    r = await _push(_ingest_app(sess), "nt", body)

    assert r.status_code == 200, r.text
    stored = json.loads(fake_redis.kv["obs:push_node:node-1"])
    assert (stored["name"], stored["status"], stored["mode"], stored["source"]) == (
        "node-1", "ok", "push", "linux_agent")
    assert stored["cpu_pct"] == 4.0
    assert poller._nodes["node-1"]["name"] == "node-1"


# =========================================================================== #
# 14. licensing manager: shared hardware ID + seat on shutdown
# =========================================================================== #
@pytest.fixture
def clean_hardware_id(monkeypatch):
    from llm_gateway.licensing import fingerprint

    monkeypatch.delenv("LICENCIA_HARDWARE_ID", raising=False)
    fingerprint.set_persisted_hardware_id(None)
    yield fingerprint
    fingerprint.set_persisted_hardware_id(None)


@pytest.fixture
async def settings_engine(tmp_path):
    """A file-backed SQLite so two sessions genuinely race on the primary key."""
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
    async with eng.begin() as conn:
        await conn.run_sync(lambda c: SystemSetting.__table__.create(c))
    yield eng
    await eng.dispose()


def _session_context(monkeypatch, factory) -> None:
    monkeypatch.setattr(db, "get_session_context", factory)


async def _stored_hardware_ids(eng) -> list[str]:
    async with AsyncSession(eng) as s:
        rows = (await s.execute(text("select value from systemsetting where key='LICENCIA_HARDWARE_ID'"))).all()
    return [r[0] for r in rows]


async def test_hardware_id_is_generated_and_persisted_on_first_start(monkeypatch, clean_hardware_id, settings_engine):
    from llm_gateway.licensing.client import get_licencia_client
    from llm_gateway.licensing.manager import _ensure_persisted_hardware_id

    _session_context(monkeypatch, lambda: AsyncSession(settings_engine, expire_on_commit=False))
    await _ensure_persisted_hardware_id()

    (stored,) = await _stored_hardware_ids(settings_engine)
    assert stored and clean_hardware_id._persisted_hardware_id == stored
    assert get_licencia_client().state.hardware_id == stored


async def test_hardware_id_race_loser_adopts_the_stored_id(monkeypatch, clean_hardware_id, settings_engine):
    """Two replicas start together; the loser's INSERT hits the PK and must adopt the winner's ID.

    Pre-change the IntegrityError was swallowed, the persisted ID was never set, and the
    loser presented the ephemeral host/MAC fingerprint: a second licence seat.
    """
    from llm_gateway.licensing.client import get_licencia_client
    from llm_gateway.licensing.manager import _ensure_persisted_hardware_id

    winner_id = "hw-written-by-the-other-replica"
    raced = {"done": False}

    class RacingSession(AsyncSession):
        async def execute(self, *a, **k):
            result = await super().execute(*a, **k)
            if not raced["done"]:  # right after our SELECT found nothing, the other replica commits
                raced["done"] = True
                async with AsyncSession(settings_engine) as other:
                    other.add(SystemSetting(key="LICENCIA_HARDWARE_ID", value=winner_id))
                    await other.commit()
            return result

    _session_context(monkeypatch, lambda: RacingSession(settings_engine, expire_on_commit=False))
    await _ensure_persisted_hardware_id()

    assert raced["done"] is True
    assert clean_hardware_id._persisted_hardware_id == winner_id
    assert clean_hardware_id.generate_hardware_id() == winner_id
    assert get_licencia_client().state.hardware_id == winner_id
    assert clean_hardware_id.generate_hardware_id() != clean_hardware_id.compute_ephemeral_hardware_id()
    assert await _stored_hardware_ids(settings_engine) == [winner_id]  # the winner's row is untouched


async def test_hardware_id_commit_failure_with_no_stored_row_does_not_fall_back_to_ephemeral(
    monkeypatch, clean_hardware_id, settings_engine
):
    from llm_gateway.licensing.client import get_licencia_client
    from llm_gateway.licensing.manager import _ensure_persisted_hardware_id

    class FailingCommit(AsyncSession):
        async def commit(self):
            raise RuntimeError("disk full")

    before = get_licencia_client().state.hardware_id
    _session_context(monkeypatch, lambda: FailingCommit(settings_engine, expire_on_commit=False))
    await _ensure_persisted_hardware_id()  # swallowed, as before

    assert clean_hardware_id._persisted_hardware_id is None
    assert get_licencia_client().state.hardware_id == before
    assert await _stored_hardware_ids(settings_engine) == []


async def test_existing_hardware_id_is_loaded_not_regenerated(monkeypatch, clean_hardware_id, settings_engine):
    from llm_gateway.licensing.client import get_licencia_client
    from llm_gateway.licensing.manager import _ensure_persisted_hardware_id

    async with AsyncSession(settings_engine) as s:
        s.add(SystemSetting(key="LICENCIA_HARDWARE_ID", value="  hw-existing  "))
        await s.commit()
    _session_context(monkeypatch, lambda: AsyncSession(settings_engine, expire_on_commit=False))
    await _ensure_persisted_hardware_id()

    assert clean_hardware_id._persisted_hardware_id == "hw-existing"
    assert get_licencia_client().state.hardware_id == "hw-existing"
    assert await _stored_hardware_ids(settings_engine) == ["  hw-existing  "]


@pytest.mark.parametrize("replicas, deactivates", [
    (None, True),    # unset: single replica
    ("", True),
    ("1", True),
    ("0", True),
    ("junk", True),  # unparsable: treated as one replica
    ("2", False),
    ("5", False),
])
async def test_stop_licensing_releases_the_seat_only_for_a_single_replica(monkeypatch, replicas, deactivates):
    from unittest.mock import AsyncMock, patch

    from llm_gateway.licensing.manager import stop_licensing

    if replicas is None:
        monkeypatch.delenv("GATEWAY_REPLICAS", raising=False)
    else:
        monkeypatch.setenv("GATEWAY_REPLICAS", replicas)
    with patch("llm_gateway.licensing.manager.get_licencia_client") as get_client:
        client = AsyncMock()
        get_client.return_value = client
        await stop_licensing()
    assert client.deactivate.await_count == (1 if deactivates else 0)


# =========================================================================== #
# 15. _save_setting publishes cache invalidations
# =========================================================================== #
@pytest.fixture
def published(monkeypatch) -> list[tuple[str, str | None]]:
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr("llm_gateway.cache_bus.publish_invalidation",
                        lambda name, key=None: calls.append((name, key)))
    return calls


class _SettingsSession:
    def __init__(self):
        self.rows: dict[str, object] = {}
        self.commits = 0

    async def get(self, model, key):
        return self.rows.get(key)

    def add(self, obj):
        self.rows[obj.key] = obj

    async def commit(self):
        self.commits += 1


async def test_put_groups_publishes_a_settings_invalidation(published):
    """The only PUT route backed by ``_save_setting``: other replicas must drop their copy."""
    from llm_gateway.services.config_service import _settings_cache

    session = _SettingsSession()
    _settings_cache.set(obs_api.OVERRIDES_KEY, "stale")
    async with AsyncClient(transport=ASGITransport(app=_admin_app(session)), base_url="http://t") as c:
        r = await c.put("/admin/observability/groups", json={"overrides": {"llama": ["llama3*"]}})

    assert r.status_code == 200, r.text
    assert published == [("config.settings", obs_api.OVERRIDES_KEY)]
    assert _settings_cache.get(obs_api.OVERRIDES_KEY) == (False, None)  # local copy dropped too
    assert session.rows[obs_api.OVERRIDES_KEY].value == '{"llama": ["llama3*"]}'


async def test_save_setting_scope_rules_also_clears_the_policy_cache_and_publishes(published):
    from llm_gateway import policy

    policy._rules_cache.set("rules", ["stale"])
    await obs_api._save_setting(_SettingsSession(), "SCOPE_RULES", "[]")

    assert published == [("config.settings", "SCOPE_RULES"), ("policy.rules", None)]
    assert policy._rules_cache.get("rules") == (False, None)


async def test_save_setting_other_keys_leave_the_policy_cache_alone(published):
    from llm_gateway import policy

    policy._rules_cache.set("rules", ["keep"])
    try:
        await obs_api._save_setting(_SettingsSession(), "OBS_MODEL_GROUPS", "{}")
        assert published == [("config.settings", "OBS_MODEL_GROUPS")]
        assert policy._rules_cache.get("rules") == (True, ["keep"])
    finally:
        policy._rules_cache.clear()


async def test_save_setting_updates_an_existing_row_before_publishing(published):
    session = _SettingsSession()
    session.rows["K"] = SimpleNamespace(key="K", value="old", updated_at=None)
    await obs_api._save_setting(session, "K", "new")
    assert session.rows["K"].value == "new" and session.rows["K"].updated_at is not None
    assert session.commits == 1 and published == [("config.settings", "K")]


async def test_save_setting_publishes_only_after_the_commit(monkeypatch):
    order: list[str] = []

    class _Session(_SettingsSession):
        async def commit(self):
            order.append("commit")

    monkeypatch.setattr("llm_gateway.cache_bus.publish_invalidation", lambda *a, **k: order.append("publish"))
    await obs_api._save_setting(_Session(), "K", "v")
    assert order == ["commit", "publish"]  # a peer must never refetch before the write is visible


def test_settings_and_policy_caches_are_registered_on_the_bus():
    """Without registration a peer's invalidation message has nothing to clear."""
    from llm_gateway import cache_bus, policy
    from llm_gateway.services.config_service import _settings_cache

    assert cache_bus.bus._caches["config.settings"] is _settings_cache
    assert cache_bus.bus._caches["policy.rules"] is policy._rules_cache



# --------------------------------------------------------------------------- #
# Review fixes: replica probe bound, attrs override scope, missing lock engine
# --------------------------------------------------------------------------- #
def test_session_attrs_env_override_never_applies_to_read_url(monkeypatch):
    import llm_gateway.database as db

    monkeypatch.setenv("DATABASE_TARGET_SESSION_ATTRS", "read-write")
    single = "postgresql+asyncpg://u:p@replica:5432/db"
    assert db._with_session_attrs(single, "prefer-standby", env_override=False) == single
    multi = "postgresql+asyncpg://u:p@/db?host=r1:5432&host=r2:5432"
    out = db._with_session_attrs(multi, "prefer-standby", env_override=False)
    assert "target_session_attrs=prefer-standby" in out
    # The primary still honours the override.
    assert "target_session_attrs=read-write" in db._with_session_attrs(single, "read-write")


def test_read_engine_sets_a_short_connect_timeout(monkeypatch):
    import llm_gateway.database as db

    captured = {}

    def fake_create(url, **kw):
        captured.update(kw)
        return object()

    monkeypatch.setattr(db, "_READ_URL", "postgresql+asyncpg://u:p@replica:5432/db")
    monkeypatch.setattr(db, "create_async_engine", fake_create)
    db._build_read_engine(object())
    assert captured["connect_args"] == {"timeout": db._REPLICA_CONNECT_TIMEOUT_S}


@pytest.mark.asyncio
async def test_replica_probe_bounds_a_hanging_connect(monkeypatch):
    import asyncio
    import time as _time
    import llm_gateway.database as db

    class Hanging:
        def connect(self):
            class Ctx:
                async def __aenter__(self_inner):
                    await asyncio.sleep(3600)

                async def __aexit__(self_inner, *a):
                    return False

            return Ctx()

    monkeypatch.setattr(db, "read_engine", Hanging())
    monkeypatch.setattr(db, "_REPLICA_CONNECT_TIMEOUT_S", 0.05)
    db._replica_state.update(ok=True, checked_at=float("-inf"), lag_s=None, error=None)
    started = _time.monotonic()
    assert await db.replica_usable() is False
    assert _time.monotonic() - started < 2.0
    assert db.replica_status()["error"]  # named even when str(exc) is empty
    db._replica_state.update(ok=False, checked_at=float("-inf"), lag_s=None, error=None)


@pytest.mark.asyncio
async def test_leader_without_lock_engine_never_self_elects(monkeypatch):
    import llm_gateway.database as db
    from llm_gateway.observability import leader

    monkeypatch.setattr(db, "lock_engine", None)
    assert await leader._acquire_pg_advisory("k") is False
