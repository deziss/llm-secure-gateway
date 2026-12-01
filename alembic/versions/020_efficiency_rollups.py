"""Prefix-cache and spec-decode efficiency rollup columns.

Adds dedicated sum+count pairs to ``model_telemetry_rollups`` so minute-level
history can average the prefix-cache hit ratio and speculative-decoding
acceptance ratio. Their own counts matter: engines that publish no prefix
counters (or run without speculation) must not dilute the average the way a
shared scrape-count divisor would.

Revision ID: 020_efficiency_rollups
Revises: 019_prompt_exemplars
Create Date: 2026-02-14
"""
from alembic import op
import sqlalchemy as sa

revision = "020_efficiency_rollups"
down_revision = "019_prompt_exemplars"
branch_labels = None
depends_on = None

_COLUMNS = [
    ("prefix_hit_pct_sum", sa.Float(), 0.0),
    ("prefix_hit_count", sa.Integer(), 0),
    ("spec_accept_pct_sum", sa.Float(), 0.0),
    ("spec_accept_count", sa.Integer(), 0),
]


def upgrade() -> None:
    bind = op.get_bind()
    existing = {c["name"] for c in sa.inspect(bind).get_columns("model_telemetry_rollups")}
    for name, sa_type, default in _COLUMNS:
        if name in existing:
            continue
        op.add_column("model_telemetry_rollups",
                      sa.Column(name, sa_type, nullable=False, server_default=str(default)))


def downgrade() -> None:
    bind = op.get_bind()
    existing = {c["name"] for c in sa.inspect(bind).get_columns("model_telemetry_rollups")}
    for name, _sa_type, _default in reversed(_COLUMNS):
        if name in existing:
            op.drop_column("model_telemetry_rollups", name)
