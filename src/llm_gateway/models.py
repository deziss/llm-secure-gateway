from enum import Enum
import uuid
from typing import Optional, List, Dict
from sqlalchemy import DateTime, String, TypeDecorator
from sqlalchemy import Enum as SAEnum
from sqlmodel import SQLModel, Field, Column, Relationship
from pydantic import computed_field, model_validator
from sqlalchemy import JSON, LargeBinary, UniqueConstraint, Index, Text, text as sa_text
from datetime import datetime, timezone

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

class EncryptedString(TypeDecorator):
    """Column type that encrypts on write and decrypts on read.

    Delegates to ``services.secret_crypto`` (Fernet, ``enc:v1:`` token
    prefix).  Legacy plaintext values carry no prefix and pass through in
    both directions, so pre-encryption rows keep working and are upgraded
    lazily.  The crypto helpers are imported inside the processors rather
    than at module scope because ``services/__init__.py`` imports this
    module — a top-level import here would be circular at startup. The
    processors only ever run at flush/read time, when imports are safe.
    """

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, str) and value:
            from .services.secret_crypto import encrypt_secret

            return encrypt_secret(value)
        return value

    def process_result_value(self, value, dialect):
        if isinstance(value, str) and value:
            from .services.secret_crypto import decrypt_secret

            return decrypt_secret(value)
        return value


_BACKEND_TYPE_ALIASES = {
    "rayserve": "ray-serve", "ray": "ray-serve", "rayservellm": "ray-serve",
    "textgenerationinference": "tgi", "huggingfacetgi": "tgi",
    "tritonserver": "triton", "tensorrt": "triton", "tensorrtllm": "triton", "trtllm": "triton",
    "trtllmserve": "triton", "nvidianim": "nim", "xorbits": "xinference",
    "azure": "azure-openai", "azureopenai": "azure-openai", "awsbedrock": "bedrock",
    "amazonbedrock": "bedrock", "vertexai": "vertex", "googlevertex": "vertex",
}


class BackendType(str, Enum):
    OLLAMA = "ollama"
    VLLM = "vllm"
    LLAMACPP = "llamacpp"
    # Self-hosted inference engines beyond the original three. All speak the OpenAI
    # API for routing; they differ in how the observability poller reads their metrics.
    RAY_SERVE = "ray-serve"
    SGLANG = "sglang"
    TGI = "tgi"
    TRITON = "triton"          # NVIDIA Triton / TensorRT-LLM (trtllm-serve)
    LMDEPLOY = "lmdeploy"
    NIM = "nim"
    XINFERENCE = "xinference"
    LOCALAI = "localai"
    KSERVE = "kserve"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GOOGLE = "google"
    GROQ = "groq"
    CUSTOM = "custom"
    # Native adapters (providers/adapters.py): the gateway rewrites the OpenAI
    # request for these APIs instead of forwarding it as-is.
    AZURE_OPENAI = "azure-openai"
    BEDROCK = "bedrock"
    VERTEX = "vertex"

    @classmethod
    def _missing_(cls, value: object):
        if isinstance(value, str):
            val_clean = value.lower().replace(".", "").replace("_", "").replace("-", "")
            if val_clean in ("llamacpp", "llama"):
                return cls.LLAMACPP
            alias = _BACKEND_TYPE_ALIASES.get(val_clean)
            if alias:
                return cls(alias)
        return super()._missing_(value)

class ModelServer(SQLModel, table=True):
    """An upstream model server the gateway routes to: an Ollama host, a vLLM
    cluster, an OpenAI account... Called "backend" before v0.13: the table was
    `llmbackend` (renamed by migration 005), the class `LLMBackend` (still an
    alias below), and the type field is still stored as `backend_type`.
    API responses carry it as both `backend_type` and `server_type`; requests
    may send either."""
    __tablename__ = "model_server"

    @model_validator(mode="before")
    @classmethod
    def _accept_server_type(cls, data):
        if isinstance(data, dict) and "server_type" in data and "backend_type" not in data:
            data = {**data, "backend_type": data["server_type"]}
        if isinstance(data, dict) and isinstance(data.get("provider_secrets"), dict):
            # The API takes provider secrets as an object; the column stores it
            # as one encrypted JSON string.
            secrets = {k: v for k, v in data["provider_secrets"].items() if v not in (None, "")}
            import json as _json
            data = {**data, "provider_secrets": _json.dumps(secrets) if secrets else None}
        return data

    @computed_field  # type: ignore[prop-decorator]
    @property
    def server_type(self) -> str:
        bt = self.backend_type
        return bt.value if hasattr(bt, "value") else str(bt)

    name: str = Field(primary_key=True, index=True, description="Unique name for the backend")
    base_url: str = Field(description="Base URL of the LLM server")
    # Non-native: stored as VARCHAR (member names), matching the migrations.
    # A native enum makes SQLAlchemy cast binds to ::backendtype, which fails
    # on databases built by migrations (no such type) or with a stale type.
    backend_type: BackendType = Field(
        default=BackendType.OLLAMA,
        sa_type=SAEnum(BackendType, native_enum=False, create_constraint=False, length=32),
    )
    api_key: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True), description="API Key for the backend (encrypted at rest)")
    models: List[str] = Field(default_factory=list, sa_column=Column(JSON), description="List of available models")
    fallback_urls: List[str] = Field(default_factory=list, sa_column=Column(JSON), description="Fallback backend URLs tried when base_url fails")
    allowed_endpoints: List[str] = Field(default_factory=list, sa_column=Column(JSON), description="List of allowed API endpoints")
    translation_mode: str = Field(default="none", description="Protocol Translation Mode (none, anthropic_to_openai, openai_to_anthropic)")
    normalize_thinking: bool = Field(default=False, description="Whether to extract and normalize thinking blocks (<think>...</think>)")
    weight: int = Field(default=100, description="Load balancing weight (higher = more traffic)")
    gpu_host: Optional[str] = Field(default=None, description="Name of the gpu_host row whose GPUs back this server (null = none)")
    gpu_indices: Optional[List[int]] = Field(default=None, sa_column=Column(JSON), description="Pinned GPU indices on gpu_host (null = attribute automatically)")
    metrics_url: Optional[str] = Field(default=None, description="Prometheus endpoint when it is not <server root>/metrics (Ray metrics export port, Triton :8002)")
    dashboard_url: Optional[str] = Field(default=None, description="Ray dashboard URL, read for Serve application/deployment status")
    # Provider catalog (2.7.0, migration 029). provider_id names a ProviderSpec in
    # providers/catalog.py; provider_config holds its non-secret settings (region,
    # deployment map, auth_style...) and provider_secrets a JSON object of the
    # secret ones (AWS secret key, service-account JSON...), encrypted at rest.
    provider_id: Optional[str] = Field(default=None, max_length=64, index=True, description="Provider catalog id (null = plain server)")
    provider_config: Optional[Dict] = Field(default_factory=dict, sa_column=Column(JSON), description="Non-secret provider settings")
    provider_secrets: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True), description="Provider secrets: a JSON object, encrypted at rest; masked in responses")
    # Per-model options (2.7.2, migration 030), keyed by model name:
    # {"<model>": {"text_only": bool, "max_context": int, "context_fallback": "<model or alias>"}}.
    model_options: Optional[Dict] = Field(default_factory=dict, sa_column=Column(JSON), description="Per-model options keyed by model name (text_only, max_context, context_fallback)")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class GpuHost(SQLModel, table=True):
    """A machine whose GPUs are read by the gateway poller (one row per host, scraped once)."""
    __tablename__ = "gpu_host"

    name: str = Field(primary_key=True, index=True, description="Unique host name")
    url: str = Field(description="Base URL of the agent or exporter")
    source: str = Field(default="agent", description="agent | dcgm | nvidia_smi_exporter | amd_exporter")
    enabled: bool = Field(default=True)
    mode: str = Field(default="pull", max_length=16, description="pull | push")
    token_hash: Optional[str] = Field(default=None, max_length=128, description="SHA-256 hex digest of push ingest token")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))

