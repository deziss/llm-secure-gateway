"""Store enum columns as VARCHAR everywhere

Revision ID: 025_enum_columns_to_varchar
Revises: 024_backendtype_enum_values
Create Date: 2026-12-10

The models now map ``model_server.backend_type``, ``owner.type`` and
``user.role`` as non-native enums (VARCHAR holding the member name), which is
what the migrations always created. Databases first built with ``create_all``
by older versions can still have these columns typed as the native Postgres
enums ``backendtype`` / ``ownertype`` / ``role``; convert them to VARCHAR so
inserts and filters work without a cast. The enum types are left in place
(unused) so a downgrade or an older replica during a rolling upgrade still
finds them.
"""

from alembic import op
import sqlalchemy as sa

revision = "025_enum_columns_to_varchar"
down_revision = "024_backendtype_enum_values"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("model_server", "backend_type"),
    ("owner", "type"),
    ("user", "role"),
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    for table, column in _COLUMNS:
        row = bind.execute(
            sa.text(
                "SELECT data_type, column_default FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = :t AND column_name = :c"
            ),
            {"t": table, "c": column},
        ).first()
        if row is None or row[0] != "USER-DEFINED":
            continue
        default = row[1]
        # An enum-typed default ('X'::backendtype) cannot be cast by ALTER TYPE.
        if default is not None:
            op.execute(sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" DROP DEFAULT'))
        op.execute(
            sa.text(
                f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
                f'TYPE VARCHAR(32) USING "{column}"::text'
            )
        )
        literal = _default_literal(default)
        if literal is not None:
            op.execute(
                sa.text(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET DEFAULT {literal}')
            )


def _default_literal(default):
    """``'VLLM'::backendtype`` -> ``'VLLM'``; anything else -> None (dropped)."""
    if not default or not default.startswith("'"):
        return None
    end = default.find("'", 1)
    if end <= 0 or "'" in default[1:end]:
        return None
    return default[: end + 1]


def downgrade() -> None:
    # VARCHAR accepts every value the enum did; nothing to undo.
    pass
