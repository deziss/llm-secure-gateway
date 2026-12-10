"""Database engines: primary, optional read replica, optional PgBouncer.

Environment:

* ``DATABASE_URL``: the primary (writes and consistent reads). For HA it may
  list several hosts, e.g.
  ``postgresql+asyncpg://u:p@/db?host=pg-a:5432&host=pg-b:5432``; the engine
  then connects only to the host that accepts writes
  (``target_session_attrs=read-write``, override with
  ``DATABASE_TARGET_SESSION_ATTRS``).
* ``PGBOUNCER_URL``: route through PgBouncer in transaction-pooling mode
  (NullPool, asyncpg statement caches off, unique prepared-statement names).
  Session-level features (the observability leader's advisory lock) always
  use a small direct engine on ``DATABASE_URL``.
* ``DATABASE_READ_URL``: optional streaming replica for lag-tolerant reads
  (dashboards, history, lists). Used only while it answers and its replay
  lag is below ``DATABASE_READ_MAX_LAG_S`` (default 30); otherwise reads go
  to the primary.
* ``DB_POOL_SIZE`` / ``DB_MAX_OVERFLOW`` / ``DB_POOL_TIMEOUT`` /
  ``DB_POOL_RECYCLE``: per-replica pool sizing. Keep
  ``replicas x (pool_size + max_overflow)`` below Postgres ``max_connections``.

After a failover the old primary turns read-only; a "read-only transaction"
error is treated like a dropped connection, so the pool reconnects to the
new primary instead of failing writes until restart.

Schema migrations are handled by ``scripts/migrate.py`` (the ``migrate``
service). ``init_db()`` only creates tables on a database that has never been
migrated (and always on SQLite tests).
"""

import asyncio
import logging
import os
import time
import uuid

from sqlmodel import SQLModel
from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

logger = logging.getLogger(__name__)

# Import User model to register with SQLModel
from .auth.models import User  # noqa: F401
from .models import LLMBackend, LLMBot, LLMBotMessage, LLMBotResponse, FallbackChain, ModelAlias, SpendRecord, CachedResponse, ModelPricing  # noqa: F401


_DIRECT_URL = os.getenv("DATABASE_URL", "postgresql+asyncpg://gateway:password@postgres:5432/gateway_db")
_PGBOUNCER_URL = os.getenv("PGBOUNCER_URL", "")
_READ_URL = os.getenv("DATABASE_READ_URL", "")
_SQL_ECHO = os.getenv("SQL_ECHO", "false").lower() == "true"


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        logger.warning("%s is not an integer; using %d", name, default)
        return default
    return max(lo, min(hi, value))


def _pool_kwargs() -> dict:
    return dict(
        pool_size=_int_env("DB_POOL_SIZE", 10, 1, 500),
        max_overflow=_int_env("DB_MAX_OVERFLOW", 20, 0, 1000),
        pool_timeout=_int_env("DB_POOL_TIMEOUT", 5, 1, 300),
        pool_recycle=_int_env("DB_POOL_RECYCLE", 1800, 30, 86400),
        pool_pre_ping=True,
    )


def _is_sqlite(url: str) -> bool:
    return "sqlite" in url


def _is_asyncpg(url: str) -> bool:
    return url.startswith("postgresql+asyncpg")


def _with_session_attrs(url: str, default: str, *, env_override: bool = True) -> str:
    """Add ``target_session_attrs`` to a multi-host asyncpg URL that lacks it.

    ``DATABASE_TARGET_SESSION_ATTRS`` applies to the primary only: on the read
    URL a ``read-write`` override would make asyncpg refuse the standby.
    """
    if not _is_asyncpg(url):
        return url
    from sqlalchemy.engine import make_url

    u = make_url(url)
    hosts = u.query.get("host")
    multi = isinstance(hosts, tuple) and len(hosts) > 1
    if "target_session_attrs" in u.query:
        return url
    fallback = default if multi else ""
    attrs = os.getenv("DATABASE_TARGET_SESSION_ATTRS", fallback) if env_override else fallback
    if not attrs:
        return url
    return u.update_query_dict({"target_session_attrs": attrs}).render_as_string(hide_password=False)


def _pgbouncer_kwargs(url: str) -> tuple[str, dict]:
    """URL + connect args that make asyncpg safe behind transaction pooling.

    PgBouncer hands each transaction to any server connection, so cached or
    named prepared statements collide ("prepared statement already exists").
    """
    if not _is_asyncpg(url):
        return url, {}
    from sqlalchemy.engine import make_url

    u = make_url(url).update_query_dict({"prepared_statement_cache_size": "0"})
    connect_args = {
        "statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid.uuid4().hex}__",
    }
    return u.render_as_string(hide_password=False), connect_args