class ObsIntegration(SQLModel, table=True):
    """An observability integration managed from the admin UI (observability v0.14.2).

    ``config`` holds non-secret settings, ``secrets_enc`` a Fernet-encrypted JSON object of the
    secret ones (API keys, tokens). Keys are the vendor's own env var names, so the same preset
    builders resolve both UI and environment configuration.
    """
    __tablename__ = "obs_integration"

    name: str = Field(primary_key=True, description="Preset id, e.g. langfuse")
    enabled: bool = Field(default=True)
    config: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, server_default="{}"))
    secrets_enc: Optional[str] = Field(default=None, description="Fernet token of a JSON object")
    updated_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_by: Optional[str] = Field(default=None)

class APIKeyScope(str, Enum):
    """Hierarchical scopes for API key access control.

    Format: namespace:action.  Use namespace:* for wildcard.
    Legacy flat scopes (chat, embeddings, etc.) are auto-aliased.
    """
    # Hierarchical (preferred for new keys)
    LLM_CHAT = "llm:chat"
    LLM_EMBED = "llm:embed"
    LLM_READ = "llm:read"
    LLM_ALL = "llm:*"
    # MCP gateway (/mcp): list and call tools of registered MCP servers.
    MCP_TOOLS = "mcp:tools"
    MCP_ALL = "mcp:*"
    ADMIN_ALL = "admin:*"
    WILDCARD = "*"

    # Legacy flat scopes (backward-compatible, aliased at evaluation time)
    CHAT = "chat"
    EMBEDDINGS = "embeddings"
    ADMIN = "admin"
    READ_ONLY = "read_only"

# Separate schema from DB model (no inheritance)
class APIKeyCreate(SQLModel):
    owner: str = Field(description="Owner of the key (user/team)")
    scopes: List[str] = Field(default=["chat"])
    expires_at: Optional[datetime] = None
    # None = inherit the project's limit, then the gateway default (DEFAULT_RATE_LIMIT_*).
    rate_limit_rpm: Optional[int] = Field(default=None, description="Requests per minute limit (None=inherit project, then gateway default)")
    rate_limit_tpm: Optional[int] = Field(default=None, description="Tokens per minute limit (None=inherit project, then gateway default)")
    max_concurrency: Optional[int] = Field(default=None, description="Max concurrent in-flight requests (None=inherit project, then gateway default)")
    rotate_interval_days: Optional[int] = Field(default=None, description="Auto-rotate: schedule a replacement every N days (None=disabled)")
    rotation_grace_days: int = Field(default=7, description="Overlap window in days when this key is rotated")
    monthly_budget_usd: Optional[float] = Field(default=None, description="Monthly spend limit in USD (None=unlimited)")

class APIKey(SQLModel, table=True):
    key_hash: str = Field(primary_key=True, index=True)
    prefix: str = Field(index=True)  # Added index for revoke_key lookups
    owner_id: str = Field(foreign_key="owner.id", index=True, description="Owner of the key")
    scopes: List[str] = Field(sa_column=Column(JSON))
    expires_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    # None = inherit the project's limit, then the gateway default (DEFAULT_RATE_LIMIT_*).
    # Rows created before 2.9.0 keep their stored 60, so nothing changes for them.
    rate_limit_rpm: Optional[int] = Field(default=None, description="Requests per minute limit (None=inherit project, then gateway default)")
    rate_limit_tpm: Optional[int] = Field(default=None, description="Tokens per minute limit (None=inherit project, then gateway default)")
    max_concurrency: Optional[int] = Field(default=None, description="Max concurrent in-flight requests (None=inherit project, then gateway default)")
    monthly_budget_usd: Optional[float] = Field(default=None, description="Monthly spend limit in USD (None=unlimited)")
    rotated_from: Optional[str] = Field(default=None, description="Prefix of the API key this key replaced (rotation lineage)")
    rotate_interval_days: Optional[int] = Field(default=None, description="Auto-rotation interval in days (None=disabled)")
    rotation_grace_days: int = Field(default=7, description="Overlap window in days when this key is rotated")
    rotated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False), description="When this key was replaced by a rotation")
    rotation_notified_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False), description="Last time the rotation-due sweep notified about this key")
    context_config: Optional[dict] = Field(default=None, sa_column=Column(JSON), description="Per-key RCM override config (null fields inherit project/global)")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    is_active: bool = True

    # Back-reference to Owner
    owner: Optional["Owner"] = Relationship(back_populates="api_keys")

