# API Reference

Base URL: `http://localhost:6130`

Interactive docs (Swagger UI): `GET /docs`

---

## Authentication

All proxy and admin API endpoints require one of:

| Method | Header / Cookie | Notes |
|---|---|---|
| API Key | `Authorization: Bearer sk-gateway-...` | Primary method for programmatic access |
| API Key | `x-api-key: sk-gateway-...` | Alternative header |
| Cookie | `fastapiusersauth=<token>` | Set automatically after browser login |
| SPIFFE | `X-Spiffe-ID: spiffe://...` | Zero-trust mesh workloads only |

Unauthenticated requests return `401 Unauthorized`.

---

## Pagination

All list endpoints support pagination via query parameters:

| Parameter | Type | Default | Description |
|---|---|---|---|
| `skip` | int | `0` | Number of records to skip (min: 0) |
| `limit` | int | `50` | Max records to return (min: 1, max: 1000) |

Example: `GET /admin/backends?skip=0&limit=20`

---

## Auth Endpoints

### `POST /auth/jwt/login`
Obtain a Bearer token.

**Request** (`application/x-www-form-urlencoded`)
```
username=admin@example.com&password=yourpassword
```

**Response `200`**
```json
{ "access_token": "eyJ...", "token_type": "bearer" }
```

### `POST /auth/jwt/logout`
Invalidate the current Bearer token.

### `POST /auth/cookie/login`
Obtain a session cookie. Used by the Admin UI.

**Request** (`application/x-www-form-urlencoded`)
```
username=admin@example.com&password=yourpassword
```

**Response `204`** — Sets `fastapiusersauth` cookie.

### `POST /auth/cookie/logout`
Clear the session cookie.

### `POST /auth/register`
Register a new user. Requires a valid invite code if `REQUIRE_INVITE=true` (system setting).

**Request**
```json
{
  "email": "dev@example.com",
  "password": "securepassword",
  "invite_code": "abc123"
}
```

**Response `201`**
```json
{
  "id": "uuid",
  "email": "dev@example.com",
  "is_active": true,
  "is_superuser": false,
  "is_verified": false
}
```

### `POST /auth/forgot-password`
Trigger a password reset email.

**Request**
```json
{ "email": "user@example.com" }
```

### `POST /auth/reset-password`
Reset password using a token from the email.

**Request**
```json
{ "token": "reset-token", "password": "newpassword" }
```

### Single sign-on (OIDC)
Needs the `sso` licence capability (Pro/Enterprise). Without it the browser endpoints
answer 404 and the admin endpoints 403. Setup per identity provider: [SSO.md](SSO.md).

| Method & path | Purpose |
|---|---|
| `GET /auth/sso/{id}/login?next=/path&remember=true` | Starts the authorization-code + PKCE flow; 302 to the IdP. `next` must be a relative path (anything else becomes `/`). |
| `GET /auth/sso/{id}/callback` | IdP redirect target. On success sets the same `fastapiusersauth` session cookie as `/auth/cookie/login` and 303s to `next`; on failure 303s to `/login?sso_error=<code>`. |
| `POST /auth/sso/end-session` | Clears the session. Returns `{"redirect": "<IdP end-session URL>"}` when the session's provider has RP-initiated logout on, else `{"redirect": null}`. CSRF header required. |
| `POST /auth/sso/{id}/end-session` | Same, for a named provider. |

`sso_error` codes: `state`, `token`, `idp_error`, `unavailable`, `domain_denied`,
`tenant_denied`, `group_required`, `email_missing`, `email_unverified`, `not_linked`,
`superuser_link_blocked`, `no_account`, `inactive`.

While SSO-only is active, `POST /auth/cookie/login` and `/auth/jwt/login` answer
`403 {"detail": "SSO_REQUIRED"}` for a correct password of a non-break-glass user.

#### Admin: `/admin/sso-providers` (admin role)
| Method & path | Purpose |
|---|---|
| `GET /admin/sso-providers` | List providers. `client_secret` is always masked; `redirect_uri` is the value to register at the IdP. |
| `POST /admin/sso-providers` | Create. Body: `id` (slug), `label`, `issuer`, `client_id`, optional `client_secret`, `discovery_url`, `scopes`, `allowed_algs` (asymmetric only), `email_claim`, `groups_claim`, `role_mappings` `[{group, role}]`, `default_role`, `require_group_match`, `auto_provision`, `link_existing`, `trust_email`, `allowed_domains`, `allowed_tenants`, `rp_logout`, `enabled`. |
| `GET /admin/sso-providers/{id}` | One provider. |
| `PUT /admin/sso-providers/{id}` | Partial update. A masked or omitted `client_secret` keeps the stored one. |
| `DELETE /admin/sso-providers/{id}` | Delete the provider and its identity links (users stay). |
| `POST /admin/sso-providers/{id}/test` | Fetches discovery and JWKS; returns `{ok, issuer, signing_keys, signing_algs, warnings, redirect_uri}` or `{ok: false, error}`. |
| `GET /admin/sso-providers/settings` | `{sso_only, sso_only_active, break_glass_emails, emergency_password_login}`. |
| `PUT /admin/sso-providers/settings` | `{sso_only?, break_glass_emails?}`. Refused (422) when no provider is enabled or no active break-glass account would remain. |
| `GET /admin/sso-providers/identities` | `{user_id: [provider_id, ...]}`, for the users page SSO badge. |

---

## Admin — System

> All `/admin/*` routes require an authenticated session (cookie or Bearer). Most require `role=ADMIN` or `role=MANAGER`.

### `GET /health`
Liveness + basic readiness check (verifies DB is reachable). No authentication required.

**Response `200`**
```json
{ "status": "ok", "service": "llm-gateway", "database": "up" }
```

### Health Probes

Kubernetes-oriented probes (unauthenticated, registered before the proxy catch-all):

| Endpoint | Purpose |
|---|---|
| `GET /health/startup` | Startup probe — confirms initial gateway bootstrap has finished before liveness/readiness probes begin |
| `GET /health/live` | Liveness probe — lightweight process/event-loop health check (avoids restart loops on transient DB issues) |
| `GET /health/ready` | Readiness probe — verifies required dependencies (database connectivity) before receiving traffic |

