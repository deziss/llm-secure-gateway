# MCP gateway

Fronts [Model Context Protocol](https://modelcontextprotocol.io) servers behind one gateway endpoint. Lists tools across permitted servers, enforces per-key/per-project rules, pins tool definitions, and injects upstream credentials the client never sees.

Status: **2.12.0+** (M1–M5, `stdio` & HTTP+`sse` bridges; 2.14.0 adds `GET` SSE streaming, `subscriptions/listen`, and aggregated `prompts/*` + `resources/*` on `/mcp`). In-repo conformance runs in CI; `@modelcontextprotocol/inspector` is manual. Plan limits: Community = **2** enabled servers, Pro/Enterprise = **unlimited** (downgrade keeps oldest 2 active; nothing deleted).

## Endpoints & protocol

| Endpoint | Behavior |
|---|---|
| `POST /mcp` | All active servers. Tools `<server>__<tool>`, prompts `<server>__<prompt>`, resources `gw+mcp://<server>/<uri>`. |
| `POST /mcp/<server>` | Single server, original names. Also forwards `MCP_PASSTHROUGH_METHODS` (`resources/*`, `prompts/*`, `completion/complete`). |
| `GET /mcp`, `GET /mcp/<server>` | `text/event-stream` (`Accept: text/event-stream`) for list-change & `subscriptions/listen` notifications (`405` otherwise). Capped per caller/pod; no replay on reconnect. |
| `DELETE /mcp`, `DELETE /mcp/<server>` | `204` (stateless). |

Admin UI: **`/mcp-servers`** (never `/mcp`). `POST` responses are single JSON objects.

**Dual-era server & upstream client** (tries modern first, falls back to `initialize` + session on non-modern 4xx):
- **2026-07-28 (modern, stateless):** Requires `MCP-Protocol-Version`, `Mcp-Method`, and (for `tools/call`) `Mcp-Name` mirrored from `params._meta`. Missing/mismatch → `400` / `-32020`; unknown version → `400` / `-32022` (lists supported); unknown method → `404` / `-32601`. `server/discover` answered by gateway. `Mcp-Param-*` headers (`x-mcp-header`) checked against args.
- **2025-03-26 / 2025-06-18 / 2025-11-25 (legacy):** `initialize` returns an HMAC-signed `Mcp-Session-Id` bound to the caller's API key (stateless across replicas). Missing → `400`; expired/foreign → `404`.

## Auth & CORS

- Accepts gateway API key (`x-api-key` or `Authorization: Bearer`) or gateway-issued MCP OAuth access token (`/mcp` paths only). Admin login cookie is ignored (CSRF covers `/admin` only).
- Requires scope `mcp:tools` (or `mcp:*` / `*`); `llm:*` alone → `403`.
- Unauthenticated `/mcp` → `401` with `WWW-Authenticate: Bearer resource_metadata="<MCP_PUBLIC_URL>/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"` (+ `error="invalid_token"` on bad token), or `Bearer realm="mcp"` when OAuth is off.
- Browser `Origin` must match the gateway origin or `MCP_CORS_ORIGINS` (`403` otherwise).

## Registering servers & SSRF guard

Configure at **MCP servers > Add server**:
- **Slug**: 1–32 chars (`[a-z0-9-]`, single hyphens); prefixes tools and `/mcp/<slug>`.
- **Transport**: `streamable_http` (default), legacy `sse` (2024-11-05 two-channel, strict same-origin `endpoint` validation), or `stdio` (off by default behind `MCP_ALLOW_STDIO_UPSTREAMS=true` + `MCP_STDIO_ALLOWED_COMMANDS`; `create_subprocess_exec`, sanitized env, encrypted `stdio_env`).
- **URL**: `https` only (unless private); defaults to `stdio://<slug>` for `stdio`.
- **Auth**: None, Static header, or [Upstream OAuth](#upstream-oauth). Secrets encrypted with `GATEWAY_SECRET_KEY` (fallback `ENCRYPTION_KEY`), shown masked. Client token is never forwarded.
- **Unmatched tools**: *Deny* (default) or *Allow*.
- **Private network**: allows loopback, RFC 1918, CGNAT, IPv6 ULA, and plain `http` when `MCP_ALLOW_PRIVATE_UPSTREAMS=true`.

**SSRF guard (every upstream call & CIMD fetch):** resolves host, checks **all** IPs, pins connection to vetted IP while keeping `Host` header and TLS SNI (blocks DNS rebinding). Always blocked regardless of flags: `0.0.0.0/8`, link-local (`169.254.0.0/16`, `fe80::/10`, metadata `169.254.169.254` / `fd00:ec2::254`), multicast, reserved, and IPv4-embedded IPv6 (IPv4-mapped, 6to4, NAT64, Teredo). No redirects; response size capped (4 MiB default) and timed out.

## Upstream OAuth

Discovery: uses configured **Authorization server** issuer, or probes upstream `401` `resource_metadata` (RFC 9728, fallback `/.well-known/oauth-protected-resource`), then fetches AS metadata (RFC 8414 / OIDC). `issuer` must match exactly and protected-resource metadata must name the upstream. Manual **token endpoint** (and **authorization endpoint** for `oauth_user`) skips discovery for air-gapped setups. RFC 8707 `resource` = upstream canonical URL.

| Mode | Upstream credential | Behavior |
|---|---|---|
| `client_credentials` | Shared gateway token | HTTP Basic secret. Cached until 60s before expiry (single-flight); retries once on `401`. |
| `oauth_user` | Per-user token | User connects via **Connected apps > Upstream accounts** (`POST /auth/mcp/upstream/<server>/connect`, CSRF-protected). Never initiated by MCP clients. |
| `token_exchange` | RFC 8693 exchanged token | Requires `MCP_PUBLIC_URL`. Signs 2-min ES256 assertion (`iss`=`MCP_PUBLIC_URL`, `sub`=user id, `email`, `aud`=AS issuer) verifiable at `/oauth/jwks.json`. Cached per user. |

**`oauth_user` invariants:**
- Client identity: *Automatic* prefers pre-registered client ID, else gateway CIMD at `<MCP_PUBLIC_URL>/oauth/client-metadata.json` (redirect `<MCP_PUBLIC_URL>/auth/mcp/upstream/callback`) if supported; optional DCR.
- PKCE `S256` mandatory. Single-use `state` (10 min, bound to user + server). Callback verifies RFC 9207 `iss`.
- Encrypted in `mcp_upstream_tokens` (one per user + server); refresh uses row lock (`SELECT ... FOR UPDATE` on Postgres); `invalid_grant` deletes row.
- Unconnected servers are omitted from `tools/list` and listed in `result._meta["io.llm-secure-gateway/unconnectedServers"]` with `connectUrl`. Calling one returns `isError` with the link, or URL elicitation if `capabilities.elicitation.url` is set (`InputRequiredResult` for 2026-07-28; `-32042` + `elicitationId` for 2025-11-25 — `-32042` is never sent to modern clients).
- API-key callers act as `Owner.user_id` (keys without a linked user cannot use `oauth_user`). Changing URL/auth mode or deleting the user cascades (`ON DELETE CASCADE`).

## Permissions, pinning & observability

- **Permissions** (**MCP servers > Permissions**): scoped to project or API key, optional server, matching exact tool name, prefix (`read_*`), or `*`. Order: (1) any **deny** on key/project wins, (2) any **allow** wins, (3) server default. Denied tools are omitted from `tools/list` and return `-32602 Unknown tool: <name>`. Forwarded `/mcp/<slug>` methods match the method name and return `-32601` when denied. Rotating a key copies its rules.
- **Pinning**: first seen tool definition (name, title, description, schemas, annotations) is auto-approved; later changes hide the tool until approved in **Tools** (anti-rug-pull). Tools can also be disabled individually.
- **Audit / agent steps / tracing**: `mcp.tools.call`, `mcp.server.*`, `mcp.tool.*`, `mcp.permission.*` (batched every 1s or 200 rows + shutdown when `ENABLE_AUDIT_DB=true`). With `x-llm-gateway-run-id` (or recognized session), records agent step `kind="mcp"`, tool `<server>__<tool>`. Opens root span and propagates W3C `traceparent` in `params._meta.traceparent`.

## OAuth 2.1 for MCP clients

Enable by setting **`MCP_PUBLIC_URL`** to the gateway's public `https` origin (no path; plain `http` allowed only on loopback for dev). When unset, OAuth endpoints return `404`.

| Endpoint | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource[/mcp[/<server>]]` | RFC 9728 metadata |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata (code + PKCE `S256` only, CIMD, `iss` param) |
| `GET /oauth/authorize` → `/oauth/consent` / `GET,POST /auth/mcp/consent` | Auth + consent (password/SSO login, picks user's project) |
| `POST /oauth/token` | `authorization_code`, `refresh_token`, and `urn:ietf:params:oauth:grant-type:jwt-bearer` (ID-JAG when `MCP_TRUSTED_ISSUERS` set) |
| `POST /oauth/revoke` · `GET /oauth/jwks.json` | RFC 7009 revoke · public signing keys |
| `POST /oauth/register` | RFC 7591 DCR (only if `MCP_OAUTH_DCR_ENABLED=true`, 10/IP/hr, public only) |
| `GET /oauth/client-metadata.json` | Gateway's own CIMD for upstream `oauth_user` |

- **Tokens**: Access tokens are ES256 JWTs (`typ: at+jwt`, 600s, exact `aud` = approved `/mcp` or `/mcp/<server>`; HS256/`alg: none` rejected). Refresh tokens are opaque, hashed, valid `MCP_OAUTH_REFRESH_TTL_DAYS` (30), rotate on every use (reuse of refresh token or auth code revokes the whole grant). Signing keys rotate every `MCP_OAUTH_KEY_ROTATION_DAYS` (90; forced via `POST /admin/mcp-clients/signing-keys/rotate`). Revocation cache ~30s. Rate limit: `MCP_OAUTH_RATE_LIMIT_RPM` (120) per `mcp-grant:<id>`; failed `/oauth/token` counts as failed login.
- **Clients**: **CIMD** (preferred; public only, `token_endpoint_auth_method: none`, SSRF-guarded, 64 KB cap, cached `MCP_CIMD_CACHE_SECONDS`=3600, restricted by `MCP_CIMD_ALLOWED_HOSTS`). **Pre-registered** under **MCP clients** (optional confidential secret shown once, hashed). **DCR** (off by default, deprecated; requires manager trust unless `MCP_OAUTH_DCR_REQUIRE_APPROVAL=false`). Redirect URIs match exactly (loopback `http://127.0.0.1`/`localhost` ignores port). Unknown client / bad redirect → error page, never redirect.
- **ID-JAG (`jwt-bearer`)**: set `MCP_TRUSTED_ISSUERS` JSON array (`issuer`, optional `jwks_uri`, `trust_email`, `allow_private`). Validates `typ: oauth-id-jag+jwt`, asymmetric alg (`RS*`/`PS*`/`ES*`/`EdDSA`), JWKS (cached 10m; unknown `kid` refetches max 1/min), `aud`=`MCP_PUBLIC_URL`, `client_id`, `exp`/`iat` (max 1h), replay-checked `jti`, `resource`, `scope`=`mcp:tools`. Maps SSO `(issuer, sub)` or verified email (no auto-create) to personal/first project; no refresh token issued.
- **CORS** (narrow, no credentials, exposes `WWW-Authenticate`, `Mcp-Session-Id`): `/mcp`, `/.well-known/oauth-*`, `/oauth/token`, `/oauth/revoke`, `/oauth/register`, `/oauth/jwks.json` for origins in `MCP_CORS_ORIGINS`.

## Client configuration

API key mode (use `/mcp/<slug>` for a single server; omit headers when `MCP_PUBLIC_URL` OAuth is enabled):

```bash
# Claude Code (API key)
claude mcp add --transport http gateway https://gateway.example.com/mcp --header "x-api-key: $GATEWAY_API_KEY"
# Claude Code (OAuth — then run /mcp -> Authenticate)
claude mcp add --transport http gateway https://gateway.example.com/mcp
```

- **Claude Desktop (OAuth)**: Settings → Connectors → Add custom connector → `https://gateway.example.com/mcp`.
- **VS Code (`.vscode/mcp.json`)**: `{"servers":{"gateway":{"type":"http","url":"https://gateway.example.com/mcp","headers":{"x-api-key":"${input:gateway-key}"}}}}` (omit `headers` for OAuth).
- **Cursor (`~/.cursor/mcp.json`)**: `{"mcpServers":{"gateway":{"url":"https://gateway.example.com/mcp","headers":{"x-api-key":"${env:GATEWAY_API_KEY}"}}}}` (omit `headers` for OAuth).

```bash
# curl (modern era)
curl -s https://gateway.example.com/mcp \
  -H "x-api-key: $GATEWAY_API_KEY" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "MCP-Protocol-Version: 2026-07-28" -H "Mcp-Method: tools/list" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"}}}'
```

## Admin API

Manager/admin required except `/admin/mcp/me/*` and `/auth/mcp/upstream/*` (any signed-in user).

| Method & path | Purpose |
|---|---|
| `GET/POST /admin/mcp-servers` · `GET/PATCH/DELETE /admin/mcp-servers/{slug}` | CRUD (`402` past quota). `oauth` field accepts `authorization_server`, `token_endpoint`, `authorization_endpoint`, `issuer`, `scope`, `audience`, `resource`, `client_id`, `token_auth_method` (`client_secret_basic`\|`client_secret_post`\|`none`), `client_registration` (`auto`\|`cimd`\|`preregistered`\|`dcr`), `subject_token_type`, `assertion_audience`, `secret`. |
| `GET /admin/mcp-servers/quota` | `{limit, count, active, tier}` |
| `POST /admin/mcp-servers/{slug}/test` · `.../refresh-tools` | Discovery test · re-list tools (added/changed/removed) |
| `GET /admin/mcp-servers/{slug}/tools` · `PATCH .../tools/{name}` | Inspect defs · `{"enabled": bool, "approve": true}` |
| `GET/POST /admin/mcp-permissions` · `DELETE /admin/mcp-permissions/{id}` | Rules (`subject` = project id or key prefix) |
| `GET/POST /admin/mcp-clients` · `PATCH/DELETE /admin/mcp-clients/{client_id}` | List/pre-register (`{name, redirect_uris, confidential}`) · `trusted`/`disabled`/delete |
| `POST /admin/mcp-clients/signing-keys/rotate` | Admin: rotate signing key now |
| `GET /admin/mcp-grants` · `DELETE /admin/mcp-grants/{id}` | List / revoke all user connections |
| `GET /admin/mcp/me/connections` · `DELETE .../connections/{id}` | Own OAuth connections |
| `GET /admin/mcp/me/upstream-accounts` · `DELETE .../upstream-accounts/{slug}` | Own `oauth_user` accounts |
| `POST /auth/mcp/upstream/{slug}/connect` · `GET /auth/mcp/upstream/callback` | CSRF-protected start (`{"authorize_url"}`) · callback → `/connected-apps` |

## Environment & migration

| Variable | Default | Meaning |
|---|---|---|
| `MCP_ALLOW_PRIVATE_UPSTREAMS` | `false` | Allow private-address upstreams (with per-server flag) |
| `MCP_ALLOW_STDIO_UPSTREAMS` | `false` | Allow sandboxed `transport="stdio"` subprocesses |
| `MCP_STDIO_ALLOWED_COMMANDS` | empty | Comma-separated executable allowlist for `stdio` |
| `MCP_CORS_ORIGINS` | empty | Allowed browser origins on `/mcp` & OAuth endpoints |
| `MCP_MAX_REQUEST_BYTES` | `1048576` | Max request body on `/mcp` |
| `MCP_PASSTHROUGH_METHODS` | resources, prompts, completion | Methods forwarded on `/mcp/<slug>` |
| `MCP_SESSION_SECRET` | `AUTH_SECRET` | Shared HMAC key for legacy session IDs |
| `MCP_LEGACY_SESSION_TTL_S` | `86400` | Legacy session lifetime (s) |
| `MCP_PUBLIC_URL` | empty (OAuth off) | Public `https` origin; enables MCP OAuth |
| `MCP_CIMD_ALLOWED_HOSTS` | empty (any) | Allowed CIMD hosts (`*.example.com` wildcards) |
| `MCP_CIMD_CACHE_SECONDS` | `3600` | CIMD cache TTL (s) |
| `MCP_OAUTH_DCR_ENABLED` | `false` | Enable `/oauth/register` |
| `MCP_OAUTH_DCR_REQUIRE_APPROVAL` | `true` | Require manager trust before DCR clients can authorize |
| `MCP_TRUSTED_ISSUERS` | empty (off) | JSON array of trusted ID-JAG IdPs |
| `MCP_OAUTH_REFRESH_TTL_DAYS` | `30` | Refresh token lifetime (rotating) |
| `MCP_OAUTH_KEY_ROTATION_DAYS` | `90` | Signing key rotation period |
| `MCP_OAUTH_RATE_LIMIT_RPM` | `120` | Requests/min per OAuth connection on `/mcp` |

Migration `028_mcp_gateway` creates all MCP/OAuth tables. Retention purges expired auth requests, codes, and refresh tokens 1 day post-expiry.

## Gaps

- Disconnect deletes local upstream tokens only (no RFC 7009 revoke at upstream).
- **M6**: no CI inspector recipes (`protocol-eras`, `security`) or latency budget beyond the optional manual `@modelcontextprotocol/inspector` job.
- `GET /mcp` SSE streams are not resumable (no event replay on reconnect).
