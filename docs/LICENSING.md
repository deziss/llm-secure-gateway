# Licensing (Licencia)

> **Runtime gating vs. copyright:** This page covers *technical* feature gating via **Licencia**. Dual-licensing terms (`AGPL-3.0-or-later` Community vs. commercial agreements) live in [LICENSE](../LICENSE), [COMMERCIAL_LICENSE.md](../COMMERCIAL_LICENSE.md), [NOTICE](../NOTICE), [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md), and [CLA.md](../CLA.md).

The gateway posts its hardware fingerprint to Licencia, receives a tier + entitlements blob, and caches an offline lease. No key = **Community** (default). Gate checks live in `src/llm_gateway/licensing/gate.py` backed by `licensing/client.py`; callers query `capability(name)`.

## Tiers

| Tier | Source | Behaviour |
| :--- | :--- | :--- |
| `community` | Missing `LICENCIA_API_KEY` or license key, or rejected key | Free; gated features off except `observability_live` and 1 project; default seat quotas apply |
| `pro` | Paid key validated online | All gates on by default; project, GPU host, and MCP server quotas unlimited unless capped |
| `enterprise` | Paid key validated online | All gates on; seat quotas ignored |

### Tier Matrix

Source of truth: `GATED_FEATURES` / `_tier_default()` (`licensing/gate.py`), `resolve_max_*` (`licensing/entitlements.py`, `mcp/quota.py`). Keys may override any row (see [How a gate is resolved](#how-a-gate-is-resolved)).

| Capability / Quota | Community | Pro | Enterprise |
| :--- | :--- | :--- | :--- |
| Proxy traffic, virtual keys, model servers, routes, guardrails, audit log, dashboard, `GET /metrics` | Yes | Yes | Yes |
| Sign-in, password reset, admin-created users, license endpoints | Yes | Yes | Yes |
| `observability_live`: in-memory 1 s Models/servers/groups/GPU boards + Port Access report | Yes | Yes (via `observability`) | Yes |
| `observability`: history, GPU history, traces, agent runs, nodes, Kubernetes, persisting collector | No | Yes | Yes |
| `alert_center`: alert rules, incidents, notification providers | No | Yes | Yes |
| `integrations`: export catalog (Phoenix, Langfuse, OTLP, …) | No (Prometheus card only) | Yes | Yes |
| `registration`: self-service sign-up | No | Yes | Yes |
| `invites`: mint/revoke invite codes | No | Yes | Yes |
| `sso`: OIDC sign-in & SSO-only mode ([SSO.md](SSO.md)) | No | Yes | Yes |
| `projects`: create, rename, delete, permission edits | Yes (max `max_projects`) | Yes | Yes |
| `max_projects` | 1 | unlimited unless capped | unlimited |
| `max_backends` (model servers) | 2 | key's `limits`, else 2 | unlimited |
| `max_keys` (virtual API keys) | 5 | key's `limits`, else 5 | unlimited |
| `max_gpu_hosts` (live boards) | 1 | unlimited unless capped | unlimited |
| `max_mcp_servers` ([MCP.md](MCP.md)) | 2 | unlimited unless capped | unlimited |

`normalize_license_tier()` (`licensing/models.py`) maps empty/`community`/`free`/`starter`/`hobby` → `community`; slugs containing `enterprise`/`owner`/`unlimited`/`internal`/`business` → `enterprise` (e.g. `enterprise-annual`, `llm-secure-owner`); all other paid slugs → `pro`. Unknown response fields are ignored (`extra="ignore"` on `LicenciaEntitlements` and `LicenciaValidateResponse`).

> **Security note:** `enterprise` short-circuits `capability()` and `is_feature_enabled()` before reading `features`. Any slug containing `owner`, `enterprise`, `internal`, `unlimited`, or `business` enables **every** gate regardless of `features`.

## Capability Gates

| Capability | Unlocks | Gated Surfaces | Community Behaviour |
| :--- | :--- | :--- | :--- |
| `observability` | History, GPU history, traces, agent runs, nodes, K8s, persistence | `_PRO_ONLY` routes in `observability/api.py`; poller persistence | Runs in `live` mode; routes return `403` |
| `observability_live` | In-memory boards + Port Access report | `require_any_gate("observability", "observability_live")`; `/history` limited to 1 s window | On by default; nothing persisted; GPU hosts past `max_gpu_hosts` show `plan_limit` |
| `alert_center` | Alert rules, incidents, notification providers (webhook, SMTP, Com0) | `/admin/alerts`, `/admin/notifications`, poller `alert_tick` | Unavailable; no alerts fire |
| `integrations` | Export catalog (Phoenix, Langfuse, OTLP, …) | `PUT/DELETE /admin/observability/integrations/{name}`, enable/test | Degrades to Prometheus card (`"gated": true`); env OTLP still works |
| `registration` | Self-service sign-up | `POST /auth/register`, `GET /auth/register` | Redirects to sign-in; API `403` |
| `invites` | Mint/revoke invite codes | `POST /admin/invites`, `DELETE /admin/invites/{code}` | Listing open; writes `403` |
| `projects` | Project/owner CRUD & permissions | `POST/PATCH/DELETE /admin/projects` (`/admin/owners` alias) | On, capped at `max_projects=1` (`402` on 2nd); `features.projects=false` locks writes (`403`) |
| `sso` | OIDC SSO & SSO-only mode | `/admin/sso-providers` (`403`); `/auth/sso/{id}/login` & `/callback` (`404`) | No SSO buttons; password login stays open; stored providers retained |

Disabled gates return `403` naming the capability, current plan, and **Settings > License & Subscription**. The poller re-reads gates every tick (no restart needed).

- `obs_mode()`: `full` (if `observability` on), `live` (only `observability_live` on), or `off`. Setting `"observability_live": false` on Community disables the boards.
- `integrations` writes require both `integrations` and `observability`. `GET /integrations` degrades to Prometheus card; `/metrics` is always open.

## Never Gated

- Proxy endpoints (`/v1/*`, `/api/*`, `/messages`).
- `GET /metrics` and the Prometheus card (env-configured via `OBS_*`).
- Virtual keys, model servers, routes, guardrails, audit log, dashboard (subject only to seat quotas).
- MCP gateway (`/mcp`, tool permissions, pinning, OAuth) and `prefix_aware` routing (only server count is capped on Community).
- Sign-in, password reset, admin-created users (`POST /admin/users`).
- License endpoints: `GET /admin/license/status`, `POST /admin/license/refresh`, `POST /admin/license/upgrade`, `POST /admin/license/deactivate`.

## How a Gate Is Resolved

In order per capability (`observability_live` is automatically on whenever `observability` is on):

1. `enterprise` → on.
2. Present in `entitlements.features` → that boolean.
3. `pro` → on.
4. `community` → off, except `projects` (capped at 1) and `observability_live`.

Fails closed on unknown capability names or licensing errors; never disrupts proxying.

## Activation & Multi-Replica

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `LICENCIA_URL` | `https://licencia.deziss.com` | Change only for self-hosted licensor |
| `LICENCIA_API_KEY` | — | Provider credential; if unset, licensor is never contacted |
| `LICENCIA_LICENSE_KEY` | — | Optional seed key (UI stores key in DB) |
| `LICENCIA_LEASE_FILE` | `<OS temp dir>/gateway_license_lease.json` | Offline-lease cache path (POSIX `/tmp`, Windows `%TEMP%`) |
| `LICENCIA_HARDWARE_ID` | — | Pins seat fingerprint, overriding DB value |

Activate via **Settings > License & Subscription > Upgrade plan**: validates online strictly (no lease fallback) and persists the key to `SystemSettings`.

**Several replicas (2.2.0):** All replicas share one seat via the same hardware ID. First-boot DB race losers adopt the stored value. With `GATEWAY_REPLICAS > 1` (default `1` in code, `2` in prod compose), shutdown skips `deactivate` (`Licencia seat kept on shutdown`) so rolling restarts do not drop the seat. Pin `LICENCIA_HARDWARE_ID` explicitly in multi-replica envs.

## Hardware Fingerprint

`generate_hardware_id()` (`licensing/fingerprint.py`) resolves in order:

1. Env `LICENCIA_HARDWARE_ID` (skips DB read/write).
2. `SystemSettings["LICENCIA_HARDWARE_ID"]` (persisted on first boot by `_ensure_persisted_hardware_id()`).
3. Ephemeral SHA-256 of `hostname:MAC`.

Pin `LICENCIA_HARDWARE_ID` for deployments moving across hosts. Always activate the fingerprint shown in Settings > License & Subscription (*Hardware fingerprint for activation*).

## Upgrade Failures & Replace-Seat

`POST /admin/license/upgrade` accepts `license_key` and `replace_seat` (default `false`). When `replace_seat=true`, it calls `{LICENCIA_URL}/api/v1/licenses/reactivate` instead of `/api/v1/licenses/validate` to transfer the seat. UI exposes this as **"Replace existing seat"**.

- 4xx replies surface Licencia's `message`, `[CODE]`, and `reason`. `code` is exposed in header `X-License-Error-Code` and `LicenseState.last_error_code`.
- On `MAX_ACTIVATIONS_REACHED`, the message includes the current fingerprint and the UI pre-checks "Replace existing seat".
- A failed upgrade makes **one** request and never downgrades an active license (error returns in `400` `detail` + header; lease file is deleted). From Community or an expired lease, `LicenseState.last_error` / `last_error_code` carry the reason.

## Check-Ins & Offline Lease

Background loop re-validates on `checkInInterval` hours from the server (fallback `6 h`, floor `1 h`), rewriting `LICENCIA_LEASE_FILE` on success.

| Licencia Reply | Effect |
| :--- | :--- |
| `200` + `valid: true` | Update state, write lease |
| `200` + `valid: false`, or other `4xx` | Delete lease, drop to `community` (periodic check only; upgrade keeps live tier) |
| `429`, `5xx`, timeout, DNS/refused | Transient: keep cached lease |
| No key / no API key | `community`, reason in `last_error` |

Offline leases stay valid until `leaseExpiresAt` + `onlineGracePeriod` (Licencia default `168 h`).

## Quotas

Quotas read `entitlements.limits` (`max_projects`, `max_gpu_hosts`, and `max_mcp_servers` check `features` first, then `limits`, then tier default). `0` or negative = unlimited; `enterprise` ignores all limits.

| Quota | Default | Enforced On | Over Limit |
| :--- | :--- | :--- | :--- |
| `max_backends` | 2 (non-enterprise) | Add model server | `402` |
| `max_keys` | 5 (non-enterprise) | Mint/rotate virtual key | `402` |
| `max_projects` | Community `1`; Pro unlimited | Create project | `402` |
| `max_gpu_hosts` | Community `1`; Pro unlimited | Add GPU host / agent push | `402` create, `403` agent push; extras show `plan_limit` |
| `max_mcp_servers` | Community `2`; Pro unlimited | Register MCP server | `402`; downgrade pauses newest servers (none deleted) |

- `GET /admin/license/status` returns `effective_limits` (`max_backends`, `max_keys`, `max_projects`, or `null` for unlimited), `capabilities`, and `capability_labels`.
- `GET /admin/ui/context` includes GPU/MCP `limits`; `GET /admin/mcp-servers/quota` returns `{limit, count, active, tier}`.
- `LICENCIA_COMMUNITY_UNLIMITED=true` (env, requires container recreate) lifts all seat quotas on an **unlicensed** box only. Ignored for paid/expired/revoked states and never unlocks gated features.

## Tests

`tests/test_licensing_gate.py`, `tests/test_obs_live_mode.py`, `tests/test_licencia_client.py`, `tests/test_licencia_lifecycle.py`, `tests/test_licencia_entitlements.py`, `tests/test_licencia_fingerprint.py`, `tests/test_admin_license_api.py`. `tests/conftest.py` defaults to `enterprise`.