class Token(SQLModel):
    access_token: str
    token_type: str

class OwnerType(str, Enum):
    USER = "user"
    PROJECT = "project"

class Owner(SQLModel, table=True):
    id: str = Field(primary_key=True, index=True, description="Unique identifier (e.g., 'user:123')")
    type: OwnerType = Field(
        description="Type of owner",
        sa_type=SAEnum(OwnerType, native_enum=False, create_constraint=False, length=32),
    )
    name: str = Field(description="Human-readable name")
    email: Optional[str] = Field(default=None, description="Contact email")
    user_id: Optional[str] = Field(default=None, description="Linked Auth User ID", index=True)
    block_endpoints: bool = Field(default=True, description="Whether to block dangerous endpoints (/api/pull, etc.) for this owner")
    is_active: bool = Field(default=True, description="Whether this owner is currently active")
    description: Optional[str] = Field(default=None, description="Description of this owner/project")
    max_keys: int = Field(default=5, description="Maximum number of active API keys allowed")
    monthly_budget_usd: Optional[float] = Field(default=None, description="Monthly spend limit in USD (None=unlimited)")
    # Limits every key in this project shares. None inherits the gateway default
    # (DEFAULT_RATE_LIMIT_*); 0 means unlimited for the whole project. A key may
    # set its own, tighter value; the project ceiling still caps all its keys together.
    rate_limit_rpm: Optional[int] = Field(default=None, description="Project-wide requests per minute (None=gateway default, 0=unlimited)")
    rate_limit_tpm: Optional[int] = Field(default=None, description="Project-wide tokens per minute (None=gateway default, 0=unlimited)")
    max_concurrency: Optional[int] = Field(default=None, description="Project-wide in-flight requests (None=gateway default, 0=unlimited)")
    context_config: Optional[dict] = Field(default=None, sa_column=Column(JSON), description="Per-project RCM override config (null fields inherit global)")
    throttle_config: Optional[dict] = Field(default=None, sa_column=Column(JSON), description="Per-project adaptive throttling & fallback override (null fields inherit global)")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    
    # Relationships for cascade operations
    api_keys: List["APIKey"] = Relationship(back_populates="owner", sa_relationship_kwargs={"cascade": "all, delete-orphan", "foreign_keys": "[APIKey.owner_id]"})
    provider_keys: List["ProviderKey"] = Relationship(back_populates="owner", sa_relationship_kwargs={"cascade": "all, delete-orphan"})
    permissions: List["OwnerPermission"] = Relationship(back_populates="owner", sa_relationship_kwargs={"cascade": "all, delete-orphan"})


# Response model for Owner (excludes relationships to prevent serialization issues)
class OwnerResponse(SQLModel):
    id: str
    type: OwnerType
    name: str
    email: Optional[str] = None
    block_endpoints: bool = True
    is_active: bool = True
    description: Optional[str] = None
    max_keys: int = 5
    monthly_budget_usd: Optional[float] = None
    rate_limit_rpm: Optional[int] = None
    rate_limit_tpm: Optional[int] = None
    max_concurrency: Optional[int] = None
    # Linked auth user, so the UI can show who a project belongs to.
    user_id: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

class ProviderKey(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("owner_id", "provider_id", name="uq_owner_provider"),)
    
    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(foreign_key="owner.id", index=True, description="Owner of this key")
    provider_id: str = Field(index=True, description="Provider identifier (e.g. 'openai')")
    encrypted_key: str = Field(description="Encrypted API key")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    
    # Back-reference
    owner: Optional[Owner] = Relationship(back_populates="provider_keys")

class OwnerPermission(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("owner_id", "backend_name", name="uq_owner_backend_perm"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(foreign_key="owner.id", index=True, description="Owner of this permission")
    backend_name: str = Field(foreign_key="model_server.name", index=True, description="Allowed backend")
    allowed_models: List[str] = Field(default_factory=lambda: ["*"], sa_column=Column(JSON), description="List of allowed models, or ['*'] for all")
    allowed_endpoints: List[str] = Field(default_factory=lambda: ["*"], sa_column=Column(JSON), description="DEPRECATED: No longer enforced. Endpoint auth is handled by API key scopes.")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))

    # Back-reference
    owner: Optional[Owner] = Relationship(back_populates="permissions")


class PermissionRequest(SQLModel, table=True):
    """User-submitted request for model server access, gated by admin approval."""
    __tablename__ = "permission_request"

    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(foreign_key="owner.id", index=True, description="Project requesting access")
    backend_name: str = Field(foreign_key="model_server.name", index=True, description="Requested backend")
    requested_models: List[str] = Field(default_factory=lambda: ["*"], sa_column=Column(JSON), description="Requested models, or ['*'] for all")
    comment: Optional[str] = Field(default=None, description="Requester justification or comment")
    status: str = Field(default="pending", index=True, description="pending | approved | rejected | revoked")
    requested_by: str = Field(index=True, description="User ID who submitted the request")
    requested_by_email: Optional[str] = Field(default=None, description="Email of requester")
    reviewed_by: Optional[str] = Field(default=None, description="Admin user ID who approved, rejected, or revoked")
    reviewed_by_email: Optional[str] = Field(default=None, description="Email of reviewing admin")
    review_comment: Optional[str] = Field(default=None, description="Admin comment on review decision")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    reviewed_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class SystemSetting(SQLModel, table=True):
    key: str = Field(primary_key=True, description="Configuration key (e.g., REQUIRE_INVITE)")
    value: str = Field(description="Configuration value")
    updated_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))

