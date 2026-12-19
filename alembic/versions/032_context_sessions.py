"""Add context manager tables (context_sessions, context_blobs, context_events)

Revision ID: 032_context_sessions
Revises: 031_owner_rate_limits
Create Date: 2026-12-19

Durable PostgreSQL/SQLite backing for the Redis Context Manager (RCM):
- context_sessions: per-(owner_id, session_id) state, epoch, memory_version, summary
- context_blobs: zlib-compressed reversible archive for cleared tool outputs & turns
- context_events: audit trail of observations, tool clearing, compactions, and forks
"""

from alembic import op
import sqlalchemy as sa

revision = "032_context_sessions"
down_revision = "031_owner_rate_limits"
branch_labels = None
depends_on = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("context_sessions"):
        op.create_table(
            "context_sessions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("tenant_hash", sa.String(length=32), nullable=False),
            sa.Column("owner_id", sa.String(length=128), nullable=False),
            sa.Column("session_id", sa.String(length=128), nullable=False),
            sa.Column("model", sa.String(length=128), nullable=False, server_default=""),
            sa.Column("max_context_tokens", sa.Integer(), nullable=True),
            sa.Column("current_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("epoch", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("memory_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("prefix_hash", sa.String(length=64), nullable=True),
            sa.Column("compaction_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tokens_saved_total", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("active_task", sa.String(length=500), nullable=True),
            sa.Column("summary_json", sa.JSON(), nullable=True),
            sa.Column("last_compaction_at", sa.DateTime(timezone=False), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=False), nullable=False),
            sa.UniqueConstraint("owner_id", "session_id", name="uq_context_sessions_owner_session"),
        )
        op.create_index("ix_context_sessions_tenant_hash", "context_sessions", ["tenant_hash"])
        op.create_index("ix_context_sessions_owner_id", "context_sessions", ["owner_id"])
        op.create_index("ix_context_sessions_session_id", "context_sessions", ["session_id"])
        op.create_index("ix_context_sessions_updated_at", "context_sessions", ["updated_at"])

    if not _has_table("context_blobs"):
        op.create_table(
            "context_blobs",
            sa.Column("ref_id", sa.String(length=64), primary_key=True),
            sa.Column("owner_id", sa.String(length=128), nullable=False),
            sa.Column("session_id", sa.String(length=128), nullable=False),
            sa.Column("kind", sa.String(length=32), nullable=False, server_default="tool_output"),
            sa.Column("tool_name", sa.String(length=128), nullable=True),
            sa.Column("tool_call_id", sa.String(length=128), nullable=True),
            sa.Column("content_type", sa.String(length=64), nullable=False, server_default="text/plain"),
            sa.Column("byte_size", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("token_estimate", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("summary_stub", sa.String(length=512), nullable=False, server_default=""),
            sa.Column("content_compressed", sa.LargeBinary(), nullable=True),
            sa.Column("meta_json", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=False), nullable=True),
        )
        op.create_index("ix_context_blobs_owner_id", "context_blobs", ["owner_id"])
        op.create_index("ix_context_blobs_session_id", "context_blobs", ["session_id"])
        op.create_index("ix_context_blobs_owner_session", "context_blobs", ["owner_id", "session_id"])
        op.create_index("ix_context_blobs_created_at", "context_blobs", ["created_at"])
        op.create_index("ix_context_blobs_expires_at", "context_blobs", ["expires_at"])

    if not _has_table("context_events"):
        op.create_table(
            "context_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("owner_id", sa.String(length=128), nullable=False),
            sa.Column("session_id", sa.String(length=128), nullable=False),
            sa.Column("epoch", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("strategy", sa.String(length=32), nullable=False, server_default="observe"),
            sa.Column("tokens_before", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("tokens_after", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("items_affected", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cache_hit_tokens", sa.Integer(), nullable=True),
            sa.Column("duration_ms", sa.Float(), nullable=False, server_default="0"),
            sa.Column("detail", sa.String(length=512), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=False), nullable=False),
        )
        op.create_index("ix_context_events_owner_id", "context_events", ["owner_id"])
        op.create_index("ix_context_events_session_id", "context_events", ["session_id"])
        op.create_index("ix_context_events_owner_session", "context_events", ["owner_id", "session_id"])
        op.create_index("ix_context_events_created_at", "context_events", ["created_at"])


def downgrade() -> None:
    for tbl in ("context_events", "context_blobs", "context_sessions"):
        if _has_table(tbl):
            op.drop_table(tbl)
