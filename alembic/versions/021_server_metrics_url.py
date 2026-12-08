"""Per-server metrics and dashboard URLs.

Some inference engines publish Prometheus metrics on a different port than their API:
Ray Serve (Ray's metrics export port, :8080 on KubeRay) and Triton (:8002). Ray Serve's
application/deployment health comes from the Ray dashboard (:8265). Both columns are
nullable; NULL keeps the old behaviour of reading ``<server root>/metrics``.

Revision ID: 021_server_metrics_url
Revises: 020_efficiency_rollups
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision = "021_server_metrics_url"
down_revision = "020_efficiency_rollups"
branch_labels = None
depends_on = None

_TABLE = "model_server"
_COLUMNS = ("metrics_url", "dashboard_url")


def upgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for name in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.String(), nullable=True))


def downgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for name in _COLUMNS:
        if name in existing:
            op.drop_column(_TABLE, name)
