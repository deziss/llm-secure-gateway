"""MCP gateway tables (migration ``028_mcp_gateway``).

M1/M2 tables come first, the M3 OAuth tables at the end. Migration 028 also creates the
OAuth tables (``mcp_oauth_*``, ``mcp_upstream_tokens``, ``mcp_signing_keys``)
so M3-M5 need no new migration; their models arrived with those milestones and
must match the columns in ``alembic/versions/028_mcp_gateway.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, UniqueConstraint
from sqlmodel import Column, Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class McpServer(SQLModel, table=True):
    """One upstream MCP server reachable through the gateway."""

    __tablename__ = "mcp_servers"

    id: Optional[int] = Field(default=None, primary_key=True)
    # Lowercase letters, digits and single hyphens (see registry.SLUG_RE). The
    # slug prefixes aggregated tool names (``<slug>__<tool>``) and names the
    # passthrough endpoint ``/mcp/<slug>``.
    slug: str = Field(max_length=32, unique=True, index=True)
    name: str = Field(max_length=128)
    description: Optional[str] = Field(default=None, max_length=1024)
    url: str = Field(max_length=2048)
    enabled: bool = Field(default=True)
    transport: str = Field(default="streamable-http", max_length=32)
    # none | static (M1). client_credentials | oauth_user | token_exchange arrive in M4/M5.
    auth_mode: str = Field(default="none", max_length=32)
    # Non-secret auth settings, e.g. {"header_name": "Authorization"}.
    auth_config: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # Fernet token (owner_service.encrypt) of a JSON object of secrets, like ObsIntegration.
    secrets_enc: Optional[str] = Field(default=None)
    # Private/loopback upstreams need this flag AND MCP_ALLOW_PRIVATE_UPSTREAMS=true.
    allow_private: bool = Field(default=False)
    # What happens to a tool no permission rule matches: deny (default) or allow.
    default_effect: str = Field(default="deny", max_length=8)
    timeout_s: float = Field(default=30.0)
    max_response_bytes: int = Field(default=4 * 1024 * 1024)
    # Discovery results.
    protocol_era: Optional[str] = Field(default=None, max_length=16)
    protocol_version: Optional[str] = Field(default=None, max_length=32)
    server_info: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    capabilities: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    instructions: Optional[str] = Field(default=None, max_length=4096)
    status: str = Field(default="unknown", max_length=16)  # unknown | ok | error
    last_error: Optional[str] = Field(default=None, max_length=512)
    last_checked_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    tools_refreshed_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    created_by: Optional[str] = Field(default=None, max_length=320)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpTool(SQLModel, table=True):
    """A tool an upstream advertised, with its pinned (approved) definition.

    ``def_hash`` is the hash of the definition the upstream serves now;
    ``approved_hash`` the one an operator accepted (trust on first use). When
    they differ the tool is hidden from clients until someone approves the new
    definition: a server cannot silently swap what a tool does.
    """

    __tablename__ = "mcp_tools"
    __table_args__ = (UniqueConstraint("server_id", "name", name="uq_mcp_tools_server_name"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    server_id: int = Field(
        sa_column=Column(Integer, ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    name: str = Field(max_length=128)
    title: Optional[str] = Field(default=None, max_length=256)
    description: Optional[str] = Field(default=None)
    definition: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    approved_definition: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    def_hash: str = Field(max_length=64)
    approved_hash: Optional[str] = Field(default=None, max_length=64)
    approved_by: Optional[str] = Field(default=None, max_length=320)
    approved_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    enabled: bool = Field(default=True)
    first_seen: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    last_seen: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    removed_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpToolPermission(SQLModel, table=True):
    """Allow/deny rule for tools, attached to one API key or one owner (project).

    ``subject_type`` is ``key`` (subject_id = the key's SHA-256 hash, which
    survives display-prefix collisions and is copied on rotation) or ``owner``
    (subject_id = owner.id). ``server_id`` NULL means every server. ``tool`` is
    an exact name, ``*``, or a prefix ending in ``*``.
    """

    __tablename__ = "mcp_tool_permissions"
    __table_args__ = (Index("ix_mcp_tool_permissions_subject", "subject_type", "subject_id"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    subject_type: str = Field(max_length=8)
    subject_id: str = Field(max_length=128)
    server_id: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=True),
    )
    tool: str = Field(default="*", max_length=128)
    effect: str = Field(default="allow", max_length=8)
    created_by: Optional[str] = Field(default=None, max_length=320)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


# --------------------------------------------------------------------------- #
# M3: the gateway as OAuth 2.1 authorization + resource server for MCP clients.
# Columns mirror alembic/versions/028_mcp_gateway.py exactly.
# --------------------------------------------------------------------------- #
import uuid  # noqa: E402

from sqlalchemy import Boolean, String, Uuid  # noqa: E402

from ..models import EncryptedString  # noqa: E402


class McpOAuthClient(SQLModel, table=True):
    """An MCP client application: CIMD (client_id is its metadata URL), pre-registered, or DCR."""

    __tablename__ = "mcp_oauth_clients"

    client_id: str = Field(sa_column=Column(String(2048), primary_key=True))
    kind: str = Field(max_length=16)  # cimd | preregistered | dcr
    client_name: Optional[str] = Field(default=None, max_length=256)
    metadata_url: Optional[str] = Field(default=None, max_length=2048)
    redirect_uris: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    grant_types: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    token_endpoint_auth_method: str = Field(default="none", max_length=64)
    # SHA-256 hex of a 256-bit random secret (pre-registered confidential clients only).
    client_secret_hash: Optional[str] = Field(default=None, max_length=128)
    client_metadata: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    disabled: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    trusted: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False))
    metadata_fetched_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    created_by: Optional[str] = Field(default=None, max_length=320)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpOAuthConsent(SQLModel, table=True):
    """A user's standing approval of one client for one resource (the approved-client registry)."""

    __tablename__ = "mcp_oauth_consents"
    __table_args__ = (
        UniqueConstraint("user_id", "client_id", "resource", name="uq_mcp_oauth_consents_user_client_resource"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: uuid.UUID = Field(
        sa_column=Column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    )
    client_id: str = Field(
        sa_column=Column(String(2048), ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"), nullable=False)
    )
    resource: str = Field(max_length=2048)
    scopes: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpOAuthGrant(SQLModel, table=True):
    """One authorization (user x client x resource x project). Every token carries its id (``gid``)."""

    __tablename__ = "mcp_oauth_grants"

    id: str = Field(sa_column=Column(String(64), primary_key=True))
    user_id: uuid.UUID = Field(
        sa_column=Column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    client_id: str = Field(
        sa_column=Column(String(2048), ForeignKey("mcp_oauth_clients.client_id", ondelete="CASCADE"), nullable=False)
    )
    owner_id: Optional[str] = Field(default=None, max_length=128)
    resource: str = Field(max_length=2048)
    scopes: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    grant_type: str = Field(default="authorization_code", max_length=64)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    last_used_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_reason: Optional[str] = Field(default=None, max_length=64)


class McpOAuthRefreshToken(SQLModel, table=True):
    """A refresh token, stored as its SHA-256 only. Each use rotates it; reuse revokes the grant."""

    __tablename__ = "mcp_oauth_refresh_tokens"

    token_hash: str = Field(sa_column=Column(String(64), primary_key=True))
    grant_id: str = Field(
        sa_column=Column(String(64), ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"), nullable=False,
                         index=True)
    )
    parent_hash: Optional[str] = Field(default=None, max_length=64)
    issued_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    expires_at: datetime = Field(sa_type=DateTime(timezone=False))
    used_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    revoked_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpOAuthTransient(SQLModel, table=True):
    """Single-use values (authorization requests, codes) keyed by SHA-256, consumed atomically."""

    __tablename__ = "mcp_oauth_transients"

    key_hash: str = Field(sa_column=Column(String(64), primary_key=True))
    kind: str = Field(max_length=32)
    payload: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    expires_at: datetime = Field(sa_type=DateTime(timezone=False), index=True)
    consumed_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class McpSigningKey(SQLModel, table=True):
    """ES256 key the gateway signs MCP access tokens with. The private PEM is Fernet-encrypted."""

    __tablename__ = "mcp_signing_keys"

    kid: str = Field(sa_column=Column(String(64), primary_key=True))
    alg: str = Field(default="ES256", max_length=16)
    private_key_enc: str = Field(sa_column=Column(EncryptedString(), nullable=False))
    public_jwk: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    activated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    retired_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    expires_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


# --------------------------------------------------------------------------- #
# M4: credentials the gateway holds for upstream MCP servers.
# --------------------------------------------------------------------------- #
class McpUpstreamToken(SQLModel, table=True):
    """A per-user upstream OAuth token set (``oauth_user``), encrypted at rest.

    ``subject`` is the gateway user id as a string (the lookup key) and ``user_id`` the
    same id as a FK to ``user.id`` with ON DELETE CASCADE. Access and refresh tokens are Fernet
    encrypted through ``EncryptedString``; ``token_meta`` keeps the non-secret
    facts needed to refresh (issuer, token endpoint, client_id, resource), so a
    later edit of the server's settings cannot redirect a stored refresh token
    to a different authorization server.
    """

    __tablename__ = "mcp_upstream_tokens"
    __table_args__ = (UniqueConstraint("server_id", "subject", name="uq_mcp_upstream_tokens_server_subject"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    server_id: int = Field(
        sa_column=Column(Integer, ForeignKey("mcp_servers.id", ondelete="CASCADE"), nullable=False)
    )
    subject: str = Field(max_length=128)
    # Same id as ``subject``, as a real FK: deleting the gateway user cascades to its upstream tokens.
    user_id: uuid.UUID = Field(
        sa_column=Column(Uuid, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    access_token_enc: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True))
    refresh_token_enc: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True))
    token_type: Optional[str] = Field(default=None, max_length=32)
    scopes: Optional[list] = Field(default=None, sa_column=Column(JSON, nullable=True))
    token_meta: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    expires_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
