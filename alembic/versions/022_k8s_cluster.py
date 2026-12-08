"""Kubernetes clusters watched for inference workloads.

Revision ID: 022_k8s_cluster
Revises: 021_server_metrics_url
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision = "022_k8s_cluster"
down_revision = "021_server_metrics_url"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "k8s_cluster" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "k8s_cluster",
        sa.Column("name", sa.String(length=64), primary_key=True),
        sa.Column("api_url", sa.String(length=255), nullable=False),
        sa.Column("token", sa.String(), nullable=True),
        sa.Column("ca_cert", sa.Text(), nullable=True),
        sa.Column("verify_tls", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("namespaces", sa.JSON(), nullable=True),
        sa.Column("scrape_metrics", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_k8s_cluster_name", "k8s_cluster", ["name"])


def downgrade() -> None:
    if "k8s_cluster" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_index("ix_k8s_cluster_name", table_name="k8s_cluster")
        op.drop_table("k8s_cluster")
