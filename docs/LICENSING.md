# Licensing (Licencia)

> **Runtime gating vs. copyright license:** This page documents *technical*
> feature gating enforced through **Licencia**. Legal copyright and
> dual-licensing terms (`AGPL-3.0-or-later` Community vs. separate commercial
> agreements) are documented in [LICENSE](../LICENSE),
> [COMMERCIAL_LICENSE.md](../COMMERCIAL_LICENSE.md), [NOTICE](../NOTICE),
> [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md), and [CLA.md](../CLA.md).
> Have qualified software-licensing counsel review any commercial agreement
> before making commercial claims.

The gateway is licensed through **Licencia**: it posts its hardware fingerprint to a licensing
server, gets back a tier plus an entitlements blob, and caches the answer as an offline lease. No
key at all is a supported state: that is **Community**, and it is the default.

Licensing is decided in one place, `src/llm_gateway/licensing/gate.py`, from the state kept in
`licensing/client.py`. Everything else asks `capability(name)`.

## Tiers

| Tier | Where it comes from | Behaviour |
| :--- | :--- | :--- |
| `community` | `LICENCIA_API_KEY` or the license key missing, or a key the licensor rejects | free; the gated capabilities below are off except the live observability boards and one project; seat quotas at their small defaults |
| `pro` | paid key validated online | every gate below on by default; the project, GPU host and MCP server quotas are unlimited unless the key caps them |
| `enterprise` | paid key validated online | every gate on, seat quotas ignored |

### What each tier includes

