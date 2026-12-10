"""Per-project client-agent output profile overrides

Revision ID: 026_policy_client_profiles
Revises: 025_enum_columns_to_varchar
Create Date: 2026-12-10
"""

from alembic import op
import sqlalchemy as sa

revision = "026_policy_client_profiles"
down_revision = "025_enum_columns_to_varchar"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    insp = sa.inspect(op.get_bind())
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("policy_profiles", "client_profiles"):
        op.add_column("policy_profiles", sa.Column("client_profiles", sa.JSON(), nullable=True))


def downgrade() -> None:
    if _has_column("policy_profiles", "client_profiles"):
        with op.batch_alter_table("policy_profiles") as batch:
            batch.drop_column("client_profiles")