_READ_ONLY_SQLSTATES = {"25006"}  # read_only_sql_transaction


def _is_read_only_error(exc: BaseException | None) -> bool:
    seen = 0
    while exc is not None and seen < 5:
        code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if code in _READ_ONLY_SQLSTATES or "read-only transaction" in str(exc):
            return True
        exc = exc.__cause__ or getattr(exc, "orig", None)
        seen += 1
    return False


def _install_failover_hook(eng) -> None:
    """Treat "read-only transaction" (old primary after failover) as a disconnect.

    SQLAlchemy then drops the connection and, with ``pool_pre_ping``, replaces
    pooled connections, which reconnect to whichever host now accepts writes.
    """
    from sqlalchemy import event

    @event.listens_for(eng.sync_engine, "handle_error")
    def _on_error(context):  # pragma: no cover - exercised via _is_read_only_error
        if _is_read_only_error(context.original_exception):
            logger.warning("database: write hit a read-only server (failover?); reconnecting")
            context.is_disconnect = True


def _build_engine():
    """Try PgBouncer first; fall back to direct connection."""
    # PgBouncer in transaction mode requires NullPool (PgBouncer owns the pool)
    if _PGBOUNCER_URL:
        try:
            from sqlalchemy.pool import NullPool

            url, connect_args = _pgbouncer_kwargs(_PGBOUNCER_URL)
            eng = create_async_engine(
                url,
                echo=_SQL_ECHO,
                future=True,
                poolclass=NullPool,
                connect_args=connect_args,
            )
            logger.info("Using PgBouncer at %s", _PGBOUNCER_URL.split("@")[-1])
            _install_failover_hook(eng)
            return eng
        except Exception as exc:
            logger.warning("PgBouncer init failed (%s), falling back to direct DB", exc)

    logger.info("Using direct database connection")

    # SQLite (used in tests) doesn't support pool_size/max_overflow
    if _is_sqlite(_DIRECT_URL):
        return create_async_engine(_DIRECT_URL, echo=_SQL_ECHO, future=True)

    eng = create_async_engine(
        _with_session_attrs(_DIRECT_URL, "read-write"),
        echo=_SQL_ECHO,
        future=True,
        **_pool_kwargs(),
    )
    _install_failover_hook(eng)
    return eng


def _build_lock_engine(main_engine):
    """Engine for session-level locks: never through transaction pooling."""
    if not _PGBOUNCER_URL or _is_sqlite(_DIRECT_URL):
        return main_engine
    try:
        eng = create_async_engine(
            _with_session_attrs(_DIRECT_URL, "read-write"),
            echo=_SQL_ECHO,
            future=True,
            pool_size=1,
            max_overflow=1,
            pool_pre_ping=True,
        )
        _install_failover_hook(eng)
        return eng
    except Exception as exc:  # pragma: no cover - bad URL already fails the main engine
        logger.warning("direct lock engine init failed (%s); leader lock disabled", exc)
        return None


_REPLICA_CONNECT_TIMEOUT_S = 2.0


def _build_read_engine(main_engine):
    """Engine for the read replica, or the primary when none is configured."""
    if not _READ_URL or _is_sqlite(_READ_URL):
        return main_engine
    try:
        eng = create_async_engine(
            _with_session_attrs(_READ_URL, "prefer-standby", env_override=False),
            echo=_SQL_ECHO,
            future=True,
            # Fail fast on a host that drops packets: the default asyncpg
            # connect timeout (60 s) would stall every replica-routed read.
            connect_args={"timeout": _REPLICA_CONNECT_TIMEOUT_S} if _is_asyncpg(_READ_URL) else {},
            **_pool_kwargs(),
        )
        logger.info("Read replica configured at %s", _READ_URL.split("@")[-1])
        return eng
    except Exception as exc:
        logger.warning("read replica init failed (%s); reads use the primary", exc)
        return main_engine


engine = _build_engine()
lock_engine = _build_lock_engine(engine)
read_engine = _build_read_engine(engine)

# Single sessionmaker instance — never create one inside a per-request function
_async_session = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
_read_session = sessionmaker(read_engine, class_=AsyncSession, expire_on_commit=False)


# --------------------------------------------------------------------------- #
# Read-replica health
# --------------------------------------------------------------------------- #
_REPLICA_CHECK_TTL_S = 5.0
_replica_state: dict = {"ok": False, "checked_at": float("-inf"), "lag_s": None, "error": None}
_replica_lock = asyncio.Lock()

