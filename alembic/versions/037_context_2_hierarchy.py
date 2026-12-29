"""Add user.context_config and agent_context_profile table for Context 2.0 hierarchy

Revision ID: 037_context_2_hierarchy
Revises: 036_permission_requests
Create Date: 2026-12-29

Implements the database schema for 5-tier context policy inheritance:
    Global -> Project -> API Key -> User -> Agent
"""

from alembic import op
import sqlalchemy as sa

revision = "037_context_2_hierarchy"
down_revision = "036_permission_requests"
branch_labels = None
depends_on = None


def _columns(insp: sa.Inspector, table: str) -> set[str]:
    if not insp.has_table(table):
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "context_config" not in _columns(insp, "user") and insp.has_table("user"):
        op.add_column("user", sa.Column("context_config", sa.JSON(), nullable=True))

    if not insp.has_table("agent_context_profile"):
        op.create_table(
            "agent_context_profile",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("owner_id", sa.String(length=128), sa.ForeignKey("owner.id"), nullable=False),
            sa.Column("user_id", sa.String(length=128), nullable=True),
            sa.Column("agent_name", sa.String(length=128), nullable=False),
            sa.Column("context_config", sa.JSON(), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("owner_id", "user_id", "agent_name", name="uq_agent_context_profile_scope"),
        )
        op.create_index("ix_agent_context_profile_owner_id", "agent_context_profile", ["owner_id"])
        op.create_index("ix_agent_context_profile_user_id", "agent_context_profile", ["user_id"])
        op.create_index("ix_agent_context_profile_agent_name", "agent_context_profile", ["agent_name"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("agent_context_profile"):
        op.drop_index("ix_agent_context_profile_agent_name", table_name="agent_context_profile")
        op.drop_index("ix_agent_context_profile_user_id", table_name="agent_context_profile")
        op.drop_index("ix_agent_context_profile_owner_id", table_name="agent_context_profile")
        op.drop_table("agent_context_profile")
    if "context_config" in _columns(insp, "user"):
        with op.batch_alter_table("user") as batch:
            batch.drop_column("context_config")
