# MCP gateway

The gateway can front your [Model Context Protocol](https://modelcontextprotocol.io) servers.
Clients connect to one endpoint with a gateway API key. The gateway lists the tools of every
server the key may use, checks each call against per-key and per-project rules, pins tool
definitions, and calls the upstream with credentials the client never sees.

Status: **2.12.0+ (M1–M5 shipped, plus `stdio` and legacy HTTP+`sse` upstream bridges; 2.14.0
adds client-side SSE streaming with `subscriptions/listen` and aggregated `prompts/*` and
`resources/*` on `/mcp`)**. The in-repo conformance suite runs on every MCP change in CI; the
`@modelcontextprotocol/inspector` check is an optional manual job. Remaining gaps are listed in
[What is not here yet](#what-is-not-here-yet).

| | Community | Pro / Enterprise |
|---|---|---|
| MCP servers | 2 | Unlimited |
| Permissions, pinning, audit, agent steps | Yes | Yes |

After a downgrade nothing is deleted: the oldest two enabled servers stay active and the
rest stop serving tools until you upgrade or remove servers.

## Endpoints

| Endpoint | What it serves |
|---|---|
| `POST /mcp` | Every active server. Tools are named `<server>__<tool>`, for example `github__create_issue`. Prompts are named `<server>__<prompt>` and resources are re-written to `gw+mcp://<server>/<uri>`, so one client sees every server at once. |
| `POST /mcp/<server>` | One server, with its original tool names. Also forwards `resources/*`, `prompts/*` and `completion/complete` (`MCP_PASSTHROUGH_METHODS`). |
| `GET /mcp`, `GET /mcp/<server>` | `text/event-stream` server-initiated stream (`Accept: text/event-stream`) plus `subscriptions/listen` notifications; `405` for any other `Accept`. |
| `DELETE /mcp`, `DELETE /mcp/<server>` | `204` (legacy session end; sessions are stateless). |

The admin UI lives at **`/mcp-servers`**, never `/mcp`.

### Protocol versions

The gateway is a dual-era MCP server:

- **2026-07-28 (modern, stateless).** Every request carries `MCP-Protocol-Version`, `Mcp-Method`
  and, for `tools/call`, `Mcp-Name`, mirrored from the body (`params._meta`). The gateway
  rejects a missing or mismatched header with `400` and `-32020` (HeaderMismatch), and an
  unknown version with `400` and `-32022`, listing the supported versions.
  `server/discover` is answered by the gateway. Unknown methods get `404` and `-32601`.
  `Mcp-Param-*` headers declared by a tool's `x-mcp-header` are checked against the arguments.
- **2025-03-26 / 2025-06-18 / 2025-11-25 (legacy).** `initialize` returns an `Mcp-Session-Id`.
  That id is an HMAC-signed token bound to the caller's API key, so it works on any replica and
  cannot be replayed with another key. A request without it gets `400`; an expired or foreign
  one gets `404` (initialize again).

Toward upstreams the gateway is a dual-era client too: it tries a modern request first and
falls back to `initialize` + session when the upstream answers a 4xx without a modern error.
The era found is shown on the server row.

`POST` responses are single JSON objects. When a client asks for the SSE stream (`GET` with
`Accept: text/event-stream`), the gateway holds one open stream per caller and pushes list-change
notifications and `subscriptions/listen` updates on it; the stream is capped per caller and per
pod and is not replayed after a reconnect.

## Authentication and scope

`/mcp` accepts a gateway API key, sent as `x-api-key: <key>` or
`Authorization: Bearer <key>`, or an **MCP OAuth access token** the gateway issued (see
[OAuth for MCP clients](#oauth-for-mcp-clients)). The admin login cookie is ignored there:
CSRF protection covers `/admin` only, so accepting the cookie would let any web page call
tools as a signed-in admin. Gateway-minted MCP tokens work on `/mcp` paths only.

The key needs the **`mcp:tools`** scope (or `mcp:*` / `*`). Existing keys with `llm:*` do
not get MCP until you grant it; without the scope the request gets `403`.

Without credentials, `/mcp` answers `401` with
`WWW-Authenticate: Bearer resource_metadata="<MCP_PUBLIC_URL>/.well-known/oauth-protected-resource/mcp", scope="mcp:tools"`
(plus `error="invalid_token"` when a bad token was sent). With OAuth off the header is
`Bearer realm="mcp"`.

A browser request with an `Origin` header must match the gateway's own origin or
`MCP_CORS_ORIGINS`, otherwise `403`.

## Registering a server

**MCP servers > Add server**:

- **Slug**: 1-32 lowercase letters, digits and single hyphens. It prefixes tool names and
  names the endpoint `/mcp/<slug>`.
- **Transport**: *Streamable HTTP* (default), legacy *HTTP+SSE* (`sse`, 2024-11-05 two-channel
  bridge with strict same-origin `endpoint` validation), or sandboxed *stdio* (`stdio`, off by
  default behind `MCP_ALLOW_STDIO_UPSTREAMS=true` and `MCP_STDIO_ALLOWED_COMMANDS`; uses
  `create_subprocess_exec` with a minimal sanitized environment and encrypted `stdio_env`).
- **URL**: the server's Streamable HTTP or SSE endpoint (`https` only, unless the server is
  private below). Defaults to `stdio://<slug>` for `stdio` servers.
- **Upstream authentication**: *None*, *Static header* (for example
  `Authorization: Bearer <token>` or `X-Api-Key: <token>`), or one of the OAuth modes in
  [Upstream OAuth](#upstream-oauth): *client credentials*, *each user's own account*
  (`oauth_user`) or *token exchange*. Secrets are stored encrypted with `GATEWAY_SECRET_KEY`
  (falling back to `ENCRYPTION_KEY`) and shown masked. The client's own key or token is never forwarded.
- **Tools without a rule**: *Deny* (default) or *Allow*.
- **Private network server**: allows loopback, RFC 1918, CGNAT and IPv6 ULA addresses (and
  plain `http`). It also needs `MCP_ALLOW_PRIVATE_UPSTREAMS=true` on the gateway.

Saving lists the server's tools. **Test** runs discovery and shows the era and latency;
**Tools > Refresh from server** re-lists tools.

### Outbound safety (SSRF)

Every upstream call resolves the host, checks **every** address it resolves to, and connects
to that checked address while keeping the original `Host` header and TLS SNI, so the
certificate is still verified against the hostname and a second DNS answer (rebinding) is
never used. Always blocked, whatever the flags: `0.0.0.0/8`, link-local (`169.254.0.0/16`,
`fe80::/10`) including the metadata endpoints `169.254.169.254` and `fd00:ec2::254`,
multicast, reserved ranges, and IPv6 forms that embed IPv4 (IPv4-mapped, 6to4, NAT64,
Teredo). Redirects are not followed. Responses are capped in size (4 MiB default) and time
(the server's timeout).

### Upstream OAuth

The gateway can be an OAuth client of the upstream's authorization server. It never forwards
the MCP client's token (no token passthrough); the upstream sees only tokens issued to the
gateway.

**Finding the authorization server.** Set **Authorization server** (its issuer URL), or
leave it empty: the gateway calls the upstream without credentials, reads
`resource_metadata` from its `401` (RFC 9728, falling back to
`/.well-known/oauth-protected-resource`), then fetches the authorization server metadata
(RFC 8414 or OpenID). The metadata's `issuer` must equal the URL asked for, and the protected
resource metadata must name this upstream. For air-gapped installs set the **token endpoint**
(and, for `oauth_user`, the **authorization endpoint**) by hand; no discovery happens. Every
fetch goes through the SSRF guard. The `resource` parameter (RFC 8707) is the upstream's
canonical URL.

| Mode | Credential the upstream sees | Notes |
|---|---|---|
| `client_credentials` | One token for the whole gateway (client credentials grant) | Needs a client ID (and usually a secret, sent with HTTP Basic). Cached until 60 s before it expires; concurrent calls share one fetch. A `401` from the upstream fetches a new token once. |
| `oauth_user` | Each user's own account | Users connect under **Connected apps > Upstream accounts**. See below. |
| `token_exchange` | A token the upstream AS issues in exchange for a gateway-signed assertion about the user (RFC 8693) | Needs `MCP_PUBLIC_URL`. The assertion is an ES256 JWT (`iss` = `MCP_PUBLIC_URL`, `sub` = gateway user id, `email`, `aud` = the AS issuer, 2 minutes) signed with the gateway's MCP key, verifiable at `/oauth/jwks.json`. Configure the upstream AS to trust that issuer. Cached per user. |

**`oauth_user`: per-user accounts.**

- Only a signed-in gateway user can start a connection, with the **Connect** button
  (a CSRF-protected `POST /auth/mcp/upstream/<server>/connect`). An MCP client never starts it:
  when a user has not connected, the client only gets a link to the Connected apps page.
  This is the confused-deputy protection.
- The gateway identifies itself to the upstream AS with its own **client metadata document**
  at `<MCP_PUBLIC_URL>/oauth/client-metadata.json` (redirect URI
  `<MCP_PUBLIC_URL>/auth/mcp/upstream/callback`), or a **pre-registered client ID** (and
  secret) you enter, or **dynamic registration** at the upstream if you choose it for that
  server. With *Automatic*, a client ID you entered wins; otherwise the metadata document is
  used when the AS advertises `client_id_metadata_document_supported`.
- PKCE `S256` is always used; an AS that does not advertise it is refused. `state` is single
  use, expires after 10 minutes and is bound to the user and server that started the flow,
  so a callback link from someone else's flow is refused. The callback checks `iss`
  (RFC 9207): a different issuer, or a missing one when the AS advertises support, is refused.
- Access and refresh tokens are stored encrypted in `mcp_upstream_tokens`, one row per user
  and server, with the issuer, token endpoint and client ID used. Refresh happens before
  expiry or once after an upstream `401`, under a row lock (`SELECT ... FOR UPDATE` on
  Postgres) so replicas refresh once. A refused refresh (`invalid_grant`) deletes the account;
  the user connects again.
- `tools/list` hides servers the caller has not connected and names them in
  `result._meta["io.llm-secure-gateway/unconnectedServers"]` with a `connectUrl`. A
  `tools/call` to such a server returns an `isError` result with the link. When the client
  declared URL-mode elicitation (`capabilities.elicitation.url`) it gets a `url` elicitation
  instead: an `InputRequiredResult` for 2026-07-28 clients, or the error `-32042` (with an
  `elicitationId`) for 2025-11-25 clients. `-32042` is retired in 2026-07-28 and is never sent
  to a modern-era client.
- API-key callers act as the user their project belongs to (`Owner.user_id`); a key with no
  linked user cannot use `oauth_user` servers. To list a new server's tools, the admin
  connects their own account first and then uses **Refresh from server**.
- Changing the server's URL or auth mode deletes the stored accounts; deleting a gateway user deletes their stored accounts (`mcp_upstream_tokens.user_id` is a foreign key to `user.id` with `ON DELETE CASCADE`).

## Tool permissions

**MCP servers > Permissions** holds allow/deny rules. A rule applies to a **project** or to
**one key**, optionally to one server, and names a tool exactly, by prefix (`read_*`) or all
(`*`).

For a call by key K of project P to tool T on server S:

1. Any matching **deny** on K or P denies. Deny wins: a key-level allow cannot reopen what
   the project closed.
2. Otherwise any matching **allow** on K or P allows.
3. Otherwise the server's default decides (deny unless changed).

A denied tool is left out of `tools/list`, and calling it returns exactly the error an
unknown tool returns (`-32602 Unknown tool: <name>`), so a client cannot probe for tools it
may not use.

The methods forwarded on `/mcp/<server>` (`resources/*`, `prompts/*`,
`completion/complete`) follow the same rules, matched against the method name: allow
`resources/*` or `prompts/get` explicitly, or `*` for everything. A denied method answers
like an unknown one (`-32601`).

Rotating a key copies its key-level rules to the new key.

## Tool-definition pinning

The first definition the gateway sees for a tool (name, title, description, input and output
schema, annotations) is approved automatically. If the server later serves a different
definition, the tool disappears from every client until someone approves it in
**Tools**, which shows the approved and the new definition side by side. This stops a
server from quietly changing a tool's description into instructions for the model
(a "rug pull"). Tools can also be disabled one by one.

## Audit, agent steps and tracing

- Every `tools/call` writes an audit event `mcp.tools.call` (allow, deny or error, with
  duration). Admin changes write `mcp.server.*`, `mcp.tool.*` and `mcp.permission.*`.
  With `ENABLE_AUDIT_DB=true` audit rows are written in batches (every second or 200 rows,
  and on shutdown), never on the request path.
- When the request carries a run id (`x-llm-gateway-run-id`, or a session the agent
  observability already recognizes), the call is recorded as an agent step with
  `kind="mcp"` and tool `<server>__<tool>`.
- Each call opens a root span and sends its W3C `traceparent` to the upstream in
  `params._meta.traceparent`.

## Client configuration

Replace `https://gateway.example.com` with your gateway and export the key as
`GATEWAY_API_KEY`.

**Claude Code**

```bash
claude mcp add --transport http gateway https://gateway.example.com/mcp \
  --header "x-api-key: $GATEWAY_API_KEY"
```

**VS Code** (`.vscode/mcp.json`)

```json
{
  "inputs": [
    { "type": "promptString", "id": "gateway-key", "description": "Gateway API key", "password": true }
  ],
  "servers": {
    "gateway": {
      "type": "http",
      "url": "https://gateway.example.com/mcp",
      "headers": { "x-api-key": "${input:gateway-key}" }
    }
  }
}
```

**Cursor** (`~/.cursor/mcp.json` or `.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "gateway": {
      "url": "https://gateway.example.com/mcp",
      "headers": { "x-api-key": "${env:GATEWAY_API_KEY}" }
    }
  }
}
```

Use `https://gateway.example.com/mcp/<slug>` instead to connect to one server with its
original tool names.

**curl** (modern era)

```bash
curl -s https://gateway.example.com/mcp \
  -H "x-api-key: $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "MCP-Protocol-Version: 2026-07-28" -H "Mcp-Method: tools/list" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28"}}}'
```

## OAuth for MCP clients

The gateway is an OAuth 2.1 authorization server and resource server for MCP clients, per
the MCP authorization spec. Clients that speak it (Claude Desktop, Claude Code, VS Code,
Cursor) need only the URL: they get a `401`, read the metadata, open a browser for sign-in
and consent, and receive short-lived tokens. No API key is pasted anywhere.

### Turning it on

Set **`MCP_PUBLIC_URL`** to the gateway's public origin, for example
`https://gateway.example.com`. It must be `https` with no path; plain `http` is accepted only
for a loopback host (`http://127.0.0.1:6130`) in development. Without a valid value every
OAuth endpoint answers `404` and `/mcp` stays API-key only.

| Endpoint | Purpose |
|---|---|
| `GET /.well-known/oauth-protected-resource[/mcp[/<server>]]` | RFC 9728 protected resource metadata |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata: code flow only, PKCE `S256` only, `client_id_metadata_document_supported`, `authorization_response_iss_parameter_supported` |
| `GET /oauth/authorize` | Authorization request; sends the browser to the consent page |
| `/oauth/consent` (page), `GET/POST /auth/mcp/consent` (API) | Consent with the normal gateway login (password or SSO) |
| `POST /oauth/token` | `authorization_code` (PKCE), `refresh_token`, and `urn:ietf:params:oauth:grant-type:jwt-bearer` with an ID-JAG when `MCP_TRUSTED_ISSUERS` is set |
| `POST /oauth/revoke` | RFC 7009 |
| `GET /oauth/jwks.json` | Public signing keys |
| `POST /oauth/register` | RFC 7591, only with `MCP_OAUTH_DCR_ENABLED=true` |
| `GET /oauth/client-metadata.json` | The gateway's own client metadata document, as a client of upstream authorization servers (`oauth_user`) |

### The flow

1. The client calls `/mcp`, gets the `401` and fetches the protected resource metadata.
2. It sends the user to `/oauth/authorize` with `client_id`, `redirect_uri`, a PKCE
   `S256` challenge, `state` and `resource=<MCP_PUBLIC_URL>/mcp` (or `/mcp/<server>`).
3. The user signs in if needed and sees the consent page: the app's name and domain, an
   **Unverified** warning unless an admin trusted the client, what it may do, and a project
   picker. The app acts for one project the user belongs to (managers and admins may pick
   any project), so that project's [tool permissions](#tool-permissions) apply.
4. Approve sends the browser back with `code`, `state` and `iss`; Deny with
   `error=access_denied`.
5. The client redeems the code at `/oauth/token` and calls `/mcp` with
   `Authorization: Bearer <access token>`.

### Tokens

- **Access tokens** are ES256 JWTs (`typ: at+jwt`) valid for 600 s. `aud` is exactly the
  resource the user approved: a token for `/mcp` does not work on `/mcp/<server>` and the
  other way round. Only ES256 is accepted, so HS256 and `alg: none` tokens are refused.
- **Refresh tokens** are opaque, stored hashed, valid `MCP_OAUTH_REFRESH_TTL_DAYS` (30) and
  **rotate on every use**. Presenting a used refresh token again revokes the whole
  connection, as does redeeming an authorization code twice.
- Signing keys are generated by the gateway, stored encrypted, and rotate every
  `MCP_OAUTH_KEY_ROTATION_DAYS` (90); old keys stay in the JWKS long enough for their tokens.
  An admin can force a rotation (`POST /admin/mcp-clients/signing-keys/rotate`).
- Revoking a connection, disabling a client or deactivating the user stops its tokens within
  about 30 seconds (the revocation cache).
- OAuth calls are rate limited per connection (`mcp-grant:<id>`, `MCP_OAUTH_RATE_LIMIT_RPM`,
  default 120). Failed `/oauth/token` calls count like failed logins.

The upstream MCP server never sees the client's token; the gateway calls it with its own
credentials (no token passthrough).

### Client registration

- **Client ID Metadata Documents (CIMD), preferred.** The `client_id` is an https URL of a
  JSON document describing the client. The gateway fetches it through the same SSRF guard
  as upstream servers (vetted and pinned addresses, no redirects, 64 KB cap), requires the
  document's `client_id` to equal the URL, and caches it (`MCP_CIMD_CACHE_SECONDS`, 3600).
  Only public clients (`token_endpoint_auth_method: none`) are accepted. Restrict who may
  connect with `MCP_CIMD_ALLOWED_HOSTS` (for example `claude.ai,*.vscode.dev`). New CIMD
  clients are **unverified** until a manager marks them trusted under **MCP clients**.
- **Pre-registered clients.** For apps without a metadata URL, register one under
  **MCP clients**: name, redirect URIs, and optionally a client secret (confidential client,
  shown once, stored hashed).
- **Dynamic client registration (RFC 7591)** is off by default and deprecated in the MCP
  spec. `MCP_OAUTH_DCR_ENABLED=true` enables `/oauth/register` (10 registrations per IP per
  hour, public clients only). A registered client cannot start an authorization until a
  manager marks it trusted under **MCP clients** (the user sees an error page, never a
  redirect); `MCP_OAUTH_DCR_REQUIRE_APPROVAL=false` lifts that and only warns on the consent
  page.

Redirect URIs must match exactly, except `http://127.0.0.1`/`localhost` URIs, which match
on any port (native apps pick a free port). An unknown client or an unregistered redirect
URI gets an error page, never a redirect.

### Enterprise-Managed Authorization (ID-JAG)

With an enterprise IdP that issues Identity Assertion JWT Authorization Grants (ID-JAG), an
MCP client can get a gateway token without a consent screen: the IdP's policy decides.
List the IdP in **`MCP_TRUSTED_ISSUERS`**, a JSON array:

```bash
MCP_TRUSTED_ISSUERS='[{"issuer": "https://login.example.com", "jwks_uri": "https://login.example.com/keys"}]'
```

`jwks_uri` is optional (discovered from the issuer's metadata). `"trust_email": true` maps
users by email even without `email_verified`; `"allow_private": true` (with
`MCP_ALLOW_PRIVATE_UPSTREAMS=true`) allows an IdP on a private address. The authorization
server metadata then lists the `jwt-bearer` grant.

The client sends `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer` and
`assertion=<ID-JAG>` to `/oauth/token` (with its normal client authentication). The gateway
checks:

- header `typ: oauth-id-jag+jwt` and an asymmetric algorithm (RS*, PS*, ES*, EdDSA);
- `iss` is a trusted issuer and the signature verifies against its JWKS (cached 10 minutes;
  an unknown `kid` refetches at most once a minute);
- `aud` is `MCP_PUBLIC_URL`, `client_id` is the authenticated client, `exp`/`iat` are current
  and the assertion lives at most an hour;
- `jti` was not used before (replays are refused);
- `resource` (claim or form) is one of this gateway's MCP endpoints, and `scope` is `mcp:tools`.

The user is the gateway user linked to that issuer and `sub` through SSO, else the active
user with the same email when the assertion says `email_verified: true` (or the issuer has
`trust_email`). Nobody is created. The token acts for the user's personal project, else their
first project by name. No refresh token is issued: the client asks its IdP for a new ID-JAG.

### Client configuration with OAuth

With `MCP_PUBLIC_URL` set, configure only the URL.

**Claude Code**

```bash
claude mcp add --transport http gateway https://gateway.example.com/mcp
# then /mcp in Claude Code and choose "Authenticate"
```

**Claude Desktop**: Settings, Connectors, Add custom connector, URL
`https://gateway.example.com/mcp`.

**VS Code** (`.vscode/mcp.json`)

```json
{ "servers": { "gateway": { "type": "http", "url": "https://gateway.example.com/mcp" } } }
```

**Cursor** (`~/.cursor/mcp.json`)

```json
{ "mcpServers": { "gateway": { "url": "https://gateway.example.com/mcp" } } }
```

If a client is not on your CIMD allowlist or cannot use CIMD, register it as a pre-registered
client and give it the client ID (and secret).

**Browser-based clients** (for example the MCP inspector) need their origin in
`MCP_CORS_ORIGINS`. CORS is narrow: only `/mcp`, `/.well-known/oauth-*`, `/oauth/token`,
`/oauth/revoke`, `/oauth/register` and `/oauth/jwks.json`, never with credentials, exposing
`WWW-Authenticate` and `Mcp-Session-Id`.

### Connected apps

Every user sees the apps they connected under **Connected apps** and can disconnect them.
Managers see every user's connections under **MCP clients** and can revoke any of them.
The same page lists the user's **Upstream accounts** on `oauth_user` servers, with Connect
and Disconnect.

## Admin API

All manager or admin, except the `/admin/mcp/me/...` routes (any signed-in user).

| Method and path | Purpose |
|---|---|
| `GET/POST /admin/mcp-servers` | List / register (`402` past the plan quota) |
| `GET/PATCH/DELETE /admin/mcp-servers/{slug}` | Read / update / delete |
| `GET /admin/mcp-servers/quota` | `{limit, count, active, tier}` |
| `POST /admin/mcp-servers/{slug}/test` | Discovery round trip |
| `POST /admin/mcp-servers/{slug}/refresh-tools` | Re-list tools; returns added/changed/removed counts |
| `GET /admin/mcp-servers/{slug}/tools` | Tools with state, current and approved definition |
| `PATCH /admin/mcp-servers/{slug}/tools/{name}` | `{"enabled": bool}` and/or `{"approve": true}` |
| `GET/POST /admin/mcp-permissions`, `DELETE /admin/mcp-permissions/{id}` | Rules; `subject` is a project id or a key prefix |
| `GET /admin/mcp-clients` | OAuth clients, plus `oauth_enabled`, `issuer`, `dcr_enabled` |
| `POST /admin/mcp-clients` | Pre-register `{name, redirect_uris, confidential}`; the secret is in this response only |
| `PATCH/DELETE /admin/mcp-clients/{client_id}` | `{"trusted": bool}`, `{"disabled": bool}`; delete revokes its connections |
| `POST /admin/mcp-clients/signing-keys/rotate` | Admin: new signing key now |
| `GET /admin/mcp-grants`, `DELETE /admin/mcp-grants/{id}` | Every user's connections; revoke |
| `GET /admin/mcp/me/connections`, `DELETE /admin/mcp/me/connections/{id}` | Any user: own connections |
| `GET /admin/mcp/me/upstream-accounts`, `DELETE /admin/mcp/me/upstream-accounts/{slug}` | Any user: own `oauth_user` accounts; disconnect deletes the stored tokens |
| `POST /auth/mcp/upstream/{slug}/connect` | Any signed-in user, CSRF token required: returns `{"authorize_url"}` to send the browser to |
| `GET /auth/mcp/upstream/callback` | Upstream redirect target; redirects to `/connected-apps?upstream=<slug>&status=connected` or `status=error&reason=...` |

Server bodies take `"oauth": {...}` for the OAuth modes: `authorization_server`,
`token_endpoint`, `authorization_endpoint`, `issuer`, `scope`, `audience`, `resource`,
`client_id`, `token_auth_method` (`client_secret_basic` default, `client_secret_post`, `none`),
`client_registration` (`auto`, `cimd`, `preregistered`, `dcr`; `oauth_user`),
`subject_token_type` and `assertion_audience` (`token_exchange`). The client secret is
`secret`.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `MCP_ALLOW_PRIVATE_UPSTREAMS` | `false` | Allow private-address upstreams (with the per-server flag) |
| `MCP_ALLOW_STDIO_UPSTREAMS` | `false` | Allow sandboxed `transport="stdio"` upstream subprocesses |
| `MCP_STDIO_ALLOWED_COMMANDS` | empty (deny all) | Comma-separated executable allowlist required when `stdio` is enabled |
| `MCP_CORS_ORIGINS` | empty | Browser origins allowed on `/mcp` |
| `MCP_MAX_REQUEST_BYTES` | `1048576` | Largest request body on `/mcp` |
| `MCP_PASSTHROUGH_METHODS` | resources, prompts, completion | Methods forwarded on `/mcp/<slug>` |
| `MCP_SESSION_SECRET` | `AUTH_SECRET` | HMAC key for legacy session ids (same on every replica) |
| `MCP_LEGACY_SESSION_TTL_S` | `86400` | Legacy session lifetime |
| `MCP_PUBLIC_URL` | empty (OAuth off) | Public https origin of the gateway; turns MCP OAuth on |
| `MCP_CIMD_ALLOWED_HOSTS` | empty (any host) | Hosts allowed to serve client metadata documents (`*.example.com` wildcards) |
| `MCP_CIMD_CACHE_SECONDS` | `3600` | How long a fetched client metadata document is reused |
| `MCP_OAUTH_DCR_ENABLED` | `false` | Enable `/oauth/register` |
| `MCP_OAUTH_DCR_REQUIRE_APPROVAL` | `true` | Registered clients need a manager's trust before they can authorize |
| `MCP_TRUSTED_ISSUERS` | empty (grant off) | JSON list of IdPs whose ID-JAGs the `jwt-bearer` grant accepts |
| `MCP_OAUTH_REFRESH_TTL_DAYS` | `30` | Refresh token lifetime (each use rotates it) |
| `MCP_OAUTH_KEY_ROTATION_DAYS` | `90` | Signing key rotation period |
| `MCP_OAUTH_RATE_LIMIT_RPM` | `120` | Requests per minute per OAuth connection on `/mcp` |

Migration `028_mcp_gateway` creates all MCP tables, including the OAuth ones. Expired
authorization requests, codes and refresh tokens are purged by the retention job a day after
they expire.

## What is not here yet

- Revoking upstream tokens at the upstream (RFC 7009) on disconnect: the gateway deletes its
  copy only.
- **M6**: MCP inspector recipes beyond the single optional manual `@modelcontextprotocol/inspector`
  job (no `protocol-eras` or `security` recipes in CI yet) and the latency budget.
- Resumable SSE streams: a dropped `GET /mcp` stream is not replayed, so a reconnecting client
  re-lists instead of catching up on missed notifications.