_LAG_SQL = text(
    "SELECT pg_is_in_recovery(), CASE "
    "WHEN NOT pg_is_in_recovery() THEN 0 "
    "WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0 "
    "ELSE COALESCE(EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp()), 0) END"
)


def _max_lag_s() -> float:
    try:
        return max(0.0, float(os.getenv("DATABASE_READ_MAX_LAG_S", "30")))
    except ValueError:
        return 30.0


async def replica_usable() -> bool:
    """True when reads may go to the replica (it answers and is not too far behind).

    Checked at most every few seconds; an idle primary does not count as lag
    (receive == replay LSN means the replica is caught up).
    """
    if read_engine is engine:
        return False
    now = time.monotonic()
    if now - _replica_state["checked_at"] < _REPLICA_CHECK_TTL_S:
        return _replica_state["ok"]
    async with _replica_lock:
        if time.monotonic() - _replica_state["checked_at"] < _REPLICA_CHECK_TTL_S:
            return _replica_state["ok"]
        async def _probe() -> float:
            async with read_engine.connect() as conn:
                row = (await conn.execute(_LAG_SQL)).one()
            return float(row[1] or 0)

        try:
            # Bound connect + query together: a black-holed replica must cost
            # one short probe per TTL, not a stalled request queue.
            lag = await asyncio.wait_for(_probe(), timeout=_REPLICA_CONNECT_TIMEOUT_S + 1.0)
            ok = lag <= _max_lag_s()
            if not ok and _replica_state["ok"]:
                logger.warning("read replica %.1fs behind (max %.0fs); reading from primary", lag, _max_lag_s())
            _replica_state.update(ok=ok, lag_s=lag, error=None)
        except Exception as exc:
            if _replica_state["ok"]:
                logger.warning("read replica unavailable (%s); reading from primary", exc)
            _replica_state.update(ok=False, lag_s=None, error=(str(exc) or type(exc).__name__)[:200])
        _replica_state["checked_at"] = time.monotonic()
        return _replica_state["ok"]


def replica_status() -> dict:
    """Last replica check, for health/status endpoints."""
    return {
        "configured": read_engine is not engine,
        "in_use": bool(_replica_state["ok"]) and read_engine is not engine,
        "lag_s": _replica_state["lag_s"],
        "max_lag_s": _max_lag_s(),
        "error": _replica_state["error"],
    }


# --------------------------------------------------------------------------- #
# Schema bootstrap
# --------------------------------------------------------------------------- #
async def init_db() -> None:
    """Initialize the database.

    PostgreSQL: the schema belongs to alembic (``scripts/migrate.py``). Once a
    database has an ``alembic_version`` table, nothing is created here, so N
    replicas starting together never race on DDL. A database that was never
    migrated gets ``create_all`` once, serialised by an advisory lock.
    ``DB_CREATE_ALL=true`` forces the old always-create behaviour.

    SQLite (tests): creates all tables from SQLModel metadata.
    """
    if _is_sqlite(_DIRECT_URL):
        # Tests use in-memory SQLite — always create tables
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        return

    force = os.getenv("DB_CREATE_ALL", "false").lower() == "true"
    target = lock_engine or engine
    try:
        async with target.begin() as conn:
            migrated = (await conn.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL"))).scalar()
            if migrated and not force:
                logger.info("schema managed by migrations; skipping create_all")
                return
            await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('llm_gateway_create_all'))"))
            await conn.run_sync(SQLModel.metadata.create_all)
    except Exception as exc:
        logger.warning("create_all safety check failed (expected if migrate service ran): %s", exc)


async def get_session() -> AsyncSession:
    async with _async_session() as session:
        yield session


async def get_read_session(primary: AsyncSession = Depends(get_session)) -> AsyncSession:
    """FastAPI dependency for lag-tolerant reads (replica when healthy, else primary).

    Builds on ``get_session`` (an AsyncSession opens no connection until used),
    so dependency overrides of ``get_session`` in tests still apply. Never use
    for auth, permission checks, or reads that must see a write the same user
    just made.
    """
    if await replica_usable():
        async with _read_session() as session:
            yield session
    else:
        yield primary


def get_read_session_context():
    """Context-manager twin of ``get_read_session`` for non-request code.

    Resolves the replica choice from the last health check (no I/O here).
    """
    usable = read_engine is not engine and _replica_state["ok"]
    return (_read_session if usable else _async_session)()




def get_session_context():
    """Return an async session context manager."""
    return _async_session()