See [KUBERNETES.md](KUBERNETES.md#health-probes) for probe wiring guidance.

### `GET /admin/dashboard`
Redirects to the admin UI at `/` (kept for old bookmarks).

### `GET /admin/ui/context`
Bootstrap for the admin UI: `{version, user|null, caps, tier, registration, remember_days,
allow_insecure_http, scope_options, sso_providers: [{id, label}], password_login, sso_session}`. Answers 200 when signed out (`user: null`).

### Dashboard data endpoints

The dashboard page asks for each card on **its own schedule** instead of pulling one
big payload every 30 s, so these endpoints exist separately. Each card's refresh
cadence is floored by a server-defined minimum; all responses carry `Cache-Control` / `ETag` validators, and
`/spend` is additionally long-cached because it only buckets by day.

| Endpoint | Feeds | Default / minimum cadence |
|---|---|---|
| `GET /admin/dashboard/overview?range={1h\|24h\|7d\|30d}` | KPI headline, alerts, cache, security, model-server cards | 30 s / 10 s |
| `GET /admin/dashboard/traffic-24h?range={1h\|24h\|7d\|30d}` | 24-Hour Inference Telemetry timeline (`range` defaults to `24h`; the path name is historical) | 120 s / 60 s |
| `GET /admin/dashboard/top-models` | Top-5 models this month | 600 s / 300 s |
| `GET /admin/dashboard/spend` | 14-Day Spend Trajectory + money tiles (daily buckets, long-cached) | 86 400 s / 3 600 s |
| `GET /admin/dashboard/summary?range=…` | All of the above in one payload — kept for compatibility, no longer used by the dashboard | — |
| `GET /admin/metrics/live` and `GET /admin/metrics/stream` | **Live Traffic** card + active-IP table: instantaneous token rates and edge IPs. `stream` is an SSE push that emits every second the moment the poller records data; `live` is the same payload over one-shot polling for non-SSE clients | push (SSE, 1 s), 1 s floor |

`traffic` in both payloads is 15 per-minute buckets, oldest first:
`{"minute": 1765890000, "label": "06:20", "count": 3}`. `minute` is the start of the
bucket in epoch **seconds** — chart it with that, so the axis renders in the viewer's
time zone. `label` is the same minute as `HH:MM` in **UTC** (never the server's local
clock) and exists only as a fallback for readers without a time-zone formatter.

### `GET /admin/active-ips`
List IP addresses active within the last 5 minutes, with requester detail.

**Response `200`**
```json
[
  {
    "ip": "192.168.48.6",
    "last_seen_seconds_ago": 12,
    "real_ip": "203.0.113.9",
    "ip_display": "203.0.113.9",
    "user_agent": "OpenAI/Python 1.35.0",
    "client_tool": "openai-python",
    "request_count": 12,
    "last_method": "POST",
    "last_path": "/v1/chat/completions",
    "models": ["qwen3-30b-fp8"]
  }
]
```

`real_ip` is the left-most `X-Forwarded-For` hop (or `X-Real-IP`) when the gateway sits
behind a proxy, else `null` and `ip_display` falls back to `ip`. `client_tool` is sniffed
from the User-Agent (`openai-python`, `curl`, `langchain`, `vscode/cursor`, browsers…) and
is `null` when unrecognised. `models` holds up to the 3 most recent models the IP called.

### `GET /admin/metrics`
System metrics snapshot.

**Response `200`**
```json
{
  "active_ips": [...],
  "total_active_ips": 3,
  "total_backends": 2,
  "total_users": 5
}
```

---

## Model servers (formerly Backends)

A **model server** is an upstream the gateway routes to: an Ollama host, a vLLM cluster, an OpenAI account and so on.

Every route below is served at `/admin/servers/...` (canonical since v0.13.0) and at the original `/admin/backends/...`, which is kept for existing clients and marked **deprecated** in the OpenAPI schema.

Responses include the server type as both `backend_type` and `server_type`. Requests may send either; `backend_type` wins if both are present.

The proxy routes `/provider/{type}/...` and `/direct/{server}/...` are unchanged.


### `GET /admin/backends`
List all registered LLM backends.

**Response `200`**
```json
[
  {
    "name": "local-ollama",
    "base_url": "http://ollama:11434",
    "backend_type": "ollama",  // "ollama" | "vllm" | "llamacpp" | "ray-serve" | "sglang" | "tgi" | "triton" | "lmdeploy" | "nim" | "kserve" | "xinference" | "localai" | "openai" | "anthropic" | "google" | "groq" | "custom" | "azure-openai" | "bedrock" | "vertex"
    "metrics_url": null,       // optional: Prometheus URL(s) when not <server>/metrics (Ray metrics port, Triton :8002)
    "dashboard_url": null,     // optional: Ray dashboard, for Ray Serve app/deployment status
    "models": ["llama3.2:latest", "mistral:latest"],
    "fallback_urls": [],
    "allowed_endpoints": ["api/chat", "api/generate", "v1/chat/completions"],
    "created_at": "2026-03-01T10:00:00"
  }
]
```

### `POST /admin/backends`
Register a new LLM backend.

**Request**
```json
{
  "name": "local-ollama",
  "base_url": "http://ollama:11434",
  "backend_type": "ollama",
  "api_key": null,
  "models": ["llama3.2:latest"],
  "fallback_urls": ["http://backup-ollama:11434"],
  "allowed_endpoints": ["api/chat", "api/generate", "v1/chat/completions"]
}
```

**Response `200`** — Returns the created backend object.

### `GET /admin/backends/{name}`
Get a single backend by name.

### `PATCH /admin/backends/{name}`
Update backend fields. Only provided fields are changed.

**Request**
```json
{
  "models": ["llama3.2:latest", "gemma3:4b"],
  "fallback_urls": ["http://backup:11434"]
}
```


Since v1.2.0 `metrics_url`, `dashboard_url`, `translation_mode` and `normalize_thinking` can be
patched too; send `null` or `""` to clear a URL.

### Provider presets (2.7.0)

A server may name a **provider preset** from the catalog (see [PROVIDERS.md](PROVIDERS.md)).
Three fields carry it on `POST` and `PATCH`:

| Field | Type | Notes |
|---|---|---|
| `provider_id` | string \| null | Catalog id, e.g. `mistral`, `bedrock`, `vertex`, `azure-openai`. Unknown ids are rejected with `422`. Sets `backend_type` from the preset. |
| `provider_config` | object | Non-secret settings: URL variables (`region`, `resource`...), `auth_style`, `api_mode`, `api_version`, `deployments` (model to deployment map), `project`, `location`... |
| `provider_secrets` | object | Secret settings (`aws_secret_access_key`, `aws_session_token`, `service_account_json`, `client_secret`). Stored encrypted. |

- When `base_url` is blank, the gateway renders it from the preset template (`422` when a URL variable is missing).
- Secret fields sent inside `provider_config` are moved into `provider_secrets`.
- Responses never return secret values: `provider_secrets` comes back as a JSON string of the
  stored key names with every value `"********"`.
- On `PATCH`, a masked value keeps the stored secret, an empty string or `null` deletes it, and
  any other value replaces it. Keys left out are kept.
- `GET /admin/backends/{name}/health` asks a native adapter (Bedrock model list, Vertex token,
  Azure model list) instead of probing paths; `POST /admin/backends/{name}/sync-models` uses the
  preset's model list (or its model hints when the provider has none).

```json
{
  "name": "bedrock-eu",
  "base_url": "",
  "provider_id": "bedrock",
  "provider_config": {"region": "eu-west-1", "aws_access_key_id": "AKIA..."},
  "provider_secrets": {"aws_secret_access_key": "..."}
}
```

### Per-model options (`model_options`)
Since v2.7.2 a server takes `model_options` on `POST`, `PATCH` and in responses: an object keyed by
model name. Each value takes three optional fields:

| Field | Type | Notes |
|---|---|---|
| `text_only` | boolean | Describe images before sending, so the request skips the failed first call. |
| `max_context` | integer | Context window in tokens, `256` to `10000000`. |
| `context_fallback` | string | Model or alias to use when the prompt does not fit. At most 128 characters, and not the model itself. |

- Unknown option keys, wrong types and out-of-range values are rejected with `422`, so a typo cannot
  silently do nothing.
- Entries with nothing set (or `text_only: false`) are dropped on save. `"model_options": null` clears all.

```json
{"model_options": {"qwen3-coder-next": {"text_only": true, "max_context": 262144, "context_fallback": "big-context"}}}
```

### `GET /admin/backends/providers`
The provider catalog, for building the add-server form. Any signed-in user may read it; it holds no secrets.

**Response `200`**
```json
{
  "groups": ["Cloud APIs", "Hyperscalers", "Inference platforms", "Aggregators and gateways", "Regional"],
  "providers": [
    {
      "id": "bedrock",
      "label": "Amazon Bedrock",
      "group": "Hyperscalers",
      "docs_url": "https://docs.aws.amazon.com/bedrock/...",
      "protocol": "bedrock",
      "backend_type": "bedrock",
      "base_url": "https://bedrock-runtime.{region}.amazonaws.com",
      "url_variables": ["region"],
      "fields": [{"name": "region", "label": "Region", "target": "url", "kind": "text", "required": true,
                  "default": "us-east-1", "placeholder": "", "help": "", "options": []}],
      "models_path": "/models",
      "auth_style": "sigv4",
      "auth_styles": ["sigv4", "bearer"],
      "model_hints": ["amazon.nova-pro-v1:0"],
      "verified": true,
      "notes": ""
    }
  ]
}
```

### `DELETE /admin/backends/{name}`
Delete a backend and its associated permissions.

---

## Projects (formerly Owners)

A **project** is an API consumer: it holds API keys, a monthly budget and backend permissions, and is what spend is billed to. It is not a login. **Users** are the people who sign in to the admin panel; a project can be linked to one user (`type: "user"`, shown as *Personal*) or to none (`type: "project"`, shown as *Team or service*).

Every route below is served at `/admin/projects/...` (canonical since v0.13.0) and at the original `/admin/owners/...` path, which is kept for existing clients and marked **deprecated** in the OpenAPI schema. Request and response bodies are identical; field names such as `owner_id` are unchanged.

### `GET /admin/owners`
List all owners.

**Response `200`**
```json
[
  {
    "id": "user:alice",
    "type": "user",
    "name": "Alice",
    "email": "alice@example.com",
    "block_endpoints": true,
    "is_active": true,
    "max_keys": 5,
    "created_at": "2026-03-01T10:00:00"
  }
]
```

### `POST /admin/owners`
Create a new owner.

**Request**
```json
{
  "id": "user:alice",
  "type": "user",
  "name": "Alice",
  "email": "alice@example.com",
  "block_endpoints": true,
  "max_keys": 5
}
```

### `GET /admin/owners/{owner_id}`
Get a single owner with their API keys.

### `PUT /admin/owners/{owner_id}`
Update owner fields.

### `DELETE /admin/owners/{owner_id}`
Delete owner and cascade-delete all their API keys, provider keys, and permissions.

### `POST /admin/owners/{owner_id}/api-keys`
Create an API key for an owner.

**Request**
```json
{
  "owner": "user:alice",
  "scopes": ["chat"],
  "expires_at": null,
  "rate_limit_rpm": 60
}
```

**Response `200`**
```json
{
  "key": "sk-gateway-<random>",
  "prefix": "sk-gateway-KpX...",
  "owner_id": "user:alice",
  "scopes": ["chat"],
  "rate_limit_rpm": 60
}
```

> **Important**: The full key is only returned once. Store it immediately.

### `DELETE /admin/owners/{owner_id}/api-keys/{prefix}`
Revoke an API key by its prefix.

### `POST /admin/owners/{owner_id}/provider-keys`
Store an encrypted provider API key for an owner.

**Request**
```json
{
  "provider": "openai",
  "key": "sk-..."
}
```

### `GET /admin/owners/{owner_id}/provider-keys`
List provider key metadata (provider IDs only — keys are never returned).

### `POST /admin/owners/{owner_id}/permissions`
Grant or update an owner's access to a backend (also served at `/admin/projects/{owner_id}/permissions`). Idempotent upsert on `(owner_id, backend_name)`: if a permission row already exists, `allowed_models` is updated in place and `200` is returned.

**Request**
```json
{
  "backend_name": "local-ollama",
  "allowed_models": ["*"],
  "allowed_endpoints": ["*"]
}
```

Use `["*"]` to allow all models or endpoints. Use specific values to restrict:
```json
{
  "allowed_models": ["llama3.2:latest"],
  "allowed_endpoints": ["v1/chat/completions"]
}
```

### `DELETE /admin/owners/{owner_id}/permissions/{permission_id}`
Revoke an owner's access to a backend (also served at `/admin/projects/{owner_id}/permissions/{permission_id}`).

### Permission Approval Gate

Also mirrored under `/admin/projects/{owner_id}/permission-requests`.

- **`POST /admin/owners/{owner_id}/permission-requests`** — Project owner, manager, or admin submits a request (`backend_name`, `requested_models`, optional `comment`). Created with `status: "pending"`.
- **`GET /admin/owners/{owner_id}/permission-requests?status=`** — List requests for a project (newest first).
- **`GET /admin/permission-requests?status=`** — Admin-only global approval queue across all projects.
- **`POST /admin/permission-requests/{request_id}/approve`** — Admin-only. Optional body `{ "review_comment": "...", "allowed_models": [...] }`. Upserts `OwnerPermission`, invalidates permission cache, marks `approved`.
- **`POST /admin/permission-requests/{request_id}/reject`** — Admin-only. Optional body `{ "review_comment": "..." }`. Marks `rejected`.
- **`POST /admin/permission-requests/{request_id}/revoke`** — Admin-only. Optional body `{ "review_comment": "..." }`. Removes matching `OwnerPermission`, invalidates permission cache, marks `revoked`.

---

## Users

### `GET /admin/users`
List all registered users. Admin/Manager only.

### `GET /admin/users/me`
Get the currently authenticated user.

### `PATCH /admin/users/{user_id}`
Update user fields (role, is_active, etc.). Admin only.

**Request**
```json
{ "role": "DEVELOPER", "is_active": true }
```

### `POST /admin/users/{user_id}/reset-password`
Reset user password. Admin only.

### `POST /admin/users/{user_id}/revoke-sessions` (2.14.0)
Reject every session cookie the user already holds, whatever signed it in. Admin only.
No password rotation and no restart. `400` on a malformed UUID, `404` on an unknown user.

**Response**
```json
{ "status": "sessions_revoked", "user_id": "0b6e...", "revoked_at": 1766375000 }
```

### `DELETE /admin/users/{user_id}`
Delete a user account. Admin only.

---

## Settings

### `GET /admin/settings`
Get all settings. Returns a list of setting objects.

**Response `200`**
```json
[
  { "key": "REQUIRE_INVITE", "value": "false" },
  { "key": "ENABLE_MODEL_FEDERATION", "value": "false" },
  { "key": "ENABLE_EXPERIMENTAL_ROUTING", "value": "false" },
  { "key": "ENABLE_RETRY_BACKOFF", "value": "false" }
]
```

### `PATCH /admin/settings/{key}`
Update a setting.

**Request**
```json
{ "value": "true" }
```

### System Setting Keys

| Key | Values | Description |
|---|---|---|
| `REQUIRE_INVITE` | `true` / `false` | Gate registration behind invite codes |
| `ENABLE_MODEL_FEDERATION` | `true` / `false` | Enable federated model list aggregation |
| `ENABLE_EXPERIMENTAL_ROUTING` | `true` / `false` | Enable random load-balancing across matching backends |
| `ENABLE_RETRY_BACKOFF` | `true` / `false` | Retry failed backend requests with exponential backoff |
| `ENABLE_EXACT_CACHE` / `ENABLE_SEMANTIC_CACHE` | `true` / `false` | Response caches ([CACHING.md](CACHING.md)) |
| `CACHE_SCOPE` | `project` / `key` / `shared` | Who shares cached answers (default `project`) |
| `VLLM_CACHE_SALT` | `true` / `false` | Send a per-partition `cache_salt` to vLLM servers |

### `POST /admin/cache/purge`
Admin. Deletes every cached response (Redis, database, each replica's memory) and returns `{"purged": {"memory": n, "redis": n, "db": n}}`. Audited as `response_cache_purged`.

Requests may send `X-Gateway-Cache-Namespace: <id>` to narrow their cache partition; see [CACHING.md](CACHING.md).

### `GET /admin/invites`
List all invite codes and their usage status.

### `POST /admin/invites`
Create a new invite code. Admin only.

**Response `200`**
```json
{ "code": "abc123xyz" }
```

### `DELETE /admin/invites/{code}`
Delete an invite code.

---

## Admin — Spend & Model Token Pricing

Track real-time spend and configure per-model token pricing in USD per 1,000,000 (1M) tokens.

### `GET /admin/spend/summary`
Monthly spend summary grouped by project/owner.

### `GET /admin/spend/by-model`
Monthly spend summary grouped by model and provider.

### `GET /admin/pricing`
List all active model token pricing rules.

### `POST /admin/pricing`
Create or manually override token pricing for a model.
```json
{
  "model": "gpt-4o",
  "provider": "openai",
  "input_cost_per_1m": 2.50,
  "output_cost_per_1m": 10.00,
  "cached_input_cost_per_1m": 1.25,
  "description": "Standard production tier"
}
```
When a row for the same model and provider exists, `cached_input_cost_per_1m` and `description` keep their stored values if left out of the body; send `null` to clear them.

### `PUT /admin/pricing/{id}`
Update token rates for an existing model pricing entry. Only the fields sent are changed; `null` clears `cached_input_cost_per_1m` or `description`.

### `DELETE /admin/pricing/{id}`
Delete a custom model pricing rule.

### `POST /admin/pricing/sync-catalog`
Sync benchmark provider catalog rates into the pricing table.
```json
{
  "provider": "openai"
}
```

---

## Proxy — V1 (Model-Based Routing)

All V1 routes require API key authentication.

### `GET /api/tags`
Federated Ollama model list (requires `ENABLE_MODEL_FEDERATION=true`).

**Response `200`**
```json
{
  "models": [
    {
      "name": "llama3.2:latest",
      "model": "llama3.2:latest",
      "size": 0,
      "digest": "federated",
      "details": { "family": "federated" }
    }
  ]
}
```

### `GET /api/version`
Ollama-compatible version endpoint for CLI, OpenWebUI, and client handshakes.

**Response `200`**
```json
{
  "version": "0.13.0"
}
```

### `GET /v1/models`
Federated OpenAI-compatible model list (requires `ENABLE_MODEL_FEDERATION=true`).

**Response `200`**
```json
{
  "object": "list",
  "data": [
    { "id": "llama3.2:latest", "object": "model", "owned_by": "local-ollama" }
  ]
}
```

### `ANY /{path}`
Proxy any request to the appropriate backend based on the `model` field in the request body.

**Example**
```bash
curl -X POST http://localhost:6130/v1/chat/completions \
  -H "Authorization: Bearer sk-gateway-..." \
  -H "Content-Type: application/json" \
  -d '{
    "model": "llama3.2:latest",
    "messages": [{"role": "user", "content": "Hello"}],
    "stream": true
  }'
```

**Error responses**

| Code | Condition |
|---|---|
| `400` | `model` field missing for `/chat/completions` POST |
| `401` | Missing or invalid authentication |
| `403` | Owner has no permission for the backend, or endpoint is blocked |
| `429` | Rate limit exceeded |
| `502` | All backend URLs failed (connection error) |
| `503` | No backends configured |

---

## Proxy — V2 (Direct & Provider Routing)

### `ANY /direct/{backend_name}/{path}`
Route directly to a named backend. Bypasses model-based selection — **not** content
safety. When `ENABLE_GUARDRAILS=true` the PRE_CALL input scan runs here exactly as on
every other proxy route, and violative requests get `400 {"error": {"message":
"Guardrail violation: …"}}`. See [docs/GUARDRAIL_CONFORMANCE.md](GUARDRAIL_CONFORMANCE.md).

```bash
# List models from a specific Ollama backend
curl -X GET http://localhost:6130/direct/local-ollama/api/tags \
  -H "Authorization: Bearer sk-gateway-..."

# Chat via a specific backend
curl -X POST http://localhost:6130/direct/local-ollama/api/chat \
  -H "Authorization: Bearer sk-gateway-..." \
  -d '{"model": "llama3.2:latest", "messages": [...]}'
```

**Error responses** — same as V1 proxy, plus:

| Code | Condition |
|---|---|
| `404` | Backend name not found |

### `GET /provider/{provider}/api/tags`
Federated Ollama model list filtered by provider type (requires `ENABLE_MODEL_FEDERATION=true`).

### `GET /provider/{provider}/v1/models`
Federated OpenAI model list filtered by provider type (requires `ENABLE_MODEL_FEDERATION=true`).

### `ANY /provider/{provider}/{path}`
Route to the best available backend of the given provider type.

```bash
# OpenAI-compatible chat via any OpenAI backend
curl -X POST http://localhost:6130/provider/openai/v1/chat/completions \
  -H "Authorization: Bearer sk-gateway-..." \
  -d '{"model": "gpt-4o", "messages": [...]}'

# Ollama chat
curl -X POST http://localhost:6130/provider/ollama/api/chat \
  -H "Authorization: Bearer sk-gateway-..." \
  -d '{"model": "llama3.2:latest", "messages": [...]}'
```

**Valid provider values**: `ollama`, `vllm`, `llamacpp`, `ray-serve`, `sglang`, `tgi`, `triton`, `lmdeploy`, `nim`, `kserve`, `xinference`, `localai`, `openai`, `anthropic`, `google`, `groq`, `custom`

---

## Governance (v0.19.0)

### `GET /admin/audit/compliance-report?days=30`

Tenant compliance summary over the window (1–365 days): governance denials by code, budget events, and spend per owner. Manager role; intended for audit evidence export.

### `GET /admin/policy-profiles`

Lists per-tenant policy profiles. Each profile is owner-scoped and tri-state — unset fields inherit the global defaults:

```json
{
  "owner_id": "user:alice",
  "allowed_models": ["llama-3.1-8b", "gpt-4o"],
  "denied_models": ["gpt-4*"],
  "daily_budget_usd": 25.0
}
```

`denied_models` supports prefix wildcards (`gpt-4*`) and `*` deny-all; deny wins over allow. A model blocked by the profile is rejected with `403` and error code `model_not_allowed_by_policy_profile`.

### `PUT /admin/policy-profiles/{owner_id}`

Create or replace the profile for an owner (body as above). Admin role. Profile changes take effect within the policy cache TTL (seconds), no restart needed. `daily_budget_usd` is informational (surfaced to alerts), not spend-enforced.

### `DELETE /admin/policy-profiles/{owner_id}`

Removes the profile; the owner inherits global defaults again.

### `POST /admin/retention/run`

Runs the observability retention sweep immediately instead of waiting for the background loop (admin role). Deletes expired rows per the `RETENTION_DAYS_*` tiers (audit, traces, spend metrics; `0` = keep forever — audit logs are kept by default as compliance evidence). Response reports deleted counts.

### `POST /admin/backends/encrypt-keys`

One-time upgrade that rewrites plaintext `llmbackend.api_key` values as Fernet-encrypted (`enc:v1:`). Safe to re-run (already-encrypted rows are skipped). Requires `GATEWAY_SECRET_KEY` (or a fallback secret) to be stable, or previously encrypted values won't decrypt. Admin role.

### Budget soft warnings

When a key crosses 80% of `monthly_budget_usd`, subsequent responses carry an `X-Budget-Status` header and a `budget_warning` audit event is recorded once. Exceeding the budget returns `429` with error code `budget_exceeded`.

---
## Observability: Kubernetes clusters (v1.2.0)

Paths under `/admin/observability/k8s-clusters`.

Read-only tracking of inference workloads on Kubernetes. Listing needs the manager role; changes
need admin. Tokens are stored encrypted and returned masked; the CA certificate is never returned
(`has_ca_cert` instead).

| Method | Path | Body / result |
|---|---|---|
| `GET` | `/admin/observability/k8s-clusters` | `[{name, api_url, token (masked), has_ca_cert, verify_tls, namespaces, scrape_metrics, enabled, created_at, updated_at}]` |
| `POST` | `/admin/observability/k8s-clusters` | `{name, api_url ("https://…:6443" or "in-cluster"), token?, ca_cert?, verify_tls=true, namespaces=[], scrape_metrics=true, enabled=true}` → `201` |
| `PUT` | `/admin/observability/k8s-clusters/{name}` | any of the fields above; omitted or masked `token` keeps the stored one, `""` clears it |
| `POST` | `/admin/observability/k8s-clusters/{name}/test` | `{ok, status, message|error, warnings, latency_ms}` |
| `DELETE` | `/admin/observability/k8s-clusters/{name}` | `{deleted}`; nothing in the cluster is touched |

The live payload (`GET /admin/observability/live`, `/stream`) carries a `deployments` object:
`engines` (per model server: engine kind, status, Ray Serve `ray_apps`, linked k8s workload),
`containers` (Docker inference containers reported by GPU agents), `docker_errors`, and `clusters`
(per cluster: status, warnings, CRDs found, `workloads` with replicas, restarts, problems, pods and
engine `metrics`). See [OBSERVABILITY.md](OBSERVABILITY.md#inference-engines-docker-and-kubernetes-deployments).

---

## Observability: Fleet Control, Agent Waterfall & Port Access (v3.1.0–v3.3.0)

### `GET /admin/observability/fleet-control`
Unified AI Infrastructure Control Center snapshot (manager+ role; available in Community live mode without a Pro license gate). Merges GPU host inventory, process-to-model VRAM allocations, model server health/capacity metrics, Kubernetes workload replicas, active model quarantines, and per-backend circuit-breaker states.

**Response `200`**
- `generated_at` — UTC ISO 8601 timestamp
- `summary` — fleet-wide GPU/VRAM totals, `servers_total`, `servers_healthy`, `models_total`, `models_saturated`, `active_quarantines`, `open_circuits`, `total_tok_s`, `total_waiting`, `total_running`
- `gpu_hosts` — per-host GPU device metrics, temperature, power, XID errors, and headroom
- `process_allocations` — GPU PIDs attributed to models and servers
- `models` — per-model matrix including `servers`, `replicas`, `healthy_replicas`, `degraded_replicas`, `kv_cache_pct`, `waiting`, `running`, `queue_depth`, `ttft_p50_ms`, `ttft_p95_ms`, `tok_s`, `tps`, `rps`, `vram_allocated_mb`, `quarantined`, `k8s_ready_replicas`, `k8s_desired_replicas`, `estimated_max_concurrent_agents`, `headroom_pct`, and `capacity_status` (`optimal` | `constrained` | `saturated` | `degraded`)
- `servers` — per-server status, `circuit_state` (`closed` | `half_open` | `open`), `gpu_host`, queue depth, KV cache %, and `tok_s`
- `recommendations` — sorted operational findings (`kv_cache_saturated`, `high_queue_depth`, `consolidation_candidate`, `circuit_breaker_open`, `model_quarantined`, `gpu_xid_error`, `gpu_high_temperature`, `high_unattributed_gpu_load`)

### `GET /admin/observability/agent-runs/{run_id}/timeline`
Execution waterfall for an agent run (manager+ role; requires Pro/Enterprise observability license). `run_id` is truncated to 64 characters; returns `404` for unknown runs.

**Response `200`**
- `run` — parent `AgentRun` metadata (`run_id`, `agent`, `parent_agent`, `session_key`, `owner_id`, `status`, `requests`, `errors`, `tokens_in`, `tokens_out`, `cost_usd`, `first_ts`, `last_ts`, `handoffs`)
- `children` — child sub-agent runs linked by `parent_agent` and `session_key`, with `duration_ms`
- `timeline` — chronological spans (`seq`, `ts`, `offset_ms`, `dur_ms`, `pct_of_total`, `kind`, `agent`, `model`, `server`, `tool`, `status`, `ttft_ms`, `tokens_in`, `tokens_out`, `error`, `model_switched_from`)
- `events` — milestone markers (`model_switch`, `compaction`, `handoff`, `error`) ordered by `offset_ms`
- `summary` — aggregated `total_steps`, `total_duration_ms`, `llm_ms`, `mcp_ms`, `tool_ms`, `db_ms`, `other_ms`, `llm_calls`, `mcp_calls`, `tool_calls`, `model_switches`, `errors`, `tokens_in`, `tokens_out`, `cost_usd`, `models_used`

### `POST /v1/agents/steps`
Ingest a client-side or SDK-reported non-LLM/agent span (`tool`, `db`, `mcp`, `compact`, `handoff`, `cache`, `llm`) into Agent Intelligence. Requires API key authentication (`401` when unauthenticated; `422` when both `name` and `tool` are omitted).

Headers `x-llm-gateway-run-id`, `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, and `x-llm-gateway-session-id` (or legacy `x-deziss-*` equivalents) take precedence over matching body fields. When `run_id` is omitted, it is derived deterministically from `(owner_id, agent, session_id)` if `session_id` and `agent` are set, or generated as `step-<hex>`.

**Request** (`202 Accepted`)
```json
{
  "name": "search_kb",
  "kind": "tool",
  "duration_ms": 42.5,
  "status": "ok",
  "run_id": "run-123",
  "agent": "researcher",
  "session_id": "chat-42",
  "model": "llama-3.1-8b",
  "error": null
}
```
Also accepts `tool` as an alias for `name` and `dur_ms` as an alias for `duration_ms`.

**Response `202`**
```json
{ "accepted": true, "run_id": "run-123", "kind": "tool" }
```

### `GET /admin/observability/port-access`
Direct and reverse-proxy hits observed by GPU agents on model-serving ports, joined with the gateway's URL ledger (`?refresh=true` bypasses the `PORT_ACCESS_CACHE_TTL` report cache). Requires manager+ role.

The response includes:
- `hosts` — per-host watched ports, peer IPs, socket counts (`ESTABLISHED`, `TIME_WAIT`), and verdicts (`gateway`, `trusted_proxy`, `trusted_by_agent`, `local`, `unexplained`)
- `deployed_servers` — ports extracted from registered model servers and classified (`nginx_proxy` vs `direct`) with Docker/Kubernetes cross-checks
- `unattributed_gpu_load` — GPU workloads showing >= 80% utilization with zero in-flight gateway requests, `< 5` tok/s, and no URL ledger hits in the window
- `traces` — up to 200 recent direct port access and unattributed GPU load traces from `DirectPortTraceStore` (merged with Redis `gw:port_access:traces` across replicas)
- `totals` — aggregate counts including `hosts`, `hosts_reporting`, `ports_watched`, `ports_listening`, `hits`, `hits_unapproved`, `hits_unexplained`, `routed_requests`, `unattributed_gpu_load`, `direct_traces`, `by_verdict`, and `hits_cumulative`
- `allowlist`, `ledger`, `severity`, `explanation`, `cached`

### `GET /admin/observability/port-access/traces`
Return recently recorded direct port access and unattributed GPU load traces from `DirectPortTraceStore` (merged across replicas via Redis `gw:port_access:traces` when `REDIS_URL` is configured). Requires manager+ role.

| Query parameter | Type | Default | Description |
|---|---|---|---|
| `limit` | int | `100` | Maximum traces to return (`1`–`500`) |
| `host` | string | `null` | Filter by GPU host name (case-insensitive) |
| `unexplained_only` | bool | `false` | When `true`, return only unexplained / unattributed traces (`explained=false`) |

**Response `200`**
```json
{
  "traces": [
    {
      "trace_id": "a1b2c3d4e5f60718",
      "timestamp": "2026-12-24T12:00:00+00:00",
      "event_type": "direct_port_hit",
      "host": "gpu-node-1",
      "port": 8000,
      "server": "vllm-prod",
      "models": ["qwen3-30b-fp8"],
      "peer_ip": "10.7.10.99",
      "verdict": "unexplained",
      "explained": false,
      "severity": "high",
      "hits_delta": 4,
      "total_hits": 4,
      "active_connections": 2,
      "recent_time_wait": 1,
      "socket_states": ["ESTABLISHED", "TIME_WAIT"],
      "worker_pids": [],
      "detail": "10.7.10.99 -> gpu-node-1:8000 · +4 hits (total 4) · 2 ESTABLISHED · 1 TIME_WAIT · verdict=unexplained"
    }
  ],
  "total": 1
}
```

### `GET /admin/observability/agents/health`
Runtime diagnostics for the in-memory `AgentRecorder` queue, flush counters, drops, fallback-key grouping, and observability entitlement mode. Powers the **Trace pipeline** strip on **Observe › Traces**. Requires manager+ role.

**Response `200`**
```json
{
  "queue_depth": 0,
  "max_queue": 10000,
  "active_runs": 2,
  "steps_dropped": 0,
  "steps_flushed_total": 412,
  "flush_errors": 0,
  "last_flush_at": "2026-12-29T07:50:00+00:00",
  "last_flush_count": 5,
  "fallback_keys_enabled": false,
  "fallback_window_min": 60,
  "obs_mode": "full"
}
```
`obs_mode` is `"full"` (Pro/Enterprise `observability`), `"live"` (Community `observability_live`), or `"off"`.

### `GET /admin/observability/port-access/diagnostics`
Pipeline diagnostics explaining why port-access socket observations were recorded, deduplicated, or excluded during the last trace pass. Powers the **Direct trace diagnostics** panel under **Observe › Infrastructure › Port direct access traces**. Requires manager+ role.

**Response `200`**
```json
{
  "hosts_total": 2,
  "hosts_reporting": 2,
  "ports_watched": 6,
  "ports_listening": 4,
  "active_socket_peers": 8,
  "routed_connections": 7,
  "direct_candidates": 1,
  "excluded_trusted": 0,
  "excluded_self_egress": 3,
  "excluded_gpu_noise": 0,
  "cooldown_suppressed": 0,
  "unexplained_connections": 1,
  "recorded_traces": 4,
  "last_snapshot_at": "2026-12-29T07:50:00+00:00",
  "redis_replication": "configured"
}
```
`redis_replication` is `"configured"` when Redis mirroring is active, otherwise `"local-only"`.

### `POST /admin/observability/port-access/explain`
Map a raw API key (`{"key": "sk-gateway-..."}`) to its SHA-256 `key_hash` for correlating token entries in port-access reports (manager+ role). Keeps keys out of URLs and access logs (`GET /admin/observability/port-access/explain?key=...` is kept for compatibility and marked deprecated).

---

## Intelligent Model Optimizer (`/admin/optimizer`)

Routes in `src/llm_gateway/routers/optimizer.py` configure and dry-run `"auto"` / `"smart-route"` / `"auto-router"` multi-objective model selection ([ROUTING.md](ROUTING.md#auto-model-optimizer-v320)).

### `GET /admin/optimizer/policy`
Return the active global `OptimizerPolicy`, `effective_weights`, and built-in `presets` (`balanced`, `cost_first`, `latency_first`, `quality_first`). Requires manager+ role. Passing `?owner_id=<project_id>` resolves any per-project override for that owner (non-admins must own the project, else `403`) and includes `owner_id` and `global_policy`.

### `PUT /admin/optimizer/policy`
Validate, persist (`SystemSetting` key `OPTIMIZER_POLICY_JSON`), broadcast cache invalidation across replicas, and audit (`optimizer_policy_updated`) the optimizer policy. Requires **admin** role.

**Request** (partial update)
```json
{
  "enabled": true,
  "preset": "cost_first",
  "budget_ceiling_steering": true,
  "max_cost_per_request_usd": 0.05,
  "allowed_models": ["qwen3-30b-fp8", "gpt-4o-mini"],
  "excluded_models": [],
  "model_metadata": {
    "qwen3-30b-fp8": { "quality_tier": 4, "max_context_tokens": 32768, "supports_tools": true, "supports_vision": false }
  },
  "project_overrides": {
    "team:ml": { "preset": "quality_first" }
  }
}
```
Supplying `weights` (`{w_cost, w_latency, w_quality, w_capacity}`) or flat weight fields (`w_cost`, `w_latency`, `w_quality`, `w_capacity`) sets `preset` to `"custom"` unless a preset is specified explicitly (`422` when `preset="custom"` has no weights).

### `POST /admin/optimizer/simulate`
Dry-run candidate filtering and multi-objective ranking without dispatching an upstream LLM request. Requires manager+ role (non-admins are scoped to their owned projects when `owner_id` is provided).

**Request**
```json
{
  "messages": [{ "role": "user", "content": "Refactor this SQL query." }],
  "model": "auto",
  "tools": [],
  "max_tokens": 512,
  "owner_id": "team:ml",
  "preset": "balanced",
  "remaining_budget_usd": 2.5,
  "restrict_to_requested_model": false
}
```

**Response `200`**
Returns `selected` (`backend`, `model`, `total_score`, `scores`, `estimated_cost_usd`, `header` matching `X-Gateway-Optimizer`), `preset`, `weights`, `complexity_tier`, `estimated_prompt_tokens`, `requires_tools`, `requires_vision`, `remaining_budget_usd`, `reason`, `candidates`, and `excluded` (with `exclusion_reason`).

---

## SecOps Incident Correlation (`/admin/secops`)

Routes in `src/llm_gateway/routers/secops.py` expose correlated security incident timelines built by `SecOpsEngine` (`src/llm_gateway/services/secops_service.py`). Requires manager+ role.

### `GET /admin/secops/summary`
Return SecOps incident counts over a lookback window (`?hours=24`, range `1`–`8760`).

### `GET /admin/secops/incidents`
List correlated security incidents with optional filtering and pagination:

| Query parameter | Type | Default | Description |
|---|---|---|---|
| `status` | string | `null` | `open` \| `acknowledged` \| `resolved` \| `false_positive` |
| `severity` | string | `null` | `low` \| `medium` \| `high` \| `critical` |
| `category` | string | `null` | e.g. `OWASP-LLM01`, `OWASP-LLM06`, `OWASP-LLM08`, `GOV-POLICY`, `INFRA-ACCESS` |
| `owner_id` | string | `null` | Filter by tenant / owner ID |
| `limit` | int | `50` | `1`–`500` |
| `offset` | int | `0` | `>= 0` |

### `GET /admin/secops/incidents/{incident_id}`
Retrieve a single incident (`404` if not found), including its chronological `timeline` events, `categories`, `correlation_key`, `notes`, and acknowledgment/resolution metadata.

### `PATCH /admin/secops/incidents/{incident_id}`
Transition an incident's status (`open` | `acknowledged` | `resolved` | `false_positive`) and optionally attach a `note` (max 2000 chars). Enforces double-submit `X-CSRF-Token` for cookie-authenticated callers and records a `security_incident` audit log entry.

---

## Conman Fleet & Kubernetes Controls (`/admin/conman`)

Optional integration with `deziss/conman` (`src/llm_gateway/routers/conman.py` and `src/llm_gateway/services/conman_client.py`), surfaced in the UI under **System › Conman** (`/conman`). Inert when `CONMAN_URL` is unset. Mutating endpoints require **admin** role, CSRF token when using cookies, and write audit records (`conman.*`). Read endpoints require **manager+** role.

| Method & path | Auth | Purpose |
|---|---|---|
| `GET /admin/conman/config` | manager+ | Effective DB/env configuration (`configured`, `url`, `has_api_key`, `has_master_key`, `timeout_s`, `auto_remediate_enabled`, `remediate_cooldown_s`, `source`); secrets are never returned |
| `PUT /admin/conman/config` | admin | Persist runtime config (`url`, `api_key`, `master_key`, `timeout_s` `0.1`–`60.0`, `auto_remediate_enabled`, `remediate_cooldown_s` `60`–`86400`, or `clear: true`); validates `url` against cloud-metadata/SSRF rules and Fernet-encrypts keys |
| `POST /admin/conman/test` | admin | Probe Conman `GET /api/v1/health` using effective config |
| `GET /admin/conman/status` | manager+ | Returns `{configured, reachable, health}` |
| `GET /admin/conman/fleet` | manager+ | Returns `{configured, agents, scopes, replica_groups}` |
| `GET /admin/conman/links` | manager+ | Cross-links gateway model servers and GPU hosts with Conman agents, containers, and Kubernetes scopes (`{configured, links}`) |
| `GET /admin/conman/stacks?agent_id=` | manager+ | List Compose/runtime stacks (`{configured, supported, stacks}`); degrades cleanly when upstream Conman lacks `/stacks` |
| `POST /admin/conman/agents/{agent_id}/stacks/{stack_name}/{action}` | admin | Execute stack lifecycle `action` (`up`, `start`, `stop`, `restart`, `down`) |
| `GET /admin/conman/agents/{agent_id}/containers` | manager+ | List containers reported by a Conman agent |
| `GET /admin/conman/agents/{agent_id}/containers/{container_id}/logs?tail=200&since=` | manager+ | Tail bounded container stdout/stderr (`tail` `1`–`2000`) with Conman keys/tokens scrubbed |
| `GET /admin/conman/agents/{agent_id}/containers/{container_id}/inspect` | manager+ | Runtime inspection details for a container |
| `POST /admin/conman/agents/{agent_id}/containers/{container_id}/{action}` | admin | Execute container `action` (`start`, `stop`, `restart`) |
| `GET /admin/conman/scopes/detail?key=` | manager+ | Full Kubernetes scope and workload details |
| `GET /admin/conman/scopes/logs?key=&pod=&tail=200&container=` | manager+ | Tail bounded Kubernetes pod logs (`tail` `1`–`2000`) with secret scrubbing |
| `GET /admin/conman/scopes/kubectl-hints?key=&pod=&workload=` | manager+ | Fetch `kubectl` diagnostic hints for a scope/pod/workload |
| `POST /admin/conman/scopes/workloads/{action}` | admin | Run Kubernetes workload `action` (`scale`, `restart`, `delete_pod`); body `{key, workload, replicas?}` (`replicas` `0`–`100` for `scale`) |
| `POST /admin/conman/swarm/clusters/{cluster_id}/services/{service_id}/scale` | admin | Scale a Docker Swarm service; body `{"replicas": 0..100}` |
| `POST /admin/conman/remediate` | admin | Cooldown-guarded restart for a failing inference container or Kubernetes workload; body `{target_key, agent_id?, container_id?, scope_key?, workload?, reason?}` |


## Guardrails, prompt validation & key rotation (v0.20.0)

### `POST /admin/keys/{prefix}/rotate`

Rotates an API key with zero downtime (writer role; key owners may rotate their own keys). Mints a replacement that inherits owner, scopes, quotas and rotation policy and returns it **once** in the response. The old key remains valid for `grace_days` (body `{"grace_days": 7}`, optional, 0–90; defaults to the key's `rotation_grace_days`, else 7 days), then expires and is marked rotated. Rotating a revoked key returns `400`; rotating an already-rotated prefix returns `400`; unknown prefix returns `404`. Audited as `api_key_rotated`; a `key_rotated` webhook fires when `WEBHOOK_URL` is configured. Keys with `rotate_interval_days` set are swept by a background job and owners are notified (`key_rotation_due`) once per day per key while the key stays unrotated.

### Semantic prompt validation

Runtime settings (Admin UI or `PATCH /admin/settings/{key}`): `PROMPT_VALIDATION_ENABLED` (default `false`), `PROMPT_VALIDATION_MODE` (`denylist` | `allowlist` | `both`), `PROMPT_VALIDATION_THRESHOLD` (default `0.60`), `PROMPT_VALIDATION_ACTION` (`flag` = audit + proceed, `block` = `400` with detail `Semantic prompt validation: …` before any upstream call). The gate embeds each request prompt with the same sparse n-gram embedding as the semantic cache and compares against active exemplars; it fails open on internal errors.

#### `GET /admin/prompt-exemplars`

Lists exemplars (optionally `?kind=bad|good`): `{ "exemplars": [{ "id", "kind", "text", "label", "source", "is_active", "created_at" }] }`.

#### `POST /admin/prompt-exemplars`

Admin role. Body: `{"kind": "bad"|"good", "text": "…", "label": "jailbreak-1", "source": "manual"}`. `text` must be ≥ 8 characters. exemplar changes take effect within the 60-second exemplar cache (invalidated immediately by admin CRUD in the same process).

#### `DELETE /admin/prompt-exemplars/{exemplar_id}`

Admin role. Hard-deletes the exemplar; `404` when unknown.

#### `POST /admin/prompt-exemplars/validate`

Admin role. Dry-run scorer (no request is sent upstream). Body: `{"prompt": "…", "threshold": 0.6, "mode": "denylist"}`. Returns `{"ok", "max_bad": {"similarity", "label"}|null, "max_good": …|null, "threshold", "mode", "reason", "exemplar_count"}` — use it to tune the threshold before enabling the gate.

### Output guardrails & response PII masking

- `GUARDRAIL_OUTPUT_ENABLED` (default: follows `ENABLE_GUARDRAILS`) scans assistant output on both proxy planes. `GUARDRAIL_OUTPUT_ACTION=block` replaces violative content with the notice `[RESPONSE REDACTED BY GATEWAY GUARDRAIL: sensitive content detected]` — streamed as a replacement delta stream for SSE, or as a replacement JSON body; `warn` audits (`guardrail_violation`, where `stream_output` / `messages_output`) and forwards unchanged. Traces carry `llm.guardrail_output_block`.
- `GUARDRAIL_OUTPUT_PII_MASKING` (default: follows `ENABLE_PII_MASKING`) masks PII in model responses. Streaming deltas are masked field-by-field through an incremental scrubber with a carry window, so a secret split across chunks is still redacted; non-stream bodies are masked atomically. `PII_MASK_CATEGORIES` optionally restricts categories (`financial,identity,contact,credentials`). Audited as `pii_response_masked`; spans carry `llm.pii_response_masked`. The cache and captures only ever see masked text.
- `PII_PATTERNS` (SystemSetting, JSON) extends or overrides built-in regexes: `{"employee_id": {"pattern": "\\bEMP-\\d{6}\\b", "label": "EMPLOYEE_ID", "category": "identity"}, "phone_us": {"enabled": false}}`. Both request- and response-side masking load it live.

---

## Reports (v2.1.0)

Paths under `/admin/reports`. Both endpoints need the manager or admin role (`403` otherwise).

`GET /admin/dashboard`-style aggregates for an arbitrary window, joined with the GPU / node
rollups: one payload feeds **Observe › Reports** (`/reports`), and the same payload is rendered
into a PDF, optionally narrated by one of the gateway's own models. Everything is read from the
stored rollups (`model_telemetry_rollups`, `gpu_metrics_1m/1h`, `node_metrics_1m/1h`,
`spend_records`, `model_server`); nothing is scraped at request time.

### `GET /admin/reports/data`

Query parameters:

| Parameter | Values | Notes |
|---|---|---|
| `range` | `1h`, `24h`, `7d`, `30d`, `custom` | default `24h`; an unknown value falls back to `24h` |
| `start` | `YYYY-MM-DD` or `YYYY-MM-DDTHH:MM[:SS]` | only with `range=custom`; **naive UTC** (a trailing `Z` is stripped, a space separator is accepted). Reports › Custom in the UI takes your local clock and converts it to UTC before sending |
| `end` | same formats | date-only `end` means end-of-day; a future `end` is clamped to now |

A custom window must span at least 60 seconds and at most 366 days; anything else returns `400`
with a readable `detail`. Hardware rollups are picked from the span like the Observability charts:
spans up to 6 h read the 1-minute tables, longer ones the 1-hour tables.

**Response `200`**
```json
{
  "summary": {
    "range": "24h", "generated_at": "2026-12-08T06:00:00",
    "requests": 41230, "errors": 12, "error_rate": 0.0003,
    "total_tokens": 91234567, "prompt_tokens": 80000000, "completion_tokens": 11234567,
    "cost_usd": 12.34, "avg_ttft_ms": 231.4, "avg_duration_ms": 4210.7,
    "servers": 3, "models": 7,
    "gpu_util_avg_pct": 62.1,
    "gpu_mem_used": { "mib": 61234.0, "gib": 59.8, "label": "59.80 GiB" },
    "gpu_mem_total": { "mib": 196608.0, "gib": 192.0, "label": "192.00 GiB" },
    "node_mem_used": { "mib": null, "gib": null, "label": "—" },
    "node_mem_total": { "mib": null, "gib": null, "label": "—" },
    "node_cpu_avg_pct": 18.4
  },
  "period_start": "2026-12-07T06:00:00",
  "period_end": "2026-12-08T06:00:00",
  "servers": [], "models": [], "gpus": [], "nodes": [],
  "generators": [{ "server": "vllm-prod", "model": "qwen3-30b-fp8" }]
}
```

- `servers[]` — per server: `server`, `server_type`, `requests`, `errors`, `error_rate`,
  `total_tokens`, `cost_usd`, `avg_ttft_ms`, `avg_duration_ms`, `gpu_util_avg_pct`, and
  `gpu_mem_used` / `gpu_mem_total` / `node_mem_used` / `node_mem_total` memory objects.
- `models[]` — one row per `(server, model)`: `requests`, `errors`, `error_rate`, prompt /
  completion / total `tokens`, `cost_usd`, `avg_ttft_ms`, `p90_ttft_ms` (weighted approximation),
  `avg_duration_ms`, `decode_tps`.
- `gpus[]` — per `(host, gpu_index)`: `util_avg_pct`, `util_max_pct`, `mem_used`, `mem_total`,
  `mem_pct_avg`, `temp_avg_c`, `power_avg_w`, `uuid`.
- `nodes[]` — per host: `cpu_avg_pct`, `mem_pct_avg`, `disk_pct_avg`, `load_1m_avg`, plus
  `mem_used` / `mem_total` memory objects.
- `generators[]` — every `(server, model)` pair the gateway could narrate a report with (up to
  200). Pass one to `POST /admin/reports/pdf`.

Memory cells are always `{mib, gib, label}` (`label` is `x.xx GiB` at ≥1024 MiB, otherwise
`NNN MiB`), so the UI can switch units client-side. Node memory **totals** are intentionally
`null` — the node rollups store percentages only. Unknown values are `null` / `—`, never `0`.

Cost is the exact `spend_records` sum per model over the window, apportioned across a model's
`(server, model)` rows by their token share (exact when a model runs on one server). With no spend
rows for a model the cost is `null`, not `0`. Rates and averages are sample-weighted.
Tables are truncated to 400 rows each. Responses carry `ETag` and
`Cache-Control: private, max-age=10, stale-while-revalidate=45`, and a matching `If-None-Match`
returns `304`. If a rollup table does not exist yet, its section is empty (logged server-side as
a hint to run migrations) rather than failing.

### `POST /admin/reports/pdf`

**Request**
```json
{
  "range": "custom",
  "start": "2026-12-01T00:00",
  "end": "2026-12-08",
  "generator": { "server": "vllm-prod", "model": "qwen3-30b-fp8" },
  "title": "Week 49 operations"
}
```

`start` / `end` are used only when `range` is `custom` (same rules as above). `generator` may be
`null` (or omitted) for a tables-only PDF; a pair that is not in `generators[]` returns `400` with
the configured pairs listed. `title` becomes the PDF heading and the file name.

**Response `200`**
```json
{
  "filename": "week-49-operations-custom.pdf",
  "bytes": "<base64…>",
  "content_type": "application/pdf",
  "generated_by": "vllm-prod/qwen3-30b-fp8",
  "mode": "llm"
}
```

`mode` is `"llm"` when the narrative was written by the chosen model and `"table"` otherwise, with
`generated_by: null` in that case. The narrative comes from `POST {server.base_url}/v1/chat/completions`
using that server's stored key, capped at 500 tokens and prompted to use only the metrics supplied
(no invented numbers, no markdown). **Any** narrative failure — unknown or down backend, non-`200`,
45 s timeout, empty reply — degrades to a tables-only PDF and never a `500`.

The writer (`services/report_pdf.py`) has no third-party dependency: it emits A4 pages with
base-14 Helvetica, wrapped narrative text, fixed-column tables and automatic page breaks.

---

## MCP OAuth (2.6.0)

The gateway is an OAuth 2.1 authorization and resource server for MCP clients. All of these
answer `404` unless `MCP_PUBLIC_URL` is an https origin (or http on loopback). Details and
client setup: [MCP.md](MCP.md#oauth-for-mcp-clients).

| Method and path | Auth | Purpose |
|---|---|---|
| `GET /.well-known/oauth-protected-resource`, `.../mcp`, `.../mcp/{slug}` | none | RFC 9728 metadata for `/mcp` or one server |
| `GET /.well-known/oauth-authorization-server` | none | RFC 8414 metadata |
| `GET /oauth/authorize` | none (redirects to the consent page) | `response_type=code`, `client_id`, `redirect_uri`, `code_challenge` + `code_challenge_method=S256`, `state`, `resource`, `scope=mcp:tools` |
| `GET /auth/mcp/consent?rid=` | login cookie | Request details; sets the `__Host-mcp_consent` binding cookie |
| `POST /auth/mcp/consent` | login cookie + `X-CSRF-Token` + binding cookie | `{rid, decision: "approve"\|"deny", owner_id}` returns `{redirect_to}` |
| `POST /oauth/token` | client (`none`, `client_secret_basic`, `client_secret_post`) | Form-encoded `authorization_code` (with `code_verifier`, `redirect_uri`), `refresh_token`, or `urn:ietf:params:oauth:grant-type:jwt-bearer` with `assertion=<ID-JAG>` (only with `MCP_TRUSTED_ISSUERS`; no refresh token issued); `Cache-Control: no-store` |
| `POST /oauth/revoke` | client | RFC 7009; revokes the connection the token belongs to; always `200` |
| `GET /oauth/jwks.json` | none | ES256 public keys |
| `POST /oauth/register` | none, rate limited | RFC 7591, only with `MCP_OAUTH_DCR_ENABLED=true`; the client cannot authorize until trusted (`MCP_OAUTH_DCR_REQUIRE_APPROVAL`) |
| `GET /oauth/client-metadata.json` | none | The gateway's own client metadata document toward upstream authorization servers |
| `POST /auth/mcp/upstream/{slug}/connect` | login cookie + `X-CSRF-Token` | Start connecting the user's account on an `oauth_user` server; returns `{authorize_url}` |
| `GET /auth/mcp/upstream/callback` | login cookie (same user that started) | Upstream redirect target: checks `state` and `iss`, stores the tokens encrypted, redirects to `/connected-apps?upstream=<slug>&status=connected\|error&reason=` |
| `GET /admin/mcp/me/upstream-accounts` | login cookie | The user's `oauth_user` servers: `{slug, name, available, connected, connected_at, issuer, scopes, expires_at, refreshable}` |
| `DELETE /admin/mcp/me/upstream-accounts/{slug}` | login cookie + `X-CSRF-Token` | Disconnect (deletes the stored tokens); `204`, `404` when not connected |

Token response: `{"access_token", "token_type": "Bearer", "expires_in": 600, "refresh_token", "scope": "mcp:tools"}`.
Errors follow RFC 6749 (`invalid_request`, `invalid_client` (401), `invalid_grant`,
`invalid_target`, `invalid_scope`, `unsupported_grant_type`).

`/mcp` without valid credentials: `401` with
`WWW-Authenticate: Bearer resource_metadata="<MCP_PUBLIC_URL>/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"`
(`, error="invalid_token"` when a token was presented); a token without `mcp:tools` gets
`403` with `error="insufficient_scope"`.

`oauth_user` servers the caller has not connected are left out of `tools/list` and named in
`result._meta["io.llm-secure-gateway/unconnectedServers"]` (`[{server, name, connectUrl}]`).
`tools/call` to one returns `{"isError": true}` with the connect link. When the client declared
`capabilities.elicitation.url` the answer depends on its protocol era: a 2026-07-28 client gets
an `InputRequiredResult` (`resultType: "input_required"`, `inputRequests.connect_<slug>` =
`{method: "elicitation/create", params: {mode: "url", url, message}}`); a 2025-11-25 client gets
JSON-RPC error `-32042` with `data.elicitations[0] = {mode: "url", url, elicitationId, message}`.
`-32042` is retired in 2026-07-28 and is never sent to modern-era clients.

Admin routes (`/admin/mcp-clients`, `/admin/mcp-grants`, `/admin/mcp/me/connections`) are
listed in [MCP.md](MCP.md#admin-api).

---

## Error Response Format

All errors return JSON:

```json
{ "detail": "Human-readable error message" }
```

| Code | Meaning |
|---|---|
| `400` | Bad request (missing required field) |
| `401` | Missing or invalid authentication |
| `403` | Forbidden — permission check failed or endpoint blocked |
| `404` | Resource not found |
| `409` | Conflict (e.g. owner ID already exists) |
| `422` | Validation error (Pydantic) |
| `429` | Rate limit exceeded |
| `500` | Internal server error |
| `502` | All backend URLs failed |
| `503` | No backends configured |

---

## Rate Limiting

Rate limits are enforced per API key **and** per project using an atomic Lua sliding-window
counter in Redis when `REDIS_URL` is set (preventing `2×` bursts across minute boundaries) or
an in-process token bucket (`LocalRateLimiter`) without Redis, a 60-second sliding window (TPM)
and an in-flight counter (concurrency).

Each limit resolves in three tiers:

1. **API key** — `rate_limit_rpm`, `rate_limit_tpm`, `max_concurrency` on the key.
2. **Project** — the same three fields on the project (Owner). These are shared: they
   count every request made with every key in the project, so a project cannot exceed
   them by spreading load across keys.
3. **Gateway default** — the `DEFAULT_RATE_LIMIT_RPM`, `DEFAULT_RATE_LIMIT_TPM` and
   `DEFAULT_MAX_CONCURRENCY` system settings (Settings › Access, or
   `PATCH /admin/settings/{key}`; env fallbacks of the same name, RPM defaults to 60).

A value of `null` inherits the next tier; `0` means unlimited for that tier. So a key can
be tightened below its project but cannot exceed it, and clearing a project's limit hands
it back to the gateway default.

Exceeded requests return `429` with `Retry-After` and `{"detail": "API key rate limit exceeded"}`
or `{"detail": "Project rate limit exceeded"}`, depending on which tier refused.

Configure per key at creation time (omit a field to inherit, `0` to disable it):
```json
{ "owner": "user:alice", "scopes": ["chat"], "rate_limit_rpm": 120, "max_concurrency": 8 }
```

and per project:
```json
{ "rate_limit_rpm": 3000, "rate_limit_tpm": 4000000, "max_concurrency": 40 }
```

With `REDIS_URL` set, all counters are shared across replicas. Without it they are
per-replica, and the gateway logs a warning when `GATEWAY_REPLICAS > 1`.

Non-GET methods on `/v1/models` and `/provider/{provider}/v1/models` return `405 Method Not Allowed`
with `Allow: GET` rather than routing into backend inference permissions.

### Redis Context Manager, Context 2.0 Hierarchy & Tool-Name Guard (2.10.0–3.4.5)

- **Context 2.0 5-tier policy inheritance (`context/settings.py`, Alembic `037_context_2_hierarchy`)**:
  - Policies resolve in ascending priority: **Global → Project → API Key → User → Agent**.
  - Backing storage: global `SystemSetting` values, `owner.context_config` (Project), API key `context_config` (API Key), `user.context_config` (User), and `agent_context_profile` (Agent, unique on `(owner_id, user_id, agent_name)`).
  - **Non-global `mode="off"` means inherit**: at Project, API Key, User, and Agent layers, `mode: "off"` falls through to the next lower-priority layer rather than disabling context management globally (`allow_mode_off=False`). Only the Global layer may turn context management off outright.
  - Overridable keys (`OVERRIDE_KEYS`): `mode` (`off`, `observe`, `clear_tools`, `compact`, `hybrid`), `isolate_agents`, `blob_min_bytes`, `keep_recent_tool_pairs`, `keep_recent_turns`, `bg_summary_pct`, `compact_trigger_pct`, `target_pct`, `summary_model`, `embedding_model`, `tokenize_enabled`. Passing `null` or `""` clears an override back to inherit.
  - `resolve_context_policy()` / `resolve_effective_context_config()` return `{global, project, api_key, key, user, agent, effective, sources, inheritance}` showing the winning tier per field and per-layer inheritance state (`active` | `inherit` | `off`).
- **Admin endpoints (`/admin/context/*`)**:
  - `GET /admin/context/metrics` — live & cumulative RCM metrics (including `avg_prefix_cache_hit_ratio`).
  - `GET /admin/context/settings`, `PUT /admin/context/settings` (admin) — inspect or tune runtime RCM thresholds, `CONTEXT_SUMMARY_MODEL`, and `CONTEXT_MEMORY_MODE`.
  - `GET /admin/context/overrides`, `GET/PUT /admin/context/projects/{owner_id}/config`, `GET/PUT /admin/context/keys/{prefix}/config` — inspect and manage per-project and per-key overrides.
  - `GET /admin/context/sessions`, `GET /admin/context/sessions/{session_id}`, `POST /admin/context/sessions/{session_id}/compact`, `POST /admin/context/sessions/{session_id}/retrieve`, `DELETE /admin/context/sessions/{session_id}` (manager+, scoped to owned projects; admin sees all).
  - `DELETE /admin/context/tenants/{owner_id}` (admin-only) — GDPR purge deleting all Redis keys and PostgreSQL rows (`context_events`, `context_blobs`, `context_sessions`) for that owner.
- **Admin UI chrome updates**:
  - Top bar and `/guides` use a **single-click theme toggle** button cycling `light` → `dark` → `system`.
  - Mobile/tablet (`< lg`) navigation hides the redundant top-bar **Docs** and **Help** buttons and the sidebar **Resources** group (`hidden lg:inline-flex` / `hidden lg:block`).
- **Response headers**: `X-Gateway-Tool-Guard` reports auto-aliased or invalid hallucinated tool-call names (JSON & SSE); `X-Gateway-Empty-Retry: truncated-reasoning` marks thinking-model responses that exhausted `max_tokens` (`finish_reason="length"`) inside reasoning and passed through without replay.

### Notes added in 2.9.0

- Project-level limits: `POST/PATCH /admin/projects[/{id}]` accept `rate_limit_rpm`,
  `rate_limit_tpm` and `max_concurrency` (also on `GET /admin/projects`, which now returns
  them). Changing any of them needs an admin or manager; a project owner gets `403`.
- `DEFAULT_RATE_LIMIT_RPM`, `DEFAULT_RATE_LIMIT_TPM` and `DEFAULT_MAX_CONCURRENCY` are new
  admin settings (`GET /admin/settings`, `PATCH /admin/settings/{key}`) with env fallbacks of
  the same names. A non-integer, negative or oversized value is rejected with `422`.
- `PATCH /admin/keys/{prefix}`: sending `null` now *clears* a key's limit so it inherits its
  project. Previously a key always carried its own `rate_limit_rpm` (60 by default).
- Keys created without `rate_limit_rpm` inherit instead of getting `60`. Pass `60` explicitly
  to pin it. Existing keys are untouched: their stored value still applies.
- The `429` body now names the tier that refused: `API key rate limit exceeded` or
  `Project rate limit exceeded`.

---

## CSRF Protection

Browser-based requests to `/admin/*` and `/auth/*` are protected by double-submit cookie CSRF. The gateway sets a `csrf_token` cookie on GET requests.

For state-changing requests (POST, PUT, PATCH, DELETE), include the token:

```
X-CSRF-Token: <value of csrf_token cookie>
```

API key and Bearer token authenticated requests are exempt from CSRF validation.

## Notes added in 2.2.0

- `PATCH /admin/keys/{prefix}`: changing `monthly_budget_usd`, `rate_limit_rpm`, `rate_limit_tpm` or `max_concurrency` requires an admin or manager; a key's owner gets `403`. Resending unchanged values is allowed.
- `PATCH /admin/projects/{id}` (alias `/admin/owners/{id}`): the same rule applies to `max_keys`, `monthly_budget_usd`, `block_endpoints` and `is_active`.
- `POST /admin/observability/port-access/explain` with `{"key": "<api key>"}` returns `{"key_hash": ...}` (manager+). The `GET ...?key=` form still works but is deprecated, because the key ends up in URLs and access logs.

## Notes added in 2.2.2

- `POST /admin/servers/{name}/sync-models` lists models with `GET /v1/models` for every non-Ollama type (Ray Serve, SGLang, TGI, NIM, …). When the base URL is an endpoint with no model list (`404`/`405`, e.g. a Ray Serve app at `/tts`) it returns `200 {"synced": false, "skipped": true, "count", "models", "reason"}` and keeps the configured models. Other failures return `502` naming the URL and HTTP status.
- Ray Serve servers with no `/v1/models` fall back to `GET <origin>/-/routes`; the application names become the model list (only the matching route's app when the base URL has a path).
- `GET /admin/servers/{name}/health` also probes the base URL itself and, for a base URL with a path, the server root (`/-/healthz`, `/health`, `/`), all in parallel within 6 s.

## Notes added in 2.2.1

### Client-agent profiles

- `GET /admin/client-profiles` (manager+): `{clients: [{id, label, recommended}], thinking_modes, concise_instruction, profiles: {<client>: profile}}`.
- `PUT /admin/client-profiles` (admin): body `{profiles: {<client>: profile}}`; returns the effective profiles. Stored as the `CLIENT_PROFILES` setting.
- `GET /admin/projects/{id}/client-profiles` (manager+): `{overrides, global, effective}`.
- `PUT /admin/projects/{id}/client-profiles` (admin, projects feature): body `{profiles: {<client>: profile}}` with only the overridden clients; `{}` clears them.
- A profile: `{enabled, thinking: passthrough|reasoning_field|strip, stream_usage, drop_params: [..], concise, max_output_tokens|null}`. `model`, `messages`, `stream`, `prompt`, `input` and `system` cannot be dropped (`422`).
- Clients are detected from the User-Agent; a client can name itself with the `x-llm-gateway-client` header (e.g. `codex`).

### Media bridges and text-only recovery

Stored settings (`PATCH /admin/settings/{key}`), all off by default:

| Key | Values |
|---|---|
| `VISION_BRIDGE_ENABLED`, `STT_BRIDGE_ENABLED`, `TTS_BRIDGE_ENABLED` | `true` / `false` |
| `VISION_BRIDGE_MODEL`, `STT_BRIDGE_MODEL`, `TTS_BRIDGE_MODEL` | a routed model name |
| `VISION_BRIDGE_MODE`, `STT_BRIDGE_MODE`, `TTS_BRIDGE_MODE` | `text_only` (default) / `always` (other values: `422`) |
| `VISION_BRIDGE_PROMPT` | extra instruction for the vision model |
| `STT_BRIDGE_LANGUAGE` | ISO-639-1 hint, empty = detect |
| `TTS_BRIDGE_VOICE` | default voice (`alloy`) |

Response headers on bridged or recovered requests: `X-Gateway-Images-Described`, `X-Gateway-Images-Removed`, `X-Gateway-Audio-Transcribed`, `X-Gateway-Audio-Removed`, `X-Gateway-Audio-Synthesized` (value: the speech model). TTS output follows OpenAI's audio shape: `choices[0].message.audio = {id, data, transcript, expires_at}`; for `stream: true`, one chunk with `delta.audio` before `[DONE]`.
