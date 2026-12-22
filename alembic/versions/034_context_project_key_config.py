"""Add per-project/per-key RCM config and session api_key_prefix

Revision ID: 034_context_project_key_config
Revises: 033_context_hardening
Create Date: 2026-12-22

Adds:
- ``context_config`` (nullable JSON) to ``apikey`` and ``owner`` for per-key
  and per-project Redis Context Manager (RCM) override configs.
- ``api_key_prefix`` (nullable VARCHAR(64), indexed) to ``context_sessions``
  to record the non-secret API key prefix that last updated each session.

Guarded like 026-033: columns and indexes are added only if missing and
dropped only if present, using ``batch_alter_table`` for SQLite + Postgres safety.
"""

from alembic import op
import sqlalchemy as sa

revision = "034_context_project_key_config"
down_revision = "033_context_hardening"
branch_labels = None
depends_on = None

_SESSION_TABLE = "context_sessions"
_SESSION_COL = "api_key_prefix"
_SESSION_IDX = "ix_context_sessions_api_key_prefix"


def _columns(insp: sa.Inspector, table: str) -> set[str]:
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _indexes(insp: sa.Inspector, table: str) -> set[str]:
    if not insp.has_table(table):
        return set()
    return {idx["name"] for idx in insp.get_indexes(table) if idx.get("name")}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())

    for table in ("apikey", "owner"):
        cols = _columns(insp, table)
        if cols and "context_config" not in cols:
            op.add_column(table, sa.Column("context_config", sa.JSON(), nullable=True))

    sess_cols = _columns(insp, _SESSION_TABLE)
    if sess_cols:
        if _SESSION_COL not in sess_cols:
            op.add_column(
                _SESSION_TABLE,
                sa.Column(_SESSION_COL, sa.String(length=64), nullable=True),
            )
        sess_idxs = _indexes(sa.inspect(op.get_bind()), _SESSION_TABLE)
        if _SESSION_IDX not in sess_idxs:
            op.create_index(_SESSION_IDX, _SESSION_TABLE, [_SESSION_COL])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())

    sess_cols = _columns(insp, _SESSION_TABLE)
    if sess_cols:
        sess_idxs = _indexes(insp, _SESSION_TABLE)
        with op.batch_alter_table(_SESSION_TABLE) as batch:
            if _SESSION_IDX in sess_idxs:
                batch.drop_index(_SESSION_IDX)
            if _SESSION_COL in sess_cols:
                batch.drop_column(_SESSION_COL)

    for table in ("owner", "apikey"):
        cols = _columns(insp, table)
        if "context_config" in cols:
            with op.batch_alter_table(table) as batch:
                batch.drop_column("context_config")
