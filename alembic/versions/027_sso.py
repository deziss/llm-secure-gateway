"""OIDC single sign-on: sso_provider and user_identity tables

Revision ID: 027_sso
Revises: 026_policy_client_profiles
Create Date: 2026-12-12

``user.hashed_password`` stays NOT NULL: users created on their first SSO
login get the hash of a random secret they never see.
"""

from alembic import op
import sqlalchemy as sa

revision = "027_sso"
down_revision = "026_policy_client_profiles"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def upgrade() -> None:
    if not _has_table("sso_provider"):
        op.create_table(
            "sso_provider",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("label", sa.String(), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("issuer", sa.String(), nullable=False),
            sa.Column("discovery_url", sa.String(), nullable=True),
            sa.Column("client_id", sa.String(), nullable=False),
            # EncryptedString in the model: stored as an enc:v1: Fernet token.
            sa.Column("client_secret", sa.String(), nullable=True),
            sa.Column("scopes", sa.String(), nullable=False, server_default="openid email profile"),
            sa.Column("allowed_algs", sa.JSON(), nullable=False),
            sa.Column("email_claim", sa.String(), nullable=False, server_default="email"),
            sa.Column("groups_claim", sa.String(), nullable=True),
            sa.Column("role_mappings", sa.JSON(), nullable=False),
            sa.Column("default_role", sa.String(32), nullable=False, server_default="VIEWER"),
            sa.Column("require_group_match", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("auto_provision", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("link_existing", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("trust_email", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("allowed_domains", sa.JSON(), nullable=False),
            sa.Column("allowed_tenants", sa.JSON(), nullable=False),
            sa.Column("rp_logout", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )

    if not _has_table("user_identity"):
        op.create_table(
            "user_identity",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "user_id",
                sa.Uuid(),
                sa.ForeignKey("user.id", ondelete="CASCADE", name="fk_user_identity_user_id"),
                nullable=False,
            ),
            sa.Column(
                "provider_id",
                sa.String(64),
                sa.ForeignKey("sso_provider.id", ondelete="CASCADE", name="fk_user_identity_provider_id"),
                nullable=False,
            ),
            sa.Column("issuer", sa.String(512), nullable=False, server_default=""),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("email", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("last_login", sa.DateTime(), nullable=True),
            sa.UniqueConstraint(
                "provider_id", "issuer", "subject", name="uq_user_identity_provider_issuer_subject"
            ),
        )
        op.create_index("ix_user_identity_user_id", "user_identity", ["user_id"])
    elif "issuer" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("user_identity")}:
        # Dev databases that ran an earlier draft of this revision.
        op.add_column(
            "user_identity", sa.Column("issuer", sa.String(512), nullable=False, server_default="")
        )


def downgrade() -> None:
    if _has_table("user_identity"):
        op.drop_index("ix_user_identity_user_id", table_name="user_identity")
        op.drop_table("user_identity")
    if _has_table("sso_provider"):
        op.drop_table("sso_provider")