class AuditLog(SQLModel, table=True):
    """Persistent audit trail. Written when ENABLE_AUDIT_DB is true."""
    id: Optional[int] = Field(default=None, primary_key=True)
    timestamp: datetime = Field(default_factory=_utcnow, index=True, sa_type=DateTime(timezone=False))
    event_type: str = Field(index=True, description="e.g. policy_eval, key_created, key_revoked")
    identity: str = Field(index=True, description="e.g. apikey:dev-team, spiffe:..., unknown")
    resource: str = Field(description="Affected resource path or ID")
    decision: str = Field(description="allow, deny, error")
    ip_address: Optional[str] = Field(default=None, description="Client IP address")
    metadata_json: dict = Field(default_factory=dict, sa_column=Column(JSON), description="Additional context")


class InviteCode(SQLModel, table=True):
    code: str = Field(primary_key=True, description="Unique invite code")
    created_by: str = Field(description="Admin user email who created this invite")
    used_by: Optional[str] = Field(default=None, description="Email of user who claimed this invite")
    is_used: bool = Field(default=False)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class LLMBot(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, description="Name of the bot")
    platform: str = Field(default="telegram", description="Bot platform (telegram or discord)")
    encrypted_token: str = Field(description="Encrypted API token")
    backend_name: str = Field(foreign_key="model_server.name", description="Target backend")
    model_name: Optional[str] = Field(default=None, description="Optional model override")
    system_prompt: Optional[str] = Field(default=None, description="Optional system prompt override")
    webhook_secret: Optional[str] = Field(default=None, description="Secret token for webhooks")
    enabled: bool = Field(default=True, description="Whether the bot is active")
    history_limit: int = Field(default=10, description="Max conversation messages to retain in memory context")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class LLMBotMessage(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    bot_id: int = Field(foreign_key="llmbot.id", ondelete="CASCADE", description="Associated bot")
    chat_id: str = Field(index=True, description="Unique chat or channel ID from platform")
    role: str = Field(description="Message role: user or assistant")
    content: str = Field(description="Message content")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class LLMBotResponse(SQLModel):
    id: int
    name: str
    platform: str
    backend_name: str
    model_name: Optional[str] = None
    system_prompt: Optional[str] = None
    enabled: bool
    history_limit: int
    created_at: datetime
    webhook_url: Optional[str] = None

# ── v0.6.0: Resilience & Financial Governance ────────────────────────


class FallbackChain(SQLModel, table=True):
    """Ordered list of provider+model targets for automatic rerouting on 429/5xx."""
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True, description="Human-readable chain name, e.g. 'production-code'")
    targets: List[Dict] = Field(default_factory=list, sa_column=Column(JSON),
        description='Ordered list of targets: [{"backend_name": "...", "model": "...", "translate": false}]')
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class ModelAlias(SQLModel, table=True):
    """Virtual model name that resolves to a real provider+model combo."""
    alias: str = Field(primary_key=True, description="Virtual model name, e.g. 'smart-model'")
    backend_name: str = Field(foreign_key="model_server.name", description="Target backend")
    model_name: str = Field(description="Real model name on that backend")
    fallback_chain_id: Optional[int] = Field(default=None, foreign_key="fallbackchain.id",
        description="Optional fallback chain to use on failure")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class SpendRecord(SQLModel, table=True):
    """Per-request cost tracking for budget enforcement."""
    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(index=True, description="Owner who incurred this cost")
    api_key_hash: Optional[str] = Field(default=None, index=True, description="API key used")
    model: str = Field(description="Model name used")
    provider: str = Field(description="Provider type")
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cost_usd: float = Field(default=0.0, description="Calculated cost in USD")
    created_at: datetime = Field(default_factory=_utcnow, index=True, sa_type=DateTime(timezone=False))


# ── v0.7.0: Performance & Caching ────────────────────────────────────


class CachedResponse(SQLModel, table=True):
    """Exact-match response cache for deterministic LLM requests."""
    cache_key: str = Field(primary_key=True, description="SHA-256 of (project, model, answer-changing request fields)")
    model: str = Field(description="Model name")
    response_json: str = Field(description="Full JSON response blob")
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    hit_count: int = Field(default=0, description="Number of cache hits")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    expires_at: datetime = Field(description="Expiry timestamp for TTL enforcement", sa_type=DateTime(timezone=False))


