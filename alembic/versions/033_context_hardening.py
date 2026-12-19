"""Hardening for context manager tables (persist prefix_len)

Revision ID: 033_context_hardening
Revises: 032_context_sessions
Create Date: 2026-12-19

Adds ``prefix_len`` to ``context_sessions`` so the stable prompt-prefix length
survives Redis eviction/restarts and can be compared consistently across workers.

Guarded like 026-032: column is added only if missing and dropped only if present.
"""

from alembic import op
import sqlalchemy as sa

revision = "033_context_hardening"
down_revision = "032_context_sessions"
branch_labels = None
depends_on = None

_TABLE = "context_sessions"
_COLUMN = "prefix_len"


def _columns() -> set[str]:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return set()
    return {c["name"] for c in insp.get_columns(_TABLE)}


def upgrade() -> None:
    cols = _columns()
    if not cols:
        return
    if _COLUMN not in cols:
        op.add_column(
            _TABLE,
            sa.Column(_COLUMN, sa.Integer(), nullable=False, server_default="0"),
        )


def downgrade() -> None:
    if _COLUMN in _columns():
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
