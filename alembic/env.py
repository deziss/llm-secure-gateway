"""Alembic environment — supports both async (online) and offline modes.

Reads DATABASE_URL from the environment (default: asyncpg PostgreSQL) and
connects with the same async driver as the app (asyncpg, aiosqlite), so the
image needs no second, synchronous Postgres driver.
"""

import asyncio
import os
import sys
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

from sqlmodel import SQLModel

# Ensure project src is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from src.llm_gateway.models import *  # noqa: F401,F403
from src.llm_gateway.auth.models import *  # noqa: F401,F403
from src.llm_gateway.mcp.models import *  # noqa: F401,F403

config = context.config

def _async_url(url: str) -> str:
    """The app's async driver. Older configs may still name psycopg2 or no driver."""
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql+asyncpg://" + url[len("postgresql+psycopg2://"):]
    if url.startswith(("postgresql://", "postgres://")):
        return "postgresql+asyncpg://" + url.split("://", 1)[1]
    if url.startswith("sqlite://"):
        return "sqlite+aiosqlite://" + url[len("sqlite://"):]
    return url


database_url = _async_url(os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://gateway:password@postgres:5432/gateway_db",
))
# ConfigParser interpolation: a literal % in the URL (encoded password) must be doubled.
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = SQLModel.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode (generates SQL without connecting)."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def _migrate_locked(connection) -> None:
    # Several gateway replicas (or k8s pods) may run migrations at once.
    # A session-level advisory lock makes them take turns: the first one
    # upgrades, the rest find the schema already at head.
    from sqlalchemy import text

    is_pg = connection.dialect.name == "postgresql"
    if is_pg:
        connection.execute(text("SELECT pg_advisory_lock(hashtext('llm_gateway_migrate'))"))
        connection.commit()
    try:
        do_run_migrations(connection)
    finally:
        if is_pg:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(hashtext('llm_gateway_migrate'))"))
            connection.commit()


async def _run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_migrate_locked)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode (connects to the database)."""
    asyncio.run(_run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
