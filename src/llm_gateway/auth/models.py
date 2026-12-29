from typing import Optional
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, JSON
from sqlalchemy import Enum as SAEnum
from sqlmodel import SQLModel, Field
import uuid
from enum import Enum


# All timestamp columns in this database are `TIMESTAMP WITHOUT TIME ZONE` and
# every value written is naive UTC (see _utcnow below).  Since sqlmodel 0.0.23 a
# bare `datetime` annotation maps to UTCDateTime(timezone=True), which rejects
# naive values outright -- so table fields pin sa_type=DateTime(timezone=False)
# to match the existing schema.  sa_type is used rather than a NaiveDatetime
# annotation because it works on every sqlmodel version this project supports.
# Non-table request/response schemas keep bare `datetime` so API clients may
# still send timezone-aware values.
def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

class Role(str, Enum):
    ADMIN = "ADMIN"
    MANAGER = "MANAGER"
    DEVELOPER = "DEVELOPER"
    VIEWER = "VIEWER"

# Database Model
class User(SQLModel, table=True):
    __tablename__ = "user"
    
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    email: str = Field(index=True, unique=True)
    hashed_password: str
    is_active: bool = Field(default=True)
    is_superuser: bool = Field(default=False)
    is_verified: bool = Field(default=False)
    # Non-native (VARCHAR), matching the migrations; see models.ModelServer.
    role: Role = Field(
        default=Role.VIEWER,
        sa_type=SAEnum(Role, native_enum=False, create_constraint=False, length=32),
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    last_login: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    context_config: Optional[dict] = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
        description="Optional per-user context management overrides (mode='off' inherits).",
    )


# --------------------------------------------------------------------------- #
# OIDC single sign-on (2.5.0, migration 027_sso; licence capability "sso").
# --------------------------------------------------------------------------- #
from typing import List  # noqa: E402

from sqlalchemy import JSON, Column, UniqueConstraint  # noqa: E402

from ..models import EncryptedString  # noqa: E402  (models.py never imports auth.models)


class SSOProvider(SQLModel, table=True):
    """One OIDC identity provider. ``id`` is an admin-chosen slug used in URLs."""

    __tablename__ = "sso_provider"

    id: str = Field(primary_key=True, max_length=64)
    label: str
    enabled: bool = Field(default=True)
    # Exact issuer (``iss``). Entra multi-tenant apps may use the ``{tenantid}``
    # template, which then requires allowed_tenants.
    issuer: str
    discovery_url: Optional[str] = Field(default=None)
    client_id: str
    client_secret: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True))
    scopes: str = Field(default="openid email profile")
    allowed_algs: List[str] = Field(default_factory=lambda: ["RS256"], sa_column=Column(JSON, nullable=False))
    email_claim: str = Field(default="email")
    # Dotted claim path, e.g. "groups" or Keycloak's "realm_access.roles".
    groups_claim: Optional[str] = Field(default="groups")
    # [{"group": "gateway-admins", "role": "ADMIN"}, ...]; the highest mapped role wins.
    role_mappings: List[dict] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    default_role: str = Field(default="VIEWER")
    require_group_match: bool = Field(default=False)
    # Off by default: turning it on needs allowed_domains or allowed_tenants.
    auto_provision: bool = Field(default=False)
    link_existing: bool = Field(default=False)
    trust_email: bool = Field(default=False)
    allowed_domains: List[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    allowed_tenants: List[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    rp_logout: bool = Field(default=False)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class UserIdentity(SQLModel, table=True):
    """Link between a gateway user and one (provider, subject) pair."""

    __tablename__ = "user_identity"
    __table_args__ = (
        UniqueConstraint("provider_id", "issuer", "subject", name="uq_user_identity_provider_issuer_subject"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: uuid.UUID = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    provider_id: str = Field(foreign_key="sso_provider.id", ondelete="CASCADE", max_length=64)
    # The token's exact ``iss``: a subject is only unique within one issuer
    # (Entra {tenantid} providers see one issuer per tenant).
    issuer: str = Field(default="", max_length=512)
    subject: str = Field(max_length=255)
    email: Optional[str] = Field(default=None)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    last_login: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