The source of truth is `GATED_FEATURES` and `_tier_default()` in `licensing/gate.py`, plus the
`resolve_max_*` functions in `licensing/entitlements.py` and `mcp/quota.py`. A key can override any
row per customer (see [How a gate is resolved](#how-a-gate-is-resolved)).

| Capability or quota | Community | Pro | Enterprise |
| :--- | :--- | :--- | :--- |
| Proxy traffic, virtual keys, model servers, routes, guardrails, audit log, dashboard, `GET /metrics` | Yes | Yes | Yes |
| Sign-in, password reset, admin-created users, license endpoints | Yes | Yes | Yes |
| `observability_live`: live Models, servers, groups and GPU boards (in memory, 1 s window, nothing stored) and the Port Access report | Yes | Yes (part of `observability`) | Yes |
| `observability`: history ranges, GPU history, traces, agent runs, node hosts, Kubernetes clusters, the persisting collector | No | Yes | Yes |
| `alert_center`: alert rules, incidents, notification providers | No | Yes | Yes |
| `integrations`: export catalog (Phoenix, Langfuse, OTLP and others) | No (Prometheus card only) | Yes | Yes |
| `registration`: self-service sign-up | No | Yes | Yes |
| `invites`: minting and revoking invite codes | No | Yes | Yes |
| `sso`: OIDC sign-in, SSO-only mode (see [SSO.md](SSO.md)) | No | Yes | Yes |
| `projects`: project create, rename, delete, permission edits | Yes, capped by `max_projects` | Yes | Yes |
| `max_projects` | 1 | unlimited unless capped | unlimited |
| `max_backends` (model servers) | 2 | the key's `limits`, 2 if it omits the value | unlimited |
| `max_keys` (virtual API keys) | 5 | the key's `limits`, 5 if it omits the value | unlimited |
| `max_gpu_hosts` (GPU hosts on the live boards) | 1 | unlimited unless capped | unlimited |
| `max_mcp_servers` (registered MCP servers, see [MCP.md](MCP.md)) | 2 | unlimited unless capped | unlimited |

The MCP gateway itself, tool permissions, tool pinning, MCP OAuth and the prefix-aware routing
strategy have no capability gate. Only the number of MCP servers is limited on Community.

A plan slug the gateway has no enum member for no longer fails validation.
`normalize_license_tier()` (`licensing/models.py`) maps a missing/empty value and `community`,
`free`, `starter`, `hobby` to `community`; any slug containing `enterprise`, `owner`, `unlimited`,
`internal` or `business` to `enterprise` (`enterprise-annual`, `llm-secure-owner`); and every other
paid slug (`pro`, `pro-monthly`, or one the gateway has never heard of) to `pro`. Unknown fields
in the response are ignored instead of failing validation (`extra="ignore"` on
`LicenciaEntitlements` and `LicenciaValidateResponse`). Before this, an unrecognised slug raised a
`ValidationError`, which the client reported as an "unexpected response payload" and the box
silently ran as Community.

Note the security edge: `enterprise` short-circuits both `capability()` and `is_feature_enabled()`
before the `features` blob is read, so a slug containing `owner`, `enterprise`, `internal`,
`unlimited` or `business` turns on **every** gated capability whatever the server sends in
`features`. Plan naming on the Licencia side is security-relevant, not cosmetic.

## Capability gates

| Capability | What it unlocks | Gated surfaces | Community behaviour |
| :--- | :--- | :--- | :--- |
| `observability` | full observability: history ranges, GPU history, traces, agent runs, node hosts, Kubernetes clusters, the persisting collection poller | the routes in `observability/api.py` marked `_PRO_ONLY` (history, traces, nodes, Kubernetes, agent runs, integration writes); poller persistence | Community runs in live mode (next row); those routes answer `403` with the upgrade message |
| `observability_live` | live-only subset: Models, servers, groups and GPU host boards from memory, plus the Port Access report | the observability router is mounted behind `require_any_gate("observability", "observability_live")`; `/history` answers only the 1 s window unless `observability` is on | on by default; nothing is persisted. GPU hosts beyond `max_gpu_hosts` are not polled and show `plan_limit` |
| `alert_center` | alert rules, incidents, notification providers (webhook, SMTP, Com0) | whole `/admin/alerts` and `/admin/notifications` APIs; `alert_tick` in the poller | Alert Center panel shows itself unavailable, rules cannot be read or changed, no alerts fire |
| `integrations` | export catalog (Phoenix, Langfuse, OTLP, …) | `PUT/DELETE /admin/observability/integrations/{name}`, enable and test | the catalog degrades to the Prometheus card with `"gated": true`; env-configured OTLP keeps working |
| `registration` | self-service sign-up | `POST /auth/register`, `GET /auth/register` | sign-up page redirects to sign-in; API answers `403` |
| `invites` | minting / revoking invite codes | `POST /admin/invites`, `DELETE /admin/invites/{code}` | listing invites stays open, writes answer `403` |
| `projects` | project (owner) create, rename, delete, permission edits | `POST/PATCH/DELETE /admin/projects` (`/admin/owners` alias included), permission routes | enabled by default, capped at **1 active project** (`max_projects=1`, 402 on second); edit/delete/keys stay open; explicit `features.projects=false` locks writes (`403`) |
| `sso` | OIDC single sign-on and SSO-only mode | the provider admin API under `/admin/sso-providers` (`403`); the `/auth/sso/{id}/login` and `/callback` routes answer `404` | sign-in page shows no SSO buttons and password sign-in stays open; SSO-only mode is inactive even if the setting is on; stored providers are kept and work again when the capability returns |

A gate that is off answers `403` whose `detail` inlines the capability label, the current plan and
**Settings > License & Subscription**; write actions surface that text in their failure toast, so
the operator is told where to fix it rather than seeing a generic error. The poller re-reads its
gates every tick, so activating or downgrading a key takes effect without a restart.

`observability_live` and `observability` fold into one mode, `obs_mode()`: `full` when
`observability` is on (it always includes the live boards), `live` when only `observability_live`
is on, `off` when neither is. A license blob that sets `"observability_live": false` on a
Community key turns the boards off too.

`integrations` is checked next to `observability`: the integrations API sits under the
`/admin/observability` prefix. `GET /integrations` is part of the live set, so with `integrations`
off it degrades to the Prometheus card (`"gated": true`), and the write routes (`PUT`, `DELETE`,
enable, test) need both `integrations` and `observability`. `/metrics` lives on its own router and
is unaffected either way.

## Never gated

- Proxy traffic and every client-facing endpoint (`/v1/*`, `/api/*`, `/messages`).
- `GET /metrics` and the Prometheus card in the integrations UI. Pull scraping is configured by
  env (`OBS_*`), not by a license.
- Virtual API keys, model servers, routes, guardrails, audit log, dashboard (no capability gate;
  Community seat quotas still apply, see below).
- The MCP gateway (`/mcp`, tool permissions, tool pinning, MCP OAuth) and the `prefix_aware`
  routing strategy. Community is limited only in how many MCP servers it can register.
- Sign-in, password reset, and admin-created users (`POST /admin/users`). A locked gateway is
  always usable by the people already in it.
- The license endpoints themselves: `GET /admin/license/status`, `POST /admin/license/refresh`,
  `POST /admin/license/upgrade`, `POST /admin/license/deactivate`. A gateway can always be
  activated, including from Community or an expired lease.

## How a gate is resolved

Per capability, in order:

1. `enterprise` → on.
2. The capability is named in the license's `entitlements.features` blob → that boolean.
3. `pro` → on.
4. `community` → off, except `projects` (on, quota-capped at 1 active project) and
   `observability_live` (on).

`observability_live` has one extra rule at the top: when `observability` resolves to on, so does
`observability_live`.

So an operator provisions any combination per customer from the licensor (`"features":
{"invites": false, "observability": true}` on a community key works) without a gateway release.
Two rules fail closed: an unknown capability name is always off (a typo must not open a gate),
and if the licensing layer itself raises, the answer is off. The licensing layer can never take
proxying down.

## Activation

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `LICENCIA_URL` | `https://licencia.deziss.com` | only change for a self-hosted licensor |
| `LICENCIA_API_KEY` | — | provider credential; without it the gateway never contacts the licensor |
| `LICENCIA_LICENSE_KEY` | — | optional seed key; the Upgrade UI stores the key in the DB instead |
| `LICENCIA_LEASE_FILE` | `<OS temp dir>/gateway_license_lease.json` (POSIX `/tmp`, Windows `%TEMP%`) | offline-lease cache path |
| `LICENCIA_HARDWARE_ID` | — | pins the seat fingerprint, overriding the value in the DB (see below) |

Activate from **Settings > License & Subscription > Upgrade plan**: the key is validated online
strictly (no lease fallback) and, on success, saved to `SystemSettings` so it survives restarts;
what a failure does to the live tier is covered in *Upgrade failures and replace-seat*. The seat is
pinned to the fingerprint described in the next section, shown in the dialog as *Hardware
fingerprint for activation*. On shutdown a single-replica gateway (`GATEWAY_REPLICAS=1`, the default in the code) calls `deactivate` to release the seat.

### Several gateway replicas (2.2.0)

All replicas of one deployment present the same hardware ID, so they share one seat:

- A replica that loses the first-boot race to persist `LICENCIA_HARDWARE_ID` in `SystemSettings` adopts the stored value instead of failing.
- With `GATEWAY_REPLICAS > 1`, shutdown does **not** call `deactivate`. Otherwise a rolling restart of one replica would release the seat for all of them. The log line `Licencia seat kept on shutdown` confirms this. Release the seat from **Settings › License** when you decommission the deployment, or replace it with a reactivation.
- Set `LICENCIA_HARDWARE_ID` explicitly in the environment for multi-replica deployments, so the seat identity does not depend on which database row was written first.
- The production compose file sets `GATEWAY_REPLICAS=2` by default.

## Hardware fingerprint

`generate_hardware_id()` (`licensing/fingerprint.py`) resolves the seat identity in this order:

1. env `LICENCIA_HARDWARE_ID`, when set, wins outright and nothing is read or written in the DB;
2. the value persisted in `SystemSettings` under key `LICENCIA_HARDWARE_ID`;
3. the ephemeral SHA-256 of `hostname:MAC`.

On a normal startup `start_licensing()` reads that setting and, when it is missing, writes the
fingerprint it computed (`_ensure_persisted_hardware_id()`), so the id is picked once and then
survives container rebuilds, which previously produced a fresh fingerprint and burned the single
activation of a `maxActivations=1` license on the rebuild.

Consequences worth knowing: a wiped or brand-new database starts a new fingerprint, and so does a
changed hostname or MAC when the id is neither pinned nor persisted yet. For a deployment that
moves between hosts, pin `LICENCIA_HARDWARE_ID` in compose/k8s env, which is the deterministic
option. Either way, activate the value the UI prints (Settings > License & Subscription,
*Hardware fingerprint for activation*), not one computed by hand. If that value changed under you,
deactivate the stale seat in Licencia or upgrade with replace-seat, described next.

## Upgrade failures and replace-seat

`POST /admin/license/upgrade` takes `license_key` plus `replace_seat` (default `false`). With
`replace_seat` the client posts the key to `{LICENCIA_URL}/api/v1/licenses/reactivate` instead of
`/api/v1/licenses/validate`, which transfers the seat rather than asking for a second activation.
Use it after moving or redeploying a container, or when a stale seat holds the only activation. The
UI exposes it as the **"Replace existing seat"** checkbox next to the key field in
Settings > License & Subscription > Upgrade plan.

A 4xx from Licencia surfaces the server's own `message` (plus its `code` as `[CODE]` and `reason` in
parentheses) instead of the old generic "invalid key or bad/expired API credentials" guess. That
wording survives only when the body carries no message. The machine-readable `code` also comes back
as the `X-License-Error-Code` response header and is kept in `LicenseState.last_error_code`; a
response without a `code` leaves both empty. When the code is `MAX_ACTIVATIONS_REACHED` the message
names the current hardware fingerprint, tells the operator to release or replace the seat, and the UI
ticks "Replace existing seat" on and asks for one more click of *Validate & Upgrade*.

A failed upgrade attempt makes exactly one request (no second validation with the old key) and never
downgrades a live license: the previous tier, key and entitlements stay exactly as they were, and
the rejection reason travels in the `400` response (`detail` + `X-License-Error-Code`) rather than
being stamped onto the still-valid live state. From Community or an expired lease there is nothing
to preserve, so `LicenseState.last_error` / `last_error_code` (and therefore
`GET /admin/license/status`) do carry the failure reason. The 4xx does still delete the cached lease
file, so the next check-in needs the licensor reachable again.

## Check-ins and the offline lease

A background loop re-validates on the interval the **server** reports (`checkInInterval` hours, so a
plan configured for 24 h is checked once a day). The gateway falls back to 6 h when a response
omits the field, and never below 1 h). A server-side change to that interval is picked up on the
next check, not at boot. Every successful check rewrites `LICENCIA_LEASE_FILE`.

