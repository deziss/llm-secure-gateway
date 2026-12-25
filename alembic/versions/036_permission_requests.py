"""Add permission_request table for approval-gated model access

Revision ID: 036_permission_requests
Revises: 035_throttle_policy
Create Date: 2026-12-25

Creates ``permission_request`` so users can request access to model servers /
models with a comment, and admins can approve (granting/updating
``ownerpermission``), reject, or revoke (removing ``ownerpermission``).
"""

from alembic import op
import sqlalchemy as sa

revision = "036_permission_requests"
down_revision = "035_throttle_policy"
branch_labels = None
depends_on = None

_TABLE = "permission_request"


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.String(), sa.ForeignKey("owner.id"), nullable=False),
        sa.Column("backend_name", sa.String(), sa.ForeignKey("model_server.name"), nullable=False),
        sa.Column("requested_models", sa.JSON(), nullable=True),
        sa.Column("comment", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False, server_default="pending"),
        sa.Column("requested_by", sa.String(), nullable=False),
        sa.Column("requested_by_email", sa.String(), nullable=True),
        sa.Column("reviewed_by", sa.String(), nullable=True),
        sa.Column("reviewed_by_email", sa.String(), nullable=True),
        sa.Column("review_comment", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_permission_request_owner_id", _TABLE, ["owner_id"])
    op.create_index("ix_permission_request_backend_name", _TABLE, ["backend_name"])
    op.create_index("ix_permission_request_status", _TABLE, ["status"])
    op.create_index("ix_permission_request_requested_by", _TABLE, ["requested_by"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return
    op.drop_index("ix_permission_request_requested_by", table_name=_TABLE)
    op.drop_index("ix_permission_request_status", table_name=_TABLE)
    op.drop_index("ix_permission_request_backend_name", table_name=_TABLE)
    op.drop_index("ix_permission_request_owner_id", table_name=_TABLE)
    op.drop_table(_TABLE)
