"""Tiered observability rollups, hardware 1m/1h tables, host push/pull mode, and firing-incident partial unique index.

Revision ID: 023_obs_tiers
Revises: 022_k8s_cluster
Create Date: 2026-12-08
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "023_obs_tiers"
down_revision = "022_k8s_cluster"
branch_labels = None
depends_on = None


_MODEL_TELEMETRY_TABLES = (
    ("model_telemetry_1h", "uq_telemetry_1h_bucket_server_model", "ix_telemetry_1h_server_model_bucket"),
    ("model_telemetry_1d", "uq_telemetry_1d_bucket_server_model", "ix_telemetry_1d_server_model_bucket"),
)

_GPU_METRICS_TABLES = (
    ("gpu_metrics_1m", "uq_gpu_1m_bucket_host_idx", "ix_gpu_1m_host_idx_bucket"),
    ("gpu_metrics_1h", "uq_gpu_1h_bucket_host_idx", "ix_gpu_1h_host_idx_bucket"),
)

_NODE_METRICS_TABLES = (
    ("node_metrics_1m", "uq_node_1m_bucket_host", "ix_node_1m_host_bucket"),
    ("node_metrics_1h", "uq_node_1h_bucket_host", "ix_node_1h_host_bucket"),
)

_BRIN_TABLES = (
    "model_telemetry_rollups",
    "model_telemetry_1h",
    "model_telemetry_1d",
    "gpu_metrics_1m",
    "gpu_metrics_1h",
    "node_metrics_1m",
    "node_metrics_1h",
)


def _index_names(insp, table: str) -> set[str]:
    return {i["name"] for i in insp.get_indexes(table)}


def _column_names(insp, table: str) -> set[str]:
    return {c["name"] for c in insp.get_columns(table)}


def _create_model_telemetry_table(name: str, uq_name: str, ix_name: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("bucket_time", sa.DateTime(), nullable=False),
        sa.Column("server", sa.String(length=64), nullable=False),
        sa.Column("server_type", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("errors", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("delta_events", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ttft_sum_ms", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("ttft_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ttft_p50_ms", sa.Float(), nullable=True),
        sa.Column("ttft_p90_ms", sa.Float(), nullable=True),
        sa.Column("ttft_hist", sa.JSON(), nullable=True),
        sa.Column("itl_sum_ms", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("itl_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_sum_ms", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("decode_tps_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("decode_n", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("waiting_sum", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("generating_sum", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("samples_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("server_rps_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("server_tok_s_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("server_running_sum", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("server_waiting_sum", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kv_cache_pct_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("server_scrape_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("prefix_hit_pct_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("prefix_hit_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("spec_accept_pct_sum", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("spec_accept_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("bucket_time", "server", "model", name=uq_name),
    )
    op.create_index(ix_name, name, ["server", "model", "bucket_time"])


def _create_gpu_metrics_table(name: str, uq_name: str, ix_name: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("bucket_time", sa.DateTime(), nullable=False),
        sa.Column("host", sa.String(length=64), nullable=False),
        sa.Column("gpu_index", sa.Integer(), nullable=False),
        sa.Column("uuid", sa.String(length=128), nullable=True),
        sa.Column("util_min", sa.Float(), nullable=True),
        sa.Column("util_avg", sa.Float(), nullable=True),
        sa.Column("util_max", sa.Float(), nullable=True),
        sa.Column("mem_pct_min", sa.Float(), nullable=True),
        sa.Column("mem_pct_avg", sa.Float(), nullable=True),
        sa.Column("mem_pct_max", sa.Float(), nullable=True),
        sa.Column("mem_used_mib_avg", sa.Float(), nullable=True),
        sa.Column("mem_total_mib", sa.Float(), nullable=True),
        sa.Column("temp_min", sa.Float(), nullable=True),
        sa.Column("temp_avg", sa.Float(), nullable=True),
        sa.Column("temp_max", sa.Float(), nullable=True),
        sa.Column("power_min", sa.Float(), nullable=True),
        sa.Column("power_avg", sa.Float(), nullable=True),
        sa.Column("power_max", sa.Float(), nullable=True),
        sa.Column("xid_max", sa.Integer(), nullable=True),
        sa.Column("ecc_max", sa.Integer(), nullable=True),
        sa.Column("sample_count", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("bucket_time", "host", "gpu_index", name=uq_name),
    )
    op.create_index(ix_name, name, ["host", "gpu_index", "bucket_time"])


def _create_node_metrics_table(name: str, uq_name: str, ix_name: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("bucket_time", sa.DateTime(), nullable=False),
        sa.Column("host", sa.String(length=64), nullable=False),
        sa.Column("cpu_avg", sa.Float(), nullable=True),
        sa.Column("cpu_max", sa.Float(), nullable=True),
        sa.Column("mem_pct_avg", sa.Float(), nullable=True),
        sa.Column("mem_pct_max", sa.Float(), nullable=True),
        sa.Column("disk_pct_avg", sa.Float(), nullable=True),
        sa.Column("disk_pct_max", sa.Float(), nullable=True),
        sa.Column("net_rx_bps_avg", sa.Float(), nullable=True),
        sa.Column("net_tx_bps_avg", sa.Float(), nullable=True),
        sa.Column("load_1m_avg", sa.Float(), nullable=True),
        sa.Column("sample_count", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("bucket_time", "host", name=uq_name),
    )
    op.create_index(ix_name, name, ["host", "bucket_time"])


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = set(insp.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "model_telemetry_rollups" in tables:
        cols = _column_names(insp, "model_telemetry_rollups")
        if "ttft_hist" not in cols:
            op.add_column("model_telemetry_rollups", sa.Column("ttft_hist", sa.JSON(), nullable=True))
        idxs = _index_names(insp, "model_telemetry_rollups")
        for old_ix in ("ix_telemetry_bucket_time", "ix_model_telemetry_rollups_bucket_time"):
            if old_ix in idxs:
                op.drop_index(old_ix, table_name="model_telemetry_rollups")
        if "ix_telemetry_server_model_bucket" not in idxs:
            op.create_index(
                "ix_telemetry_server_model_bucket",
                "model_telemetry_rollups",
                ["server", "model", "bucket_time"],
            )

    for tbl, uq, ix in _MODEL_TELEMETRY_TABLES:
        if tbl not in tables:
            _create_model_telemetry_table(tbl, uq, ix)

    for tbl, uq, ix in _GPU_METRICS_TABLES:
        if tbl not in tables:
            _create_gpu_metrics_table(tbl, uq, ix)

    for tbl, uq, ix in _NODE_METRICS_TABLES:
        if tbl not in tables:
            _create_node_metrics_table(tbl, uq, ix)

    if is_pg:
        insp = inspect(bind)
        cur_tables = set(insp.get_table_names())
        for tbl in _BRIN_TABLES:
            if tbl in cur_tables:
                brin_ix = f"ix_brin_{tbl}_bucket"
                if brin_ix not in _index_names(insp, tbl):
                    op.create_index(brin_ix, tbl, ["bucket_time"], postgresql_using="brin")

    for host_tbl in ("gpu_host", "node_hosts"):
        if host_tbl in tables:
            cols = _column_names(insp, host_tbl)
            if "mode" not in cols:
                op.add_column(host_tbl, sa.Column("mode", sa.String(length=16), nullable=False, server_default="pull"))
            if "token_hash" not in cols:
                op.add_column(host_tbl, sa.Column("token_hash", sa.String(length=128), nullable=True))

    if "alert_incidents" in tables:
        idxs = _index_names(insp, "alert_incidents")
        if "uq_alert_incidents_firing" not in idxs:
            op.execute(
                sa.text(
                    "DELETE FROM alert_incidents WHERE state = 'firing' AND id NOT IN ("
                    "SELECT MAX(id) FROM alert_incidents WHERE state = 'firing' GROUP BY rule_id, target"
                    ")"
                )
            )
            op.create_index(
                "uq_alert_incidents_firing",
                "alert_incidents",
                ["rule_id", "target"],
                unique=True,
                sqlite_where=sa.text("state = 'firing'"),
                postgresql_where=sa.text("state = 'firing'"),
            )


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    tables = set(insp.get_table_names())
    is_pg = bind.dialect.name == "postgresql"

    if "alert_incidents" in tables:
        idxs = _index_names(insp, "alert_incidents")
        if "uq_alert_incidents_firing" in idxs:
            op.drop_index("uq_alert_incidents_firing", table_name="alert_incidents")

    for host_tbl in ("node_hosts", "gpu_host"):
        if host_tbl in tables:
            cols = _column_names(insp, host_tbl)
            with op.batch_alter_table(host_tbl) as batch:
                if "token_hash" in cols:
                    batch.drop_column("token_hash")
                if "mode" in cols:
                    batch.drop_column("mode")

    if is_pg:
        for tbl in reversed(_BRIN_TABLES):
            if tbl in tables:
                brin_ix = f"ix_brin_{tbl}_bucket"
                if brin_ix in _index_names(insp, tbl):
                    op.drop_index(brin_ix, table_name=tbl)

    for tbl, _uq, ix in reversed(_NODE_METRICS_TABLES):
        if tbl in tables:
            if ix in _index_names(insp, tbl):
                op.drop_index(ix, table_name=tbl)
            op.drop_table(tbl)

    for tbl, _uq, ix in reversed(_GPU_METRICS_TABLES):
        if tbl in tables:
            if ix in _index_names(insp, tbl):
                op.drop_index(ix, table_name=tbl)
            op.drop_table(tbl)

    for tbl, _uq, ix in reversed(_MODEL_TELEMETRY_TABLES):
        if tbl in tables:
            if ix in _index_names(insp, tbl):
                op.drop_index(ix, table_name=tbl)
            op.drop_table(tbl)

    if "model_telemetry_rollups" in tables:
        idxs = _index_names(insp, "model_telemetry_rollups")
        if "ix_telemetry_server_model_bucket" in idxs:
            op.drop_index("ix_telemetry_server_model_bucket", table_name="model_telemetry_rollups")
        if "ix_telemetry_bucket_time" not in idxs:
            op.create_index("ix_telemetry_bucket_time", "model_telemetry_rollups", ["bucket_time"])
        cols = _column_names(insp, "model_telemetry_rollups")
        if "ttft_hist" in cols:
            with op.batch_alter_table("model_telemetry_rollups") as batch:
                batch.drop_column("ttft_hist")
