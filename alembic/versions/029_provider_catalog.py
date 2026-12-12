"""Provider catalog: model_server.provider_id / provider_config / provider_secrets

Revision ID: 029_provider_catalog
Revises: 028_mcp_gateway
Create Date: 2026-12-12

``model_server.backend_type`` is VARCHAR(32) since 025, so the new BackendType
members (AZURE_OPENAI, BEDROCK, VERTEX) need no DDL. A database whose column is
somehow still the native ``backendtype`` enum gets the values added, as in 024.
``provider_secrets`` holds an ``enc:v1:`` Fernet token (EncryptedString).

Guarded like 026-028: columns are added only if missing and dropped only if present.
"""

from alembic import op
import sqlalchemy as sa

revision = "029_provider_catalog"
down_revision = "028_mcp_gateway"
branch_labels = None
depends_on = None

_TABLE = "model_server"
_NEW_ENUM_NAMES = ("AZURE_OPENAI", "BEDROCK", "VERTEX")


def _columns() -> set:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table(_TABLE):
        return set()
    return {c["name"] for c in insp.get_columns(_TABLE)}


def upgrade() -> None:
    cols = _columns()
    if not cols:
        return
    if "provider_id" not in cols:
        op.add_column(_TABLE, sa.Column("provider_id", sa.String(64), nullable=True))
        op.create_index("ix_model_server_provider_id", _TABLE, ["provider_id"])
    if "provider_config" not in cols:
        op.add_column(_TABLE, sa.Column("provider_config", sa.JSON(), nullable=True))
    if "provider_secrets" not in cols:
        op.add_column(_TABLE, sa.Column("provider_secrets", sa.Text(), nullable=True))

    conn = op.get_bind()
    if conn.dialect.name == "postgresql":
        exists = conn.execute(sa.text("SELECT 1 FROM pg_type WHERE typname = 'backendtype'")).scalar()
        if exists:
            with op.get_context().autocommit_block():
                for name in _NEW_ENUM_NAMES:
                    op.execute(sa.text(f"ALTER TYPE backendtype ADD VALUE IF NOT EXISTS '{name}'"))


def downgrade() -> None:
    cols = _columns()
    if not cols:
        return
    conn = op.get_bind()
    # Rows using the new types cannot be represented by an older release.
    conn.execute(
        sa.text(f"UPDATE {_TABLE} SET backend_type = 'CUSTOM' WHERE backend_type IN :names").bindparams(
            sa.bindparam("names", expanding=True)
        ),
        {"names": list(_NEW_ENUM_NAMES)},
    )
    if "provider_id" in cols:
        insp = sa.inspect(conn)
        if any(ix["name"] == "ix_model_server_provider_id" for ix in insp.get_indexes(_TABLE)):
            op.drop_index("ix_model_server_provider_id", table_name=_TABLE)
    with op.batch_alter_table(_TABLE) as batch:
        for name in ("provider_secrets", "provider_config", "provider_id"):
            if name in cols:
                batch.drop_column(name)
