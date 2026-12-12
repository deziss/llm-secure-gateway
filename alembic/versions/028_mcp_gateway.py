"""MCP gateway: servers, tools, tool permissions, and the OAuth tables for M3-M5

Revision ID: 028_mcp_gateway
Revises: 027_sso
Create Date: 2026-12-12

Every table of the 2.6.0 MCP gateway is created here, including the OAuth
ones that M3 (gateway OAuth server), M4 (upstream OAuth) and M5 (ID-JAG /
token exchange) use, so those betas need no further migration. Secrets are
stored encrypted (``*_enc`` columns hold Fernet tokens); refresh tokens and
one-time values are stored as SHA-256 hashes only.

Guarded like 026/027: each table is created only if missing and dropped only
if present, so a database built by ``create_all`` migrates cleanly.
"""

import uuid

from alembic import op
import sqlalchemy as sa

revision = "028_mcp_gateway"
down_revision = "027_sso"
branch_labels = None
depends_on = None


def _has_table(table: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table)


def _has_index(table: str, name: str) -> bool:
    return name in {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes(table)}


def _has_column(table: str, column: str) -> bool:
    return column in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _server_fk(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(
        "server_id",
        sa.Integer(),
        sa.ForeignKey("mcp_servers.id", ondelete="CASCADE", name=name),
        nullable=nullable,
    )


def _add_upstream_token_user_fk() -> None:
    """Give an earlier beta's ``mcp_upstream_tokens`` the ``user_id`` FK (ON DELETE CASCADE).

    Backfills ``user_id`` from ``subject``; a row whose subject is not an existing
    user's id is deleted (it could never have been used, and the user connects again).
    """
    bind = op.get_bind()
    with op.batch_alter_table("mcp_upstream_tokens") as batch:
        batch.add_column(sa.Column("user_id", sa.Uuid(), nullable=True))
    tokens = sa.table(
        "mcp_upstream_tokens",
        sa.column("id", sa.Integer), sa.column("subject", sa.String), sa.column("user_id", sa.Uuid),
    )
    users = sa.table("user", sa.column("id", sa.Uuid))
    for row_id, subject in bind.execute(sa.select(tokens.c.id, tokens.c.subject)).all():
        try:
            uid = uuid.UUID(str(subject))
        except ValueError:
            uid = None
        if uid is not None and bind.execute(sa.select(users.c.id).where(users.c.id == uid)).first() is not None:
            bind.execute(tokens.update().where(tokens.c.id == row_id).values(user_id=uid))
        else:
            bind.execute(tokens.delete().where(tokens.c.id == row_id))
    with op.batch_alter_table("mcp_upstream_tokens") as batch:
        batch.alter_column("user_id", existing_type=sa.Uuid(), nullable=False)
        batch.create_foreign_key("fk_mcp_upstream_tokens_user_id", "user", ["user_id"], ["id"], ondelete="CASCADE")
    if not _has_index("mcp_upstream_tokens", "ix_mcp_upstream_tokens_user_id"):
        op.create_index("ix_mcp_upstream_tokens_user_id", "mcp_upstream_tokens", ["user_id"])


def upgrade() -> None:
    if not _has_table("mcp_servers"):
        op.create_table(
            "mcp_servers",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("slug", sa.String(32), nullable=False),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("description", sa.String(1024), nullable=True),
            sa.Column("url", sa.String(2048), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("transport", sa.String(32), nullable=False, server_default="streamable-http"),
            sa.Column("auth_mode", sa.String(32), nullable=False, server_default="none"),
            sa.Column("auth_config", sa.JSON(), nullable=False),
            sa.Column("secrets_enc", sa.String(), nullable=True),
            sa.Column("allow_private", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("default_effect", sa.String(8), nullable=False, server_default="deny"),
            sa.Column("timeout_s", sa.Float(), nullable=False, server_default="30"),
            sa.Column("max_response_bytes", sa.Integer(), nullable=False, server_default=str(4 * 1024 * 1024)),
            sa.Column("protocol_era", sa.String(16), nullable=True),
            sa.Column("protocol_version", sa.String(32), nullable=True),
            sa.Column("server_info", sa.JSON(), nullable=False),
            sa.Column("capabilities", sa.JSON(), nullable=False),
            sa.Column("instructions", sa.String(4096), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="unknown"),
            sa.Column("last_error", sa.String(512), nullable=True),
            sa.Column("last_checked_at", sa.DateTime(), nullable=True),
            sa.Column("tools_refreshed_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(320), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("slug", name="uq_mcp_servers_slug"),
        )

    if not _has_table("mcp_tools"):
        op.create_table(
            "mcp_tools",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _server_fk("fk_mcp_tools_server_id"),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("title", sa.String(256), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("definition", sa.JSON(), nullable=False),
            sa.Column("approved_definition", sa.JSON(), nullable=True),
            sa.Column("def_hash", sa.String(64), nullable=False),
            sa.Column("approved_hash", sa.String(64), nullable=True),
            sa.Column("approved_by", sa.String(320), nullable=True),
            sa.Column("approved_at", sa.DateTime(), nullable=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("first_seen", sa.DateTime(), nullable=False),
            sa.Column("last_seen", sa.DateTime(), nullable=False),
            sa.Column("removed_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("server_id", "name", name="uq_mcp_tools_server_name"),
        )
        op.create_index("ix_mcp_tools_server_id", "mcp_tools", ["server_id"])

    if not _has_table("mcp_tool_permissions"):
        op.create_table(
            "mcp_tool_permissions",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("subject_type", sa.String(8), nullable=False),  # key | owner
            sa.Column("subject_id", sa.String(128), nullable=False),  # key hash | owner id
            _server_fk("fk_mcp_tool_permissions_server_id", nullable=True),  # NULL = every server
            sa.Column("tool", sa.String(128), nullable=False, server_default="*"),
            sa.Column("effect", sa.String(8), nullable=False, server_default="allow"),
            sa.Column("created_by", sa.String(320), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_mcp_tool_permissions_subject", "mcp_tool_permissions", ["subject_type", "subject_id"]
        )

    # ---- OAuth (M3): clients, consents, grants, refresh tokens, one-time values ----
    if not _has_table("mcp_oauth_clients"):
        op.create_table(
            "mcp_oauth_clients",
            # CIMD clients use their metadata URL as client_id, so this is long.
            sa.Column("client_id", sa.String(2048), primary_key=True),
            sa.Column("kind", sa.String(16), nullable=False),  # cimd | preregistered | dcr
            sa.Column("client_name", sa.String(256), nullable=True),
            sa.Column("metadata_url", sa.String(2048), nullable=True),
            sa.Column("redirect_uris", sa.JSON(), nullable=False),
            sa.Column("grant_types", sa.JSON(), nullable=False),
            sa.Column("token_endpoint_auth_method", sa.String(64), nullable=False, server_default="none"),
            sa.Column("client_secret_hash", sa.String(128), nullable=True),
            sa.Column("client_metadata", sa.JSON(), nullable=True),
            sa.Column("disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
            # Admin-verified client: the consent page drops the "unverified" warning.
            sa.Column("trusted", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("metadata_fetched_at", sa.DateTime(), nullable=True),
            sa.Column("created_by", sa.String(320), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
        )
    elif "trusted" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("mcp_oauth_clients")}:
        # Dev databases that ran an earlier draft of 028 (before M3 added the column).
        op.add_column(
            "mcp_oauth_clients",
            sa.Column("trusted", sa.Boolean(), nullable=False, server_default=sa.false()),
        )

    if not _has_table("mcp_oauth_consents"):
        op.create_table(
            "mcp_oauth_consents",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "user_id",
                sa.Uuid(),
                sa.ForeignKey("user.id", ondelete="CASCADE", name="fk_mcp_oauth_consents_user_id"),
                nullable=False,
            ),
            sa.Column(
                "client_id",
                sa.String(2048),
                sa.ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE", name="fk_mcp_oauth_consents_client_id"),
                nullable=False,
            ),
            sa.Column("resource", sa.String(2048), nullable=False),
            sa.Column("scopes", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("user_id", "client_id", "resource", name="uq_mcp_oauth_consents_user_client_resource"),
        )

    if not _has_table("mcp_oauth_grants"):
        op.create_table(
            "mcp_oauth_grants",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column(
                "user_id",
                sa.Uuid(),
                sa.ForeignKey("user.id", ondelete="CASCADE", name="fk_mcp_oauth_grants_user_id"),
                nullable=False,
            ),
            sa.Column(
                "client_id",
                sa.String(2048),
                sa.ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE", name="fk_mcp_oauth_grants_client_id"),
                nullable=False,
            ),
            sa.Column("owner_id", sa.String(128), nullable=True),  # project the grant acts for
            sa.Column("resource", sa.String(2048), nullable=False),
            sa.Column("scopes", sa.JSON(), nullable=False),
            sa.Column("grant_type", sa.String(64), nullable=False, server_default="authorization_code"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_reason", sa.String(64), nullable=True),
        )
        op.create_index("ix_mcp_oauth_grants_user_id", "mcp_oauth_grants", ["user_id"])

    if not _has_table("mcp_oauth_refresh_tokens"):
        op.create_table(
            "mcp_oauth_refresh_tokens",
            sa.Column("token_hash", sa.String(64), primary_key=True),
            sa.Column(
                "grant_id",
                sa.String(64),
                sa.ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE", name="fk_mcp_oauth_refresh_tokens_grant_id"),
                nullable=False,
            ),
            sa.Column("parent_hash", sa.String(64), nullable=True),
            sa.Column("issued_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("used_at", sa.DateTime(), nullable=True),  # replay of a used token revokes the grant
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_mcp_oauth_refresh_tokens_grant_id", "mcp_oauth_refresh_tokens", ["grant_id"])

    if not _has_table("mcp_oauth_transients"):
        # Authorization codes, consent/state values, PKCE verifiers: single use,
        # consumed with an atomic UPDATE ... WHERE consumed_at IS NULL (Redis is optional).
        op.create_table(
            "mcp_oauth_transients",
            sa.Column("key_hash", sa.String(64), primary_key=True),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_mcp_oauth_transients_expires_at", "mcp_oauth_transients", ["expires_at"])

    # ---- Upstream credentials (M4/M5) and gateway signing keys (M3) ----
    if not _has_table("mcp_upstream_tokens"):
        op.create_table(
            "mcp_upstream_tokens",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            _server_fk("fk_mcp_upstream_tokens_server_id"),
            # The gateway user id (oauth_user); client_credentials and
            # token_exchange tokens are short-lived and kept in memory only.
            # ``subject`` is that id as a string (the lookup key); ``user_id`` is
            # the same id as a real FK, so deleting the user deletes the tokens.
            sa.Column("subject", sa.String(128), nullable=False),
            sa.Column(
                "user_id",
                sa.Uuid(),
                sa.ForeignKey("user.id", ondelete="CASCADE", name="fk_mcp_upstream_tokens_user_id"),
                nullable=False,
            ),
            sa.Column("access_token_enc", sa.Text(), nullable=True),
            sa.Column("refresh_token_enc", sa.Text(), nullable=True),
            sa.Column("token_type", sa.String(32), nullable=True),
            sa.Column("scopes", sa.JSON(), nullable=True),
            # Non-secret refresh facts: issuer, token endpoint, client_id, resource.
            sa.Column("token_meta", sa.JSON(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("server_id", "subject", name="uq_mcp_upstream_tokens_server_subject"),
        )
        op.create_index("ix_mcp_upstream_tokens_user_id", "mcp_upstream_tokens", ["user_id"])
    else:
        # Dev databases migrated by an earlier 2.6.0 beta of this revision.
        if not _has_column("mcp_upstream_tokens", "token_meta"):
            op.add_column("mcp_upstream_tokens", sa.Column("token_meta", sa.JSON(), nullable=True))
        if not _has_column("mcp_upstream_tokens", "user_id"):
            _add_upstream_token_user_fk()

    if not _has_table("mcp_signing_keys"):
        op.create_table(
            "mcp_signing_keys",
            sa.Column("kid", sa.String(64), primary_key=True),
            sa.Column("alg", sa.String(16), nullable=False, server_default="ES256"),
            sa.Column("private_key_enc", sa.Text(), nullable=False),
            sa.Column("public_jwk", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("activated_at", sa.DateTime(), nullable=True),
            sa.Column("retired_at", sa.DateTime(), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    for table, indexes in (
        ("mcp_signing_keys", ()),
        ("mcp_upstream_tokens", ("ix_mcp_upstream_tokens_user_id",)),
        ("mcp_oauth_transients", ("ix_mcp_oauth_transients_expires_at",)),
        ("mcp_oauth_refresh_tokens", ("ix_mcp_oauth_refresh_tokens_grant_id",)),
        ("mcp_oauth_grants", ("ix_mcp_oauth_grants_user_id",)),
        ("mcp_oauth_consents", ()),
        ("mcp_oauth_clients", ()),
        ("mcp_tool_permissions", ("ix_mcp_tool_permissions_subject",)),
        ("mcp_tools", ("ix_mcp_tools_server_id",)),
        ("mcp_servers", ()),
    ):
        if _has_table(table):
            for ix in indexes:
                if _has_index(table, ix):
                    op.drop_index(ix, table_name=table)
            op.drop_table(table)
