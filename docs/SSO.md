# Single sign-on (OIDC, SAML 2.0 & SCIM 2.0)

Pro/Enterprise (`sso` capability). Issues the gateway's normal session cookie so roles, projects, and admin pages work identically to password login. Secrets for OIDC providers and MCP servers are encrypted with `GATEWAY_SECRET_KEY` (fallback `ENCRYPTION_KEY`).

## OIDC flow & security

1. `/auth/sso/{id}/login` redirects with authorization code + PKCE `S256` + `state` + `nonce`, sealed in encrypted cookie `gw_sso_state` (10 min, path `/auth/sso`, stateless across replicas).
2. `/auth/sso/{id}/callback` exchanges the code and validates the ID token: JWKS signature; asymmetric alg allowlist only (`none` and `HS256` refused); exact `iss`, `aud` contains client ID, `azp` checked; `exp`/`iat` ±60s leeway; matching `nonce`.
3. `next` is restricted to relative paths on the gateway. Failed callbacks have a separate per-IP lockout (10 failures / 5 min) so a broken IdP cannot lock password login.
4. Audit events (`auth.sso.*`): `login`, `user_provisioned`, `identity_linked`, `role_synced`, `role_demotion_blocked`, `password_login_blocked`, `logout`, `provider_{created,updated,deleted,tested}`, `settings_changed`, `identities_reset`.

## Gateway setup

```env
SSO_PUBLIC_BASE_URL=https://gateway.example.com   # fallback: APP_BASE_URL, then request host
```

1. **Settings > Single sign-on > Add provider** (ID becomes part of redirect URI and is immutable).
2. Register `https://gateway.example.com/auth/sso/<id>/callback` at the IdP (and `https://gateway.example.com/login` for RP-initiated logout if enabled).
3. Enter issuer, client ID, client secret → **Test connection** (discovery + JWKS only).
4. Test in a private window before enabling SSO-only.

Endpoints must be `https` (`http` only on `localhost` or `ALLOW_INSECURE_HTTP=true` in dev). Client secrets are never returned by the API.

## Provider quick reference

| Provider | Issuer | Key settings |
|---|---|---|
| **Keycloak** | `https://sso.example.com/realms/<realm>` | OIDC client, *Client authentication* + *Standard flow* on, PKCE `S256`. Groups claim: `realm_access.roles` or `groups` mapper (*Full group path* off). Scopes `openid email profile`. |
| **Entra ID** | Single: `https://login.microsoftonline.com/<tenant-id>/v2.0` · Multi: `https://login.microsoftonline.com/{tenantid}/v2.0` | Web platform; *Security groups* (Group ID). Multi-tenant requires **Allowed tenant IDs**. Entra often omits `email_verified`: tick **Trust the provider's email** (controlled tenants only) or set Email claim to `preferred_username`. |
| **Okta** | `https://<org>.okta.com/oauth2/default` (or org issuer) | Web app, Authorization Code only. Add `groups` claim on ID Token (`Matches regex .*`). Groups claim: `groups`. |
| **Google Workspace** | `https://accounts.google.com` | Web app OAuth client; scopes `openid email profile`. No groups → restrict via **Allowed email domains**, leave role mapping empty, promote manually. |
| **Authentik** | `https://authentik.example.com/application/o/<slug>/` (keep trailing slash) | Confidential client; **must** pick a signing cert (RS256) — default HS256 is refused. Groups claim: `groups`. |

## Account matching & role mapping

Matching order:
1. **Known identity** (`provider`, `iss`, `sub`). Changing issuer, discovery URL, or client ID wipes all links for that provider (`auth.sso.identities_reset`).
2. **Existing email** (only if linking is on, email is verified or trusted, and target is **not** superuser/`ADMIN`/`MANAGER`).
3. **Auto-provision** (off by default; requires verified email + at least one allowed domain or tenant ID; random unusable password).

