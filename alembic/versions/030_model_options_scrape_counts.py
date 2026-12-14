"""Per-model options on model_server; per-metric scrape sample counts on telemetry rollups

Revision ID: 030_model_options_scrape_counts
Revises: 029_provider_catalog
Create Date: 2026-12-14

``model_server.model_options`` is a JSON object keyed by model name, e.g.
``{"qwen3-coder-next": {"text_only": true, "max_context": 262144,
"context_fallback": "big-context"}}``. The admin API rejects unknown keys.

The telemetry rollup tables get one sample counter per server-reported gauge
(``server_running_count``, ``server_waiting_count``, ``kv_cache_count``). Before
this, the averages divided by ``server_scrape_count``, so a gauge the engine never
reports (the vLLM production-stack router has no KV-cache series) averaged to 0
instead of "no data". Existing rows keep 0 in the new counters; readers fall back
to ``server_scrape_count`` for them when the gauge sum is non-zero.

Guarded like 026-029: columns are added only if missing and dropped only if present.
"""

from alembic import op
import sqlalchemy as sa

revision = "030_model_options_scrape_counts"
down_revision = "029_provider_catalog"
branch_labels = None
depends_on = None

_ROLLUP_TABLES = ("model_telemetry_rollups", "model_telemetry_1h", "model_telemetry_1d")
_COUNT_COLUMNS = ("server_running_count", "server_waiting_count", "kv_cache_count")


def _columns(table: str) -> set:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    cols = _columns("model_server")
    if cols and "model_options" not in cols:
        op.add_column("model_server", sa.Column("model_options", sa.JSON(), nullable=True))
    for table in _ROLLUP_TABLES:
        cols = _columns(table)
        if not cols:
            continue
        for name in _COUNT_COLUMNS:
            if name not in cols:
                op.add_column(table, sa.Column(name, sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    for table in _ROLLUP_TABLES:
        cols = _columns(table)
        present = [n for n in _COUNT_COLUMNS if n in cols]
        if present:
            with op.batch_alter_table(table) as batch:
                for name in present:
                    batch.drop_column(name)
    cols = _columns("model_server")
    if "model_options" in cols:
        with op.batch_alter_table("model_server") as batch:
            batch.drop_column("model_options")
