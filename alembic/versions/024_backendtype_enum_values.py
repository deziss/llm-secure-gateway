"""Add all BackendType enum values to Postgres backendtype enum

Revision ID: 024_backendtype_enum_values
Revises: 023_obs_tiers
Create Date: 2026-12-10

"""

from alembic import op
import sqlalchemy as sa

# --------------------------------------------------------------------------- #
# Alembic identifiers
# --------------------------------------------------------------------------- #
revision = "024_backendtype_enum_values"
down_revision = "023_obs_tiers"
branch_labels = None
depends_on = None

_BACKEND_TYPE_NAMES = (
    "OLLAMA",
    "VLLM",
    "LLAMACPP",
    "RAY_SERVE",
    "SGLANG",
    "TGI",
    "TRITON",
    "LMDEPLOY",
    "NIM",
    "XINFERENCE",
    "LOCALAI",
    "KSERVE",
    "OPENAI",
    "ANTHROPIC",
    "GOOGLE",
    "GROQ",
    "CUSTOM",
)


def upgrade() -> None:
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    exists = conn.execute(
        sa.text("SELECT 1 FROM pg_type WHERE typname = 'backendtype'")
    ).scalar()
    if not exists:
        return
    with op.get_context().autocommit_block():
        for name in _BACKEND_TYPE_NAMES:
            op.execute(sa.text(f"ALTER TYPE backendtype ADD VALUE IF NOT EXISTS '{name}'"))


def downgrade() -> None:
    # PostgreSQL does not support removing individual enum values in-place.
    pass
