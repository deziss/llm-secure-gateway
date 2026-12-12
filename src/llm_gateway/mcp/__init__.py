"""MCP gateway (2.6.0): aggregate and govern upstream Model Context Protocol servers.

Clients reach every registered upstream through one endpoint, ``POST /mcp``
(tools named ``<slug>__<tool>``), or one server at ``POST /mcp/{slug}``. The
gateway authenticates the caller (API key or MCP OAuth access token),
applies per-key / per-owner tool permissions, pins tool definitions against
rug-pulls, and calls the upstream with its own credentials. The caller's
token never reaches an upstream.

Modules:
    protocol      JSON-RPC + MCP era detection, header checks, legacy sessions
    ssrf          outbound URL vetting and the pinned-IP transport
    models        SQLModel tables (migration 028_mcp_gateway)
    registry      server CRUD, tool cache, definition pinning
    client        pooled upstream client, both protocol eras
    upstream_auth credentials the gateway sends upstream (none, static, and the OAuth modes)
    upstream_oauth M4/M5: client_credentials, per-user oauth_user, RFC 8693 token exchange
    governance    tool permissions (key -> owner -> server default)
    quota         license quota (Community: 2 servers)
    auth          who may call /mcp (API key or gateway-minted OAuth token)
    proxy         the /mcp routers
    tokens        M3: ES256 access tokens, signing keys, rotating refresh tokens, one-time values
    clients       M3: CIMD / pre-registered / DCR OAuth clients
    oauth_server  M3: RFC 9728 / 8414 metadata, /oauth/*, consent API, /mcp token validator
    ema           M5: ID-JAG validation for the jwt-bearer grant (Enterprise-Managed Authorization)
"""