| Licencia reply | Effect |
| :--- | :--- |
| `200` + `valid: true` | state updated, lease cached |
| `200` + `valid: false`, or any other `4xx` | lease file **deleted**, plan drops to community, so a revoked key can never be resurrected offline (the periodic check only; an upgrade attempt keeps its live tier) |
| `429` | transient: the cached lease is kept |
| `5xx`, timeout, DNS/refused | transient: the cached lease is kept |
| no key / no API key configured | community, with the reason in `last_error` |

While the licensor is unreachable, an offline lease stays valid until `leaseExpiresAt` plus
`onlineGracePeriod` (Licencia default 168 h). `LicenseState.last_error` records why a validation
or upgrade failed. Missing credentials and a server rejection are deliberately distinguishable.

## Quotas are a separate mechanism

Seat quotas come from `entitlements.limits` (the project, GPU host and MCP server quotas also read
`entitlements.features`) and answer `402`, not `403`, so they are a different answer from a gate:

| Quota | Default | Enforced when | Over the limit |
| :--- | :--- | :--- | :--- |
| `max_backends` | 2 on every non-enterprise tier whose key omits it | adding a model server | `402` |
| `max_keys` | 5 on every non-enterprise tier whose key omits it | minting or rotating a virtual API key | `402` |
| `max_projects` | Community 1; Pro unlimited unless capped | creating a project | `402` |
| `max_gpu_hosts` | Community 1; Pro unlimited unless capped | adding a GPU host, or an agent pushing from one beyond the limit | `402` on create, `403` on an agent push; hosts beyond the limit (the oldest keep working) are not polled and show `plan_limit` |
| `max_mcp_servers` | Community 2; Pro unlimited unless capped | registering an MCP server | `402`; after a downgrade the oldest enabled servers stay active and the rest stop serving tools (nothing is deleted) |

