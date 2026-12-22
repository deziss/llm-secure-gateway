# Single sign-on (OIDC, SAML 2.0 & SCIM 2.0)

Available on Pro and Enterprise licences (capability `sso`). Users sign in with any
OpenID Connect provider or SAML 2.0 Identity Provider, and enterprises can automate user
lifecycle via SCIM 2.0; the gateway then issues its normal session cookie, so roles,
projects and every admin page work exactly as with a password login.

- [How it works](#how-it-works)
- [Gateway setup](#gateway-setup)
- [Keycloak](#keycloak) · [Microsoft Entra ID](#microsoft-entra-id) · [Okta](#okta) · [Google](#google-workspace) · [Authentik](#authentik)
- [Roles and accounts](#roles-and-accounts)
- [SSO-only mode and break-glass](#sso-only-mode-and-break-glass)
- [SAML 2.0 Service Provider](#saml-20-service-provider)
- [SCIM 2.0 Provisioning](#scim-20-provisioning)
- [Troubleshooting](#troubleshooting)

## How it works

1. The sign-in page shows one button per enabled provider. It links to
   `/auth/sso/{id}/login`.
2. The gateway redirects to the provider with the authorization-code flow, PKCE (S256),
   a random `state` and a `nonce`. These, plus the `next` page and the remember-me choice,
   are sealed in a short-lived encrypted cookie (`gw_sso_state`, 10 minutes, path
   `/auth/sso`). No server-side session store is involved, so any replica can finish a
   login another one started.
3. The provider redirects back to `/auth/sso/{id}/callback`. The gateway exchanges the
   code and validates the ID token:
   - the signature is checked against the provider's JWKS;
   - only asymmetric algorithms from the allowlist are accepted (`none` and HS256 are
     always refused);
   - `iss` must match exactly, `aud` must contain the client ID, and `azp` is checked;
   - `exp` and `iat` are checked with 60 s leeway, and the `nonce` must match.
4. The user is matched, linked or created ([below](#roles-and-accounts)), the session
   cookie is set and the browser returns to `next`. `next` is always a relative path on
   the gateway.

Every step is written to the audit log as `auth.sso.*`:

- `login`, `user_provisioned`, `identity_linked`, `role_synced` and `role_demotion_blocked`;
- `password_login_blocked` and `logout`;
- `provider_created`, `provider_updated`, `provider_deleted`, `provider_tested` and `settings_changed`;
- `identities_reset`: the provider's issuer, discovery URL or client ID changed, so every
  user link to it was deleted (see [Roles and accounts](#roles-and-accounts)).

Failed callbacks have their own per-IP lockout (10 failures in 5 minutes), separate from
the password-login lockout, so a misbehaving IdP cannot lock password sign-in.

## Gateway setup

1. Set the public origin so redirect URIs are stable behind proxies:
   ```env
   SSO_PUBLIC_BASE_URL=https://gateway.example.com
   ```
   Without it the gateway falls back to `APP_BASE_URL`, then to the request's own host.
2. Open **Settings > Single sign-on > Add provider**. Pick an ID such as `keycloak`; it is
   part of the redirect URI and cannot change later.
3. Copy the **Redirect URI** shown for the provider, for example
   `https://gateway.example.com/auth/sso/keycloak/callback`, and register it at the
   provider.
4. Paste the issuer, client ID and client secret, then press **Test connection**. The test
   fetches discovery and signing keys only; it does not sign anyone in.
5. Try a sign-in from a private window before turning on SSO-only.

Endpoints must be `https`. Plain `http` is accepted only for `localhost` or when
`ALLOW_INSECURE_HTTP=true` (dev only). The client secret is stored encrypted
(`GATEWAY_SECRET_KEY`) and never returned by the API.

For RP-initiated logout (signing out of the provider too), also register
`https://gateway.example.com/login` as a post-logout redirect URI and tick
**Sign out of the provider too**.

## Keycloak

1. Realm > **Clients > Create client**: type *OpenID Connect*, client ID `llm-gateway`.
2. Turn on **Client authentication** and the **Standard flow**. Leave implicit and direct
   access grants off.
3. **Valid redirect URIs**: the gateway redirect URI. **Valid post logout redirect URIs**:
   `https://gateway.example.com/login`.
4. Under **Advanced**, set the PKCE method to `S256`.
5. **Credentials** tab: copy the client secret.
6. Groups claim (pick one):
   - Realm roles: set the gateway's **Groups claim** to `realm_access.roles`.
   - Groups: *Client scopes > llm-gateway-dedicated > Add mapper > Group Membership*,
     token claim name `groups`, *Full group path* off.

Gateway values:

- Issuer: `https://sso.example.com/realms/<realm>`
- Scopes: `openid email profile`

## Microsoft Entra ID

1. **App registrations > New registration**. Platform *Web*, redirect URI = the
   gateway redirect URI.
2. **Certificates & secrets**: create a client secret.
3. **Token configuration > Add groups claim**: *Security groups*, emitted as Group ID.
   Map groups by their object ID.
4. **Single tenant**:
   - Issuer: `https://login.microsoftonline.com/<tenant-id>/v2.0`.
5. **Multi-tenant**:
   - Issuer: `https://login.microsoftonline.com/{tenantid}/v2.0`.
   - List every allowed tenant ID under **Allowed tenant IDs**. That list is mandatory
     for the template issuer.
6. Entra often omits `email_verified`, so pick one:
   - tick **Trust the provider's email** (only for tenants you control); or
   - set **Email claim** to `preferred_username`.
7. Front-channel logout URL (optional): `https://gateway.example.com/login`.

## Okta

1. **Applications > Create App Integration**: *OIDC - OpenID Connect*, *Web Application*.
2. Sign-in redirect URI = the gateway redirect URI. Sign-out redirect URI =
   `https://gateway.example.com/login`.
3. Grant type: *Authorization Code* only.
4. Groups claim: **Security > API > Authorization servers > default > Claims > Add claim**:
   - name `groups`, included in the *ID Token*, value type *Groups*;
   - filter: *Matches regex* `.*` (or a narrower filter).
5. Gateway values:
   - Issuer: `https://<org>.okta.com/oauth2/default`. Use the org issuer
     `https://<org>.okta.com` only if your claims live there.
   - Groups claim: `groups`.

## Google Workspace

1. Google Cloud console > **APIs & Services > Credentials > Create OAuth client ID**,
   type *Web application*. Authorized redirect URI = the gateway redirect URI.
2. Gateway values:
   - Issuer: `https://accounts.google.com`
   - Scopes: `openid email profile`
3. Google sends no groups, so:
   - restrict sign-in with **Allowed email domains** (for example `example.com`);
   - leave the role mapping empty: new accounts get the **Default role**;
   - raise roles by hand on the Users page. Without mappings, sign-ins never change roles.

## Authentik

1. **Applications > Providers > Create > OAuth2/OpenID Provider**:
   - client type *Confidential*;
   - redirect URI = the gateway redirect URI;
   - signing key: a certificate (RS256). Without a key Authentik signs with HS256,
     which the gateway refuses.
2. Create an **Application** that uses the provider; slug for example `llm-gateway`.
3. Gateway values:
   - Issuer: `https://authentik.example.com/application/o/llm-gateway/` (with the
     trailing slash, exactly as discovery reports it).
   - Groups claim: `groups`. Authentik's default `profile` scope mapping includes groups.

## Roles and accounts

**Matching**, in order:

1. **Known identity.** An existing link for this provider, issuer (`iss`) and subject
   (`sub`) always wins. Changing a provider's issuer, discovery URL or client ID deletes
   all of its links (audit `auth.sso.identities_reset`): the same `sub` may be someone
   else at the new IdP or app. Users re-link at their next sign-in under the rules below.
2. **Existing account with the same email.** It is linked only when all of these hold:
   - **Link to an existing account** is on;
   - the email is verified (`email_verified: true`, or **Trust the provider's email** is on);
   - the account is not a superuser, ADMIN or MANAGER. Privileged accounts are never
     linked automatically, so an IdP account cannot take one over by asserting its email.
3. **New account.** It is created when **Create accounts on first sign-in** is on and the
   email is verified. It gets a random, unusable password. This option is off by default
   and can only be turned on together with at least one allowed email domain or tenant ID;
   otherwise anyone with an account at the IdP would get a gateway account.

With an Entra `{tenantid}` issuer, **Trust the provider's email** is risky: a guest or
another tenant's admin can set an unverified email on their account. The admin UI
warns about this combination.

**Access checks**: **Allowed email domains** and **Allowed tenant IDs** (`tid`) deny
everyone else. **Deny sign-in when no group matches** refuses users who match no mapping.

**Role mapping**:

- Each row maps a group (a value of the groups claim) to a role.
- The highest role any of the user's groups maps to wins; otherwise the user gets the
  default role.
- When the provider has at least one mapping, roles are re-synced at every SSO sign-in.
  Without mappings, the default role applies only to new accounts and manual role changes
  stick. Re-sync has two exceptions:
  - superusers keep their role;
  - the last active admin is never demoted (logged as `auth.sso.role_demotion_blocked`).

Users who sign in with SSO show an **SSO** badge on the Users page.

## SSO-only mode and break-glass

**Settings > Single sign-on > Require single sign-on** turns off password sign-in. It
takes effect only while the licence has `sso` and at least one provider is enabled. With
no provider enabled, password sign-in keeps working.

- **Break-glass emails** keep password sign-in. Leave the list empty to mean "every
  superuser".
- The toggle refuses to turn on unless a provider is enabled and at least one active
  break-glass account exists.
- Password logins from anyone else answer `403 SSO_REQUIRED` after the password checks
  out. A wrong password still answers the usual error.
- The sign-in page hides the password form behind **Administrator sign-in**.
- **Existing password sessions stop working (since 2.14.0).** Session cookies are still
  stateless JWTs, but each one now carries an issue time and the method that signed it in,
  so turning the toggle on revokes password and pre-2.14.0 sessions from that moment while
  SSO and break-glass sessions survive. No migration and no restart are needed; the switch
  is stamped into the `SSO_ONLY_ACTIVATED_AT` setting and cleared when you turn it off.
  Turning it on and off in quick succession can also revoke SSO sessions minted in between,
  so treat the toggle as a one-way switch. Rotating `AUTH_SECRET` remains the blunt option
  that signs everyone out (and voids reset links).
- **One user, on demand**: `POST /admin/users/{user_id}/revoke-sessions` (admins only)
  rejects that user's existing session cookies from then on, whatever signed them in, and
  shows in the audit log as `auth.sessions_revoked`. It answers
  `{"status": "sessions_revoked", "user_id": "...", "revoked_at": <unix seconds>}`.

**Locked out** (for example, the IdP is down and no break-glass password works):

1. Set `SSO_EMERGENCY_PASSWORD_LOGIN=true` in the gateway environment and restart.
   Password sign-in is then open to everyone, and the Settings page shows a warning.
2. Fix the provider.
3. Remove the variable and restart.

The `SSO_ONLY` and `SSO_BREAK_GLASS_EMAILS` environment variables seed the same settings
when they are not yet stored in the database.

## Troubleshooting

| `sso_error` | Meaning |
|---|---|
| `state` | The 10-minute state cookie expired, was missing, or the login started in another tab. It also happens when the cookie was dropped: check HTTPS, or `ALLOW_INSECURE_HTTP` in dev. |
| `token` | ID-token validation failed: issuer, audience, alg, nonce or expiry. The audit log has the exact reason. Check that the issuer matches discovery exactly, trailing slash included. |
| `unavailable` | Discovery, JWKS or the token endpoint could not be reached, or an endpoint is not https. Use **Test connection**. |
| `idp_error` | The provider returned an error, for example the user cancelled or is not assigned to the app. |
| `domain_denied` / `tenant_denied` | Blocked by the allowed domains or tenants. |
| `group_required` | **Deny sign-in when no group matches** is on and no mapping matched. Check the groups claim path. |
| `email_missing` / `email_unverified` | No email claim, or an unverified one. Check the email claim, or tick **Trust the provider's email**. |
| `not_linked` | An account with this email exists and linking is off. |
| `superuser_link_blocked` | The email belongs to a superuser, ADMIN or MANAGER. Privileged accounts are never linked automatically; they sign in with their password (or an admin links them by hand). |
| `no_account` | Auto-provisioning is off and no account matches. |
| `inactive` | The gateway account is suspended. |

## SAML 2.0 Service Provider

The gateway includes a built-in pure-Python SAML 2.0 Service Provider (`auth/sso/saml.py`,
`auth/sso/saml_router.py`) requiring no `xmlsec` binary and no extra dependencies. It is
gated by the `sso` licence capability and reuses the same role-mapping, allowed-domain,
break-glass, audit and session-cookie plumbing as OIDC.

| Endpoint | Description |
|---|---|
| `GET /auth/sso/saml/{provider_id}/metadata` | SP metadata XML (`application/samlmetadata+xml`, HTTP-POST ACS binding, `emailAddress` NameIDFormat) |
| `GET /auth/sso/saml/{provider_id}/login` | Redirects to the IdP using HTTP-Redirect DEFLATE binding and sets a sealed HttpOnly state cookie |
| `POST /auth/sso/saml/{provider_id}/acs` | Verifies the signed `SAMLResponse`, checks `RelayState` / `InResponseTo` / `Issuer` / `Audience` / timestamps, provisions or links the user, and sets the session cookie |
| `/admin/sso-providers/saml` | Admin CRUD API (`GET`, `POST`, `GET/{id}`, `PUT/{id}`, `DELETE/{id}`), persisted in `SystemSetting` (`SSO_SAML_PROVIDERS_JSON`) |

Security controls enforced on every ACS response:
- Strict pre-parse rejection of `<!DOCTYPE`, `<!ENTITY`, `<!ATTLIST`, `<!NOTATION`, `SYSTEM`, `PUBLIC`, and `<?xml-stylesheet`, plus 256 KB / depth 64 / 10k-node caps (XXE & billion-laughs protection).
- Pure-Python W3C Exclusive/Inclusive C14N and XMLDSig verification via `cryptography` (`RSA-SHA256/384/512`, `ECDSA-SHA256/384/512`; `RSA-SHA1` rejected unless explicitly enabled).
- XML Signature Wrapping (XSW) defenses: unique XML IDs, single direct-child `Assertion`, direct-child `Signature`, and single `Reference` bound to the exact extracted element.

## SCIM 2.0 Provisioning

The gateway exposes RFC 7643/7644 SCIM 2.0 user provisioning endpoints under `/scim/v2`
(gated by the `sso` capability and constant-time SHA-256 hashed bearer tokens stored in
`SSO_SCIM_TOKENS_JSON`).

| Endpoint | Description |
|---|---|
| `GET /admin/sso-providers/scim/tokens` | Lists token metadata (never returns raw tokens or hashes) |
| `POST /admin/sso-providers/scim/tokens` | Creates a bearer token (raw token shown **once**) |
| `DELETE /admin/sso-providers/scim/tokens/{token_id}` | Revokes a SCIM bearer token |
| `GET /scim/v2/ServiceProviderConfig` · `/Schemas` · `/ResourceTypes` | Standard SCIM 2.0 discovery documents |
| `GET /scim/v2/Users` | Lists users with `startIndex`, `count`, and safe `filter` (`userName eq`, `externalId eq`, `emails.value eq`) |
| `POST /scim/v2/Users` | Creates a user (or reactivates/returns `409` on conflict) |
| `GET / PUT / PATCH /scim/v2/Users/{user_id}` | Reads, replaces, or patches user attributes (`active`, `userName`, `emails`, `displayName`, `name.*`, `externalId`) |
| `DELETE /scim/v2/Users/{user_id}` | Deactivates the user (`is_active = false`) to preserve audit history (superusers protected with `403`) |

Secrets for OIDC providers and MCP servers are encrypted with `GATEWAY_SECRET_KEY` (falling
back to `ENCRYPTION_KEY`).