class ModelPricing(SQLModel, table=True):
    """Token pricing definition per model & provider in USD per 1,000,000 (1M) tokens."""
    __tablename__ = "model_pricing"
    __table_args__ = (
        UniqueConstraint("model", "provider", name="uq_model_provider_pricing"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    model: str = Field(index=True, description="Model identifier, e.g. 'gpt-4o', 'claude-3-5-sonnet-20241022'")
    provider: str = Field(default="*", index=True, description="Provider identifier, e.g. 'openai', 'anthropic', '*'")
    input_cost_per_1m: float = Field(default=0.0, description="Cost in USD per 1,000,000 input tokens")
    output_cost_per_1m: float = Field(default=0.0, description="Cost in USD per 1,000,000 output tokens")
    cached_input_cost_per_1m: Optional[float] = Field(default=None, description="Optional cost in USD per 1M cached input tokens")
    source: str = Field(default="manual", description="'manual' or 'provider_catalog'")
    description: Optional[str] = Field(default=None, description="Optional notes or details")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class ModelTelemetryRollup(SQLModel, table=True):
    """1-minute aggregated telemetry rollup per (server, model)."""
    __tablename__ = "model_telemetry_rollups"
    __table_args__ = (
        UniqueConstraint("bucket_time", "server", "model", name="uq_telemetry_bucket_server_model"),
        Index("ix_telemetry_server_model", "server", "model"),
        Index("ix_telemetry_server_model_bucket", "server", "model", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False), description="UTC minute bucket (truncated to minute)")
    server: str = Field(index=True, max_length=64)
    server_type: str = Field(default="unknown", max_length=32)
    model: str = Field(index=True, max_length=128)

    # Traffic counts
    requests: int = Field(default=0)
    errors: int = Field(default=0)

    # Token volume
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    delta_events: int = Field(default=0, description="SSE delta (chunk) events streamed")

    # Latency aggregates
    ttft_sum_ms: float = Field(default=0.0)
    ttft_count: int = Field(default=0)
    ttft_p50_ms: Optional[float] = Field(default=None)
    ttft_p90_ms: Optional[float] = Field(default=None)
    ttft_hist: List[int] = Field(default_factory=list, sa_column=Column(JSON))
    itl_sum_ms: float = Field(default=0.0)
    itl_count: int = Field(default=0)
    duration_sum_ms: float = Field(default=0.0)

    # Throughput aggregates
    decode_tps_sum: float = Field(default=0.0)
    decode_n: int = Field(default=0)

    # Gateway concurrency / queue samples (average = sum / samples_count)
    waiting_sum: int = Field(default=0)
    generating_sum: int = Field(default=0)
    samples_count: int = Field(default=0)

    # Server-reported telemetry (from backend scrape)
    server_rps_sum: float = Field(default=0.0)
    server_tok_s_sum: float = Field(default=0.0)
    server_running_sum: int = Field(default=0)
    server_waiting_sum: int = Field(default=0)
    kv_cache_pct_sum: float = Field(default=0.0)
    server_scrape_count: int = Field(default=0)
    server_running_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    server_waiting_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    kv_cache_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    prefix_hit_pct_sum: float = Field(default=0.0)
    prefix_hit_count: int = Field(default=0)
    spec_accept_pct_sum: float = Field(default=0.0)
    spec_accept_count: int = Field(default=0)

    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class AlertRule(SQLModel, table=True):
    """A threshold rule evaluated by the alert engine on every poller tick."""
    __tablename__ = "alert_rules"

    id: str = Field(primary_key=True, max_length=64)
    name: str = Field(max_length=128)
    metric: str = Field(max_length=48, index=True)
    comparator: str = Field(default=">=", max_length=8)
    threshold: float = Field(default=95.0)
    window_s: int = Field(default=60, description="Condition must hold for this many seconds")
    severity: str = Field(default="warning", max_length=16)
    cooldown_s: int = Field(default=300, description="Min seconds between notifications per episode")
    target_kind: str = Field(default="gateway", max_length=16, description="server|model|gpu|gateway")
    target_filter: List[str] = Field(default_factory=list, sa_column=Column(JSON),
                                     description="Glob patterns limiting which targets this rule evaluates; empty = any")
    description: Optional[str] = Field(default=None, max_length=500)
    enabled: bool = Field(default=True)
    channels: List[str] = Field(default_factory=lambda: ["webhook"], sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class AlertIncident(SQLModel, table=True):
    """One firing episode of (rule, target); closed with state=resolved."""
    __tablename__ = "alert_incidents"
    __table_args__ = (
        Index("ix_alert_incidents_state", "state"),
        Index("ix_alert_incidents_rule_target", "rule_id", "target"),
        Index(
            "uq_alert_incidents_firing",
            "rule_id",
            "target",
            unique=True,
            sqlite_where=sa_text("state = 'firing'"),
            postgresql_where=sa_text("state = 'firing'"),
        ),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    rule_id: str = Field(max_length=64, index=True)
    rule_name: str = Field(default="", max_length=128)
    metric: str = Field(default="", max_length=48)
    target: str = Field(max_length=255, description="server / server:model / host/gpuN / 'gateway'")
    severity: str = Field(default="warning", max_length=16)
    state: str = Field(default="firing", max_length=16, description="firing|resolved")
    started_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    resolved_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    ack_by: Optional[str] = Field(default=None, max_length=128)
    ack_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    ack_note: Optional[str] = Field(default=None)
    summary: str = Field(default="")
    value: float = Field(default=0.0)
    detail: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False, server_default="{}"))
    notified_count: int = Field(default=0)
    last_notified_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class K8sCluster(SQLModel, table=True):
    """A Kubernetes cluster whose inference workloads the gateway watches (read-only).

    ``api_url`` is the API server (https://host:6443) or the literal ``in-cluster`` to use the
    pod's mounted service account. The gateway never creates or changes anything in the cluster.
    """
    __tablename__ = "k8s_cluster"

    name: str = Field(primary_key=True, index=True, max_length=64, description="Unique cluster name")
    api_url: str = Field(max_length=255, description="API server URL, or 'in-cluster'")
    token: Optional[str] = Field(default=None, sa_column=Column(EncryptedString(), nullable=True),
                                 description="Bearer token of a read-only service account (encrypted at rest)")
    ca_cert: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True),
                                   description="PEM CA bundle for the API server")
    verify_tls: bool = Field(default=True)
    namespaces: List[str] = Field(default_factory=list, sa_column=Column(JSON),
                                  description="Namespaces to watch (empty = every namespace RBAC allows)")
    scrape_metrics: bool = Field(default=True, description="Read engine /metrics through the API-server pod proxy")
    enabled: bool = Field(default=True)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class NodeHost(SQLModel, table=True):
    """A machine whose CPU/RAM/disk/container telemetry is scraped by the poller."""
    __tablename__ = "node_hosts"

    name: str = Field(primary_key=True, index=True, max_length=64, description="Unique node name")
    url: str = Field(max_length=255, description="Base URL of node_exporter / cAdvisor")
    source: str = Field(default="node_exporter", max_length=32,
                        description="node_exporter | cadvisor | linux_agent")
    enabled: bool = Field(default=True)
    mode: str = Field(default="pull", max_length=16, description="pull | push")
    token_hash: Optional[str] = Field(default=None, max_length=128, description="SHA-256 hex digest of push ingest token")
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class ModelTelemetry1h(SQLModel, table=True):
    """1-hour aggregated telemetry rollup per (server, model)."""
    __tablename__ = "model_telemetry_1h"
    __table_args__ = (
        UniqueConstraint("bucket_time", "server", "model", name="uq_telemetry_1h_bucket_server_model"),
        Index("ix_telemetry_1h_server_model_bucket", "server", "model", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    server: str = Field(max_length=64)
    server_type: str = Field(default="unknown", max_length=32)
    model: str = Field(max_length=128)
    requests: int = Field(default=0)
    errors: int = Field(default=0)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    delta_events: int = Field(default=0)
    ttft_sum_ms: float = Field(default=0.0)
    ttft_count: int = Field(default=0)
    ttft_p50_ms: Optional[float] = Field(default=None)
    ttft_p90_ms: Optional[float] = Field(default=None)
    ttft_hist: List[int] = Field(default_factory=list, sa_column=Column(JSON))
    itl_sum_ms: float = Field(default=0.0)
    itl_count: int = Field(default=0)
    duration_sum_ms: float = Field(default=0.0)
    decode_tps_sum: float = Field(default=0.0)
    decode_n: int = Field(default=0)
    waiting_sum: int = Field(default=0)
    generating_sum: int = Field(default=0)
    samples_count: int = Field(default=0)
    server_rps_sum: float = Field(default=0.0)
    server_tok_s_sum: float = Field(default=0.0)
    server_running_sum: int = Field(default=0)
    server_waiting_sum: int = Field(default=0)
    kv_cache_pct_sum: float = Field(default=0.0)
    server_scrape_count: int = Field(default=0)
    server_running_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    server_waiting_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    kv_cache_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    prefix_hit_pct_sum: float = Field(default=0.0)
    prefix_hit_count: int = Field(default=0)
    spec_accept_pct_sum: float = Field(default=0.0)
    spec_accept_count: int = Field(default=0)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class ModelTelemetry1d(SQLModel, table=True):
    """1-day aggregated telemetry rollup per (server, model)."""
    __tablename__ = "model_telemetry_1d"
    __table_args__ = (
        UniqueConstraint("bucket_time", "server", "model", name="uq_telemetry_1d_bucket_server_model"),
        Index("ix_telemetry_1d_server_model_bucket", "server", "model", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    server: str = Field(max_length=64)
    server_type: str = Field(default="unknown", max_length=32)
    model: str = Field(max_length=128)
    requests: int = Field(default=0)
    errors: int = Field(default=0)
    prompt_tokens: int = Field(default=0)
    completion_tokens: int = Field(default=0)
    total_tokens: int = Field(default=0)
    delta_events: int = Field(default=0)
    ttft_sum_ms: float = Field(default=0.0)
    ttft_count: int = Field(default=0)
    ttft_p50_ms: Optional[float] = Field(default=None)
    ttft_p90_ms: Optional[float] = Field(default=None)
    ttft_hist: List[int] = Field(default_factory=list, sa_column=Column(JSON))
    itl_sum_ms: float = Field(default=0.0)
    itl_count: int = Field(default=0)
    duration_sum_ms: float = Field(default=0.0)
    decode_tps_sum: float = Field(default=0.0)
    decode_n: int = Field(default=0)
    waiting_sum: int = Field(default=0)
    generating_sum: int = Field(default=0)
    samples_count: int = Field(default=0)
    server_rps_sum: float = Field(default=0.0)
    server_tok_s_sum: float = Field(default=0.0)
    server_running_sum: int = Field(default=0)
    server_waiting_sum: int = Field(default=0)
    kv_cache_pct_sum: float = Field(default=0.0)
    server_scrape_count: int = Field(default=0)
    server_running_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    server_waiting_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    kv_cache_count: int = Field(default=0, sa_column_kwargs={"server_default": "0"})
    prefix_hit_pct_sum: float = Field(default=0.0)
    prefix_hit_count: int = Field(default=0)
    spec_accept_pct_sum: float = Field(default=0.0)
    spec_accept_count: int = Field(default=0)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class GpuMetrics1m(SQLModel, table=True):
    """1-minute aggregated GPU metrics per (host, gpu_index)."""
    __tablename__ = "gpu_metrics_1m"
    __table_args__ = (
        UniqueConstraint("bucket_time", "host", "gpu_index", name="uq_gpu_1m_bucket_host_idx"),
        Index("ix_gpu_1m_host_idx_bucket", "host", "gpu_index", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    host: str = Field(max_length=64)
    gpu_index: int
    uuid: Optional[str] = Field(default=None, max_length=128)
    util_min: Optional[float] = None
    util_avg: Optional[float] = None
    util_max: Optional[float] = None
    mem_pct_min: Optional[float] = None
    mem_pct_avg: Optional[float] = None
    mem_pct_max: Optional[float] = None
    mem_used_mib_avg: Optional[float] = None
    mem_total_mib: Optional[float] = None
    temp_min: Optional[float] = None
    temp_avg: Optional[float] = None
    temp_max: Optional[float] = None
    power_min: Optional[float] = None
    power_avg: Optional[float] = None
    power_max: Optional[float] = None
    xid_max: Optional[int] = None
    ecc_max: Optional[int] = None
    sample_count: int = Field(default=0)


class GpuMetrics1h(SQLModel, table=True):
    """1-hour aggregated GPU metrics per (host, gpu_index)."""
    __tablename__ = "gpu_metrics_1h"
    __table_args__ = (
        UniqueConstraint("bucket_time", "host", "gpu_index", name="uq_gpu_1h_bucket_host_idx"),
        Index("ix_gpu_1h_host_idx_bucket", "host", "gpu_index", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    host: str = Field(max_length=64)
    gpu_index: int
    uuid: Optional[str] = Field(default=None, max_length=128)
    util_min: Optional[float] = None
    util_avg: Optional[float] = None
    util_max: Optional[float] = None
    mem_pct_min: Optional[float] = None
    mem_pct_avg: Optional[float] = None
    mem_pct_max: Optional[float] = None
    mem_used_mib_avg: Optional[float] = None
    mem_total_mib: Optional[float] = None
    temp_min: Optional[float] = None
    temp_avg: Optional[float] = None
    temp_max: Optional[float] = None
    power_min: Optional[float] = None
    power_avg: Optional[float] = None
    power_max: Optional[float] = None
    xid_max: Optional[int] = None
    ecc_max: Optional[int] = None
    sample_count: int = Field(default=0)


class NodeMetrics1m(SQLModel, table=True):
    """1-minute aggregated node metrics per host."""
    __tablename__ = "node_metrics_1m"
    __table_args__ = (
        UniqueConstraint("bucket_time", "host", name="uq_node_1m_bucket_host"),
        Index("ix_node_1m_host_bucket", "host", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    host: str = Field(max_length=64)
    cpu_avg: Optional[float] = None
    cpu_max: Optional[float] = None
    mem_pct_avg: Optional[float] = None
    mem_pct_max: Optional[float] = None
    disk_pct_avg: Optional[float] = None
    disk_pct_max: Optional[float] = None
    net_rx_bps_avg: Optional[float] = None
    net_tx_bps_avg: Optional[float] = None
    load_1m_avg: Optional[float] = None
    sample_count: int = Field(default=0)


class NodeMetrics1h(SQLModel, table=True):
    """1-hour aggregated node metrics per host."""
    __tablename__ = "node_metrics_1h"
    __table_args__ = (
        UniqueConstraint("bucket_time", "host", name="uq_node_1h_bucket_host"),
        Index("ix_node_1h_host_bucket", "host", "bucket_time"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    bucket_time: datetime = Field(sa_type=DateTime(timezone=False))
    host: str = Field(max_length=64)
    cpu_avg: Optional[float] = None
    cpu_max: Optional[float] = None
    mem_pct_avg: Optional[float] = None
    mem_pct_max: Optional[float] = None
    disk_pct_avg: Optional[float] = None
    disk_pct_max: Optional[float] = None
    net_rx_bps_avg: Optional[float] = None
    net_tx_bps_avg: Optional[float] = None
    load_1m_avg: Optional[float] = None
    sample_count: int = Field(default=0)


class AgentRun(SQLModel, table=True):
    """Aggregate view of one agent run (one logical task/turn across requests)."""
    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("ix_agent_runs_last_ts", "last_ts"),
        Index("ix_agent_runs_agent", "agent"),
    )

    run_id: str = Field(primary_key=True, max_length=64)
    agent: str = Field(default="unknown", max_length=64)
    parent_agent: Optional[str] = Field(default=None, max_length=64)
    session_key: Optional[str] = Field(default=None, max_length=128, index=True)
    owner_id: Optional[str] = Field(default=None, max_length=128)
    status: str = Field(default="active", max_length=16, description="active|completed|failed")
    requests: int = Field(default=0)
    errors: int = Field(default=0)
    tokens_in: int = Field(default=0)
    tokens_out: int = Field(default=0)
    cost_usd: float = Field(default=0.0)
    first_ts: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    last_ts: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    handoffs: List[dict] = Field(default_factory=list, sa_column=Column(JSON))


class AgentStep(SQLModel, table=True):
    """One observed step (LLM call, tool or MCP invocation) within an agent run."""
    __tablename__ = "agent_steps"
    __table_args__ = (
        Index("ix_agent_steps_run_seq", "run_id", "seq"),
        Index("ix_agent_steps_ts", "ts"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: str = Field(max_length=64, index=True)
    seq: int = Field(default=0)
    ts: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    kind: str = Field(default="llm", max_length=8, description="llm|tool|mcp")
    agent: str = Field(default="unknown", max_length=64)
    model: str = Field(default="unknown", max_length=128)
    server: Optional[str] = Field(default=None, max_length=64)
    owner_id: Optional[str] = Field(default=None, max_length=128)
    status: str = Field(default="ok", max_length=16, description="ok|error|cancelled")
    dur_ms: float = Field(default=0.0)
    ttft_ms: Optional[float] = Field(default=None)
    tokens_in: int = Field(default=0)
    tokens_out: int = Field(default=0)
    tool: Optional[str] = Field(default=None, max_length=128)
    error: Optional[str] = Field(default=None, max_length=256)
    # Content capture (governance): populated only when OBSERVABILITY_CAPTURE_LEVEL
    # is 'redacted' or 'full'; always None at the default 'metadata' level.
    input_text: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    output_text: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    capture_level: Optional[str] = Field(default=None, max_length=16)


class PolicyProfile(SQLModel, table=True):
    """Per-tenant (per-owner) governance overrides.

    One row per owner. Every field is tri-state: None means "inherit the
    global default" (config / SystemSettings / global allowed_models), while
    a concrete value overrides it for this owner.

    daily_budget_usd is INFORMATIONAL ONLY for now -- it is NOT wired into
    spend enforcement. It is surfaced to the alerting layer (per-owner budget
    warnings) in a later phase.
    """
    __tablename__ = "policy_profiles"

    owner_id: str = Field(primary_key=True, foreign_key="owner.id")
    # Model lists: None = inherit global allowed_models. When set, matching
    # semantics mirror OwnerPermission: '*' allows everything, otherwise the
    # model must appear exactly. denied_models additionally supports prefix
    # wildcards ('gpt-4*') and a '*' deny-all entry; deny wins over allow.
    allowed_models: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    denied_models: Optional[List[str]] = Field(default=None, sa_column=Column(JSON))
    daily_budget_usd: Optional[float] = None  # informational; surfaced to alerts later
    enforce_guardrails: Optional[bool] = None  # None=global, else overrides ENABLE_GUARDRAILS
    pii_masking: Optional[bool] = None  # None=global, else overrides ENABLE_PII_MASKING
    max_concurrent_requests: Optional[int] = None
    description: Optional[str] = None
    # Per-client-agent output profile overrides ({client_id: partial profile});
    # None = inherit the global CLIENT_PROFILES setting. See services/client_profiles.
    client_profiles: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class PromptExemplar(SQLModel, table=True):
    """Semantic prompt-validation exemplar (Know Your Prompts / Know Your Vectors).

    kind="bad": prompts (or poisoned-content exemplars) similar to incoming
    requests should be flagged/blocked. kind="good": approved usage patterns;
    in allowlist/both modes anything dissimilar to all good exemplars is
    flagged. Text is embedded in-process at request time (sparse n-gram), so
    no vectors are stored.
    """
    __tablename__ = "promptexemplar"

    id: str = Field(default_factory=lambda: uuid.uuid4().hex, primary_key=True)
    kind: str = Field(index=True, description="'bad' or 'good'")
    text: str = Field(min_length=8)
    label: Optional[str] = None
    source: Optional[str] = Field(default=None, description="Where the exemplar came from (red-team, ticket, ...)")
    is_active: bool = Field(default=True, index=True)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class AgentContextProfile(SQLModel, table=True):
    """Per-agent context management overrides scoped to an owner (and optional user)."""
    __tablename__ = "agent_context_profile"
    __table_args__ = (
        UniqueConstraint("owner_id", "user_id", "agent_name", name="uq_agent_context_profile_scope"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(foreign_key="owner.id", max_length=128, index=True)
    user_id: Optional[str] = Field(default=None, max_length=128, index=True)
    agent_name: str = Field(max_length=128, index=True)
    context_config: Optional[dict] = Field(default=None, sa_column=Column(JSON, nullable=True))
    is_active: bool = Field(default=True)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))


class ContextSession(SQLModel, table=True):
    """Durable state for one tenant-isolated coding-agent / chat context session."""
    __tablename__ = "context_sessions"
    __table_args__ = (
        UniqueConstraint("owner_id", "session_id", name="uq_context_sessions_owner_session"),
        Index("ix_context_sessions_updated_at", "updated_at"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    tenant_hash: str = Field(max_length=32, index=True)
    owner_id: str = Field(max_length=128, index=True)
    session_id: str = Field(max_length=128, index=True)
    api_key_prefix: Optional[str] = Field(default=None, max_length=64, index=True, description="Non-secret API key prefix that last updated this session")
    model: str = Field(default="", max_length=128)
    max_context_tokens: Optional[int] = None
    current_tokens: int = Field(default=0)
    epoch: int = Field(default=0)
    memory_version: int = Field(default=1)
    prefix_hash: Optional[str] = Field(default=None, max_length=64)
    prefix_len: int = Field(default=0)
    compaction_count: int = Field(default=0)
    tokens_saved_total: int = Field(default=0)
    active_task: Optional[str] = Field(default=None, max_length=500)
    summary_json: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    last_compaction_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))
    updated_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False))


class ContextBlob(SQLModel, table=True):
    """Reversible archive for cleared tool outputs, turns, and durable memory snippets."""
    __tablename__ = "context_blobs"
    __table_args__ = (
        Index("ix_context_blobs_owner_session", "owner_id", "session_id"),
    )

    ref_id: str = Field(primary_key=True, max_length=64)
    owner_id: str = Field(max_length=128, index=True)
    session_id: str = Field(max_length=128, index=True)
    kind: str = Field(default="tool_output", max_length=32, description="tool_output|turn|memory")
    tool_name: Optional[str] = Field(default=None, max_length=128)
    tool_call_id: Optional[str] = Field(default=None, max_length=128)
    content_type: str = Field(default="text/plain", max_length=64)
    byte_size: int = Field(default=0)
    token_estimate: int = Field(default=0)
    summary_stub: str = Field(default="", max_length=512)
    content_compressed: Optional[bytes] = Field(default=None, sa_column=Column(LargeBinary, nullable=True))
    meta_json: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False), index=True)
    expires_at: Optional[datetime] = Field(default=None, sa_type=DateTime(timezone=False), index=True)


class ContextEvent(SQLModel, table=True):
    """Audit trail of context observations, tool clearing, compactions, and forks."""
    __tablename__ = "context_events"
    __table_args__ = (
        Index("ix_context_events_owner_session", "owner_id", "session_id"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    owner_id: str = Field(max_length=128, index=True)
    session_id: str = Field(max_length=128, index=True)
    epoch: int = Field(default=0)
    strategy: str = Field(default="observe", max_length=32)
    tokens_before: int = Field(default=0)
    tokens_after: int = Field(default=0)
    items_affected: int = Field(default=0)
    cache_hit_tokens: Optional[int] = None
    duration_ms: float = Field(default=0.0)
    detail: Optional[str] = Field(default=None, max_length=512)
    created_at: datetime = Field(default_factory=_utcnow, sa_type=DateTime(timezone=False), index=True)


# Pre-v0.13 names, kept so existing imports and plugins keep working.
LLMBackend = ModelServer
ServerType = BackendType