`enterprise` ignores every limit. A value of `0` or below means unlimited. For `max_projects`,
`max_gpu_hosts` and `max_mcp_servers`, a value in `features` wins over one in `limits`, and both win
over the tier default. API keys and the first Community project are never *capability*-gated, but
on Community their counts remain capped.

`GET /admin/license/status` mirrors what enforcement will actually do, so Settings > License can
never promise more. `effective_limits` resolves `max_backends`, `max_keys` and `max_projects` to a
number or `null` (unlimited), using the same `2` / `5` / `1` defaults the `402` checks use when the
blob omits a key. `capabilities` plus `capability_labels` report all eight gate answers above, which
is what the License tab's "Active Features" checklist renders. The GPU host and MCP server limits
reach the UI through `GET /admin/ui/context` (`limits`), and `GET /admin/mcp-servers/quota` returns
`{limit, count, active, tier}` for MCP.

Self-hosted operators running many local engines on an **unlicensed** box can lift every seat quota
above, GPU hosts and MCP servers included, with `LICENCIA_COMMUNITY_UNLIMITED=true` (env, needs a
container recreate). The flag applies only while no license key is configured. A paid, expired or
revoked state (including a community *fallback* after a server rejection) stays fully enforced. It
never unlocks gated features: `sso`, `observability`, `alert_center` and the rest stay off.

## Tests

`tests/test_licensing_gate.py` (resolution rules, `403`s, `/metrics` never gated, Prometheus-only
catalog), `tests/test_obs_live_mode.py` (which observability routes belong to the live set), `tests/test_licencia_client.py`, `tests/test_licencia_lifecycle.py`,
`tests/test_licencia_entitlements.py`, `tests/test_licencia_fingerprint.py`,
`tests/test_admin_license_api.py`. `tests/conftest.py`
unlocks every gate by default (enterprise), so gating tests pin community state explicitly.
