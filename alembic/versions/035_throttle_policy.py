"""Add per-project adaptive throttling policy config

Revision ID: 035_throttle_policy
Revises: 034_context_project_key_config
Create Date: 2026-12-22

Adds:
- ``throttle_config`` (nullable JSON) to ``owner`` for per-project adaptive
  throttling & fallback override configs (null fields inherit global).

Guarded like 026-034: column is added only if missing and dropped only if
present, using ``batch_alter_table`` for SQLite + Postgres safety.
"""

from alembic import op
import sqlalchemy as sa

revision = "035_throttle_policy"
down_revision = "034_context_project_key_config"
branch_labels = None
depends_on = None

_TABLE = "owner"
_COLUMN = "throttle_config"


def _columns(insp: sa.Inspector, table: str) -> set[str]:
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    cols = _columns(insp, _TABLE)
    if cols and _COLUMN not in cols:
        op.add_column(_TABLE, sa.Column(_COLUMN, sa.JSON(), nullable=True))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    cols = _columns(insp, _TABLE)
    if _COLUMN in cols:
        with op.batch_alter_table(_TABLE) as batch:
            batch.drop_column(_COLUMN)