Access filters: **Allowed email domains**, **Allowed tenant IDs** (`tid`), **Deny sign-in when no group matches**. (Warning: avoid **Trust the provider's email** with Entra `{tenantid}` multi-tenant issuers.)

Role mapping: highest mapped role wins, else default role. With ≥1 mapping, roles re-sync every login (exceptions: superusers keep role; last active admin is never demoted → `auth.sso.role_demotion_blocked`). Without mappings, manual changes stick.

## SSO-only mode & break-glass

**Settings > Single sign-on > Require single sign-on** disables password login (requires `sso` licence, ≥1 enabled provider, and ≥1 active break-glass account).

- **Break-glass emails** keep password login (empty = all superusers). Non-break-glass valid passwords get `403 SSO_REQUIRED`.
- **Session revocation (2.14.0+)**: stamps `SSO_ONLY_ACTIVATED_AT`, invalidating existing password & pre-2.14.0 sessions while keeping SSO/break-glass sessions. Treat as a one-way switch (rapid toggling can revoke intermediate SSO sessions). Rotating `AUTH_SECRET` signs everyone out.
- **Single user**: `POST /admin/users/{user_id}/revoke-sessions` (admin only, audit `auth.sessions_revoked`) → `{"status":"sessions_revoked","user_id":"...","revoked_at":<unix>}`.
- **Emergency lockout recovery**: set `SSO_EMERGENCY_PASSWORD_LOGIN=true`, restart, fix IdP, remove var and restart. Env seeds: `SSO_ONLY`, `SSO_BREAK_GLASS_EMAILS`.

## Troubleshooting (`sso_error`)

| Code | Cause / fix |
|---|---|
| `state` | Expired/missing 10m cookie or cross-tab flow; check HTTPS / `ALLOW_INSECURE_HTTP`. |
| `token` | ID token failed `iss` (trailing slash!), `aud`, alg, `nonce`, or `exp`; check audit log. |
| `unavailable` | Discovery/JWKS/token endpoint unreachable or non-https; run **Test connection**. |
| `idp_error` | IdP returned error (cancelled / unassigned user). |
| `domain_denied` / `tenant_denied` | Blocked by allowed domains or tenants. |
| `group_required` | No group matched while required; check groups claim path. |
| `email_missing` / `email_unverified` | Missing or unverified email claim; adjust claim or trust email. |
| `not_linked` | Email exists and linking is disabled. |
| `superuser_link_blocked` | Target is superuser/`ADMIN`/`MANAGER` (never auto-linked). |
| `no_account` / `inactive` | Auto-provision off with no match / account suspended. |

## SAML 2.0 Service Provider

Pure-Python SP (`auth/sso/saml.py`, `auth/sso/saml_router.py`), no `xmlsec` needed. Gated by `sso`; reuses OIDC role mapping, allowed domains, break-glass, audit, and session cookies.

| Endpoint | Description |
|---|---|
| `GET /auth/sso/saml/{provider_id}/metadata` | SP metadata XML (`application/samlmetadata+xml`, HTTP-POST ACS, `emailAddress` NameID) |
| `GET /auth/sso/saml/{provider_id}/login` | HTTP-Redirect DEFLATE to IdP + sealed HttpOnly state cookie |
| `POST /auth/sso/saml/{provider_id}/acs` | Verifies signed `SAMLResponse`, `RelayState`/`InResponseTo`/`Issuer`/`Audience`/timestamps, sets session |
| `/admin/sso-providers/saml` | Admin CRUD (`SystemSetting` key `SSO_SAML_PROVIDERS_JSON`) |

Security invariants on every ACS call: pre-parse rejects `<!DOCTYPE`, `<!ENTITY`, `<!ATTLIST`, `<!NOTATION`, `SYSTEM`, `PUBLIC`, `<?xml-stylesheet`; caps 256 KB / depth 64 / 10k nodes. Pure-Python C14N + XMLDSig via `cryptography` (`RSA-SHA256/384/512`, `ECDSA-SHA256/384/512`; `RSA-SHA1` rejected by default). XSW defenses: unique XML IDs, single direct-child `Assertion`, direct-child `Signature`, single `Reference` bound to extracted element.

## SCIM 2.0 Provisioning

RFC 7643/7644 endpoints under `/scim/v2` (gated by `sso`; constant-time SHA-256 hashed bearer tokens in `SSO_SCIM_TOKENS_JSON`).

| Endpoint | Description |
|---|---|
| `GET/POST /admin/sso-providers/scim/tokens` · `DELETE .../tokens/{token_id}` | List metadata (no raw/hash), create (raw shown **once**), revoke |
| `GET /scim/v2/{ServiceProviderConfig,Schemas,ResourceTypes}` | Discovery documents |
| `GET /scim/v2/Users` | List with `startIndex`, `count`, safe `filter` (`userName eq`, `externalId eq`, `emails.value eq`) |
| `POST /scim/v2/Users` | Create user (reactivate or `409` on conflict) |
| `GET/PUT/PATCH /scim/v2/Users/{user_id}` | Read/replace/patch (`active`, `userName`, `emails`, `displayName`, `name.*`, `externalId`) |
| `DELETE /scim/v2/Users/{user_id}` | Deactivate (`is_active = false`); superusers protected (`403`) |
