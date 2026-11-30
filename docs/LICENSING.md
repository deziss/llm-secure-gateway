# Licensing (Licencia)

The gateway is licensed through **Licencia**: it posts its hardware fingerprint to a licensing
server, gets back a tier plus an entitlements blob, and caches the answer as an offline lease. No
key at all is a supported state — that is **Community**, and it is the default.

Licensing is decided in one place, `src/llm_gateway/licensing/gate.py`, from the state kept in
`licensing/client.py`. Everything else asks `capability(name)`.

## Tiers

| Tier | Where it comes from | Behaviour |
| :--- | :--- | :--- |
| `community` | `LICENCIA_API_KEY` or the license key missing, or a key the licensor rejects | free; every gate below off, seat quotas at their small defaults |
| `pro` | paid key validated online | every gate below on by default |
| `enterprise` | paid key validated online | every gate on, seat quotas ignored |

## Capability gates

| Capability | What it unlocks | Gated surfaces | Community behaviour |
| :--- | :--- | :--- | :--- |
| `observability` | Models/Groups/GPUs/Gateway tabs, live + history + traces, the collection poller | whole `/admin/observability/*` API (reads included); poller work | page renders a license-locked upgrade screen (links to Settings > License), nav link hidden, poller idles |
| `alert_center` | alert rules, incidents, notification providers (webhook, SMTP, Com0) | whole `/admin/alerts` and `/admin/notifications` APIs; `alert_tick` in the poller | Alert Center panel shows itself unavailable, rules cannot be read or changed, no alerts fire |
| `integrations` | export catalog (Phoenix, Langfuse, OTLP, …) | `PUT/DELETE /admin/observability/integrations/{name}`, enable and test | the catalog degrades to the Prometheus card with `"gated": true`; env-configured OTLP keeps working |
| `registration` | self-service sign-up | `POST /auth/register`, `GET /auth/register` | sign-up page redirects to sign-in; API answers `403` |
| `invites` | minting / revoking invite codes | `POST /admin/invites`, `DELETE /admin/invites/{code}` | listing invites stays open, writes answer `403` |
| `projects` | project (owner) create, rename, delete, permission edits | `POST/PATCH/DELETE /admin/projects` (`/admin/owners` alias included), permission routes | existing projects keep working and stay readable; writes answer `403` |

A gate that is off answers `403` whose `detail` inlines the capability label, the current plan and
**Settings > License & Subscription**; write actions surface that text in their failure toast, so
the operator is told where to fix it rather than seeing a generic error. The poller re-reads its
two gates every tick, so activating or downgrading a key takes effect without a restart.

`integrations` only answers separately while `observability` is on: the integrations API sits under
the `/admin/observability` prefix, so lock the catalog alone and `GET /integrations` degrades to
the Prometheus card (`"gated": true`), while locking observability too makes the whole prefix
answer `403`. `/metrics` lives on its own router and is unaffected either way.

## Never gated

- Proxy traffic and every client-facing endpoint (`/v1/*`, `/api/*`, `/messages`).
- `GET /metrics` and the Prometheus card in the integrations UI — pull scraping is configured by
  env (`OBS_*`), not by a license.
- Virtual API keys, model servers, routes, guardrails, audit log, dashboard (no capability gate;
  Community seat quotas still apply, see below).
- Sign-in, password reset, and admin-created users (`POST /admin/users`) — a locked gateway is
  always usable by the people already in it.
- The license endpoints themselves: `GET /admin/license/status`, `POST /admin/license/refresh`,
  `POST /admin/license/upgrade`, `POST /admin/license/deactivate`. A gateway can always be
  activated, including from Community or an expired lease.

## How a gate is resolved

Per capability, in order:

1. `enterprise` → on.
2. The capability is named in the license's `entitlements.features` blob → that boolean.
3. `pro` → on.
4. `community` → off.

So an operator provisions any combination per customer from the licensor — `"features":
{"invites": false, "observability": true}` on a community key works — without a gateway release.
Two rules fail closed: an unknown capability name is always off (a typo must not open a gate),
and if the licensing layer itself raises, the answer is off. The licensing layer can never take
proxying down.

## Activation

| Variable | Default | Notes |
| :--- | :--- | :--- |
| `LICENCIA_URL` | `https://licencia.deziss.com` | only change for a self-hosted licensor |
| `LICENCIA_API_KEY` | — | provider credential; without it the gateway never contacts the licensor |
| `LICENCIA_LICENSE_KEY` | — | optional seed key; the Upgrade UI stores the key in the DB instead |
| `LICENCIA_LEASE_FILE` | `/tmp/gateway_license_lease.json` | offline-lease cache path |

Activate from **Settings > License & Subscription > Upgrade plan**: the key is validated online
strictly (no lease fallback), on success it is saved to `SystemSettings` and survives restarts, on
failure the previous key and tier are restored. The seat is pinned to a SHA-256 fingerprint of
`hostname:MAC`, shown in the dialog as *Hardware fingerprint for activation*. On shutdown the
gateway calls `deactivate` to release the seat.

## Check-ins and the offline lease

A background loop re-validates on the interval the **server** reports (`checkInInterval` hours — a
plan configured for 24 h is checked once a day; the gateway falls back to 6 h when a response
omits the field, and never below 1 h). A server-side change to that interval is picked up on the
next check, not at boot. Every successful check rewrites `LICENCIA_LEASE_FILE`.

| Licencia reply | Effect |
| :--- | :--- |
| `200` + `valid: true` | state updated, lease cached |
| `200` + `valid: false`, or any other `4xx` | lease file **deleted**, plan drops to community — a revoked key can never be resurrected offline |
| `429` | transient: the cached lease is kept |
| `5xx`, timeout, DNS/refused | transient: the cached lease is kept |
| no key / no API key configured | community, with the reason in `last_error` |

While the licensor is unreachable, an offline lease stays valid until `leaseExpiresAt` plus
`onlineGracePeriod` (Licencia default 168 h). `LicenseState.last_error` records why a validation
or upgrade failed — missing credentials and a server rejection are deliberately distinguishable.

## Quotas are a separate mechanism

Seat quotas come from `entitlements.limits` and answer `402`, not `403`, so they are a different
answer from a gate: `max_backends` (default 2 on community) when adding a model server, `max_keys`
(default 5 on community) when minting or rotating a virtual API key. `enterprise` ignores limits;
`0` means unlimited. So API keys are never *capability*-gated, but on Community the global key
count is still capped.

Self-hosted operators running many local engines on an **unlicensed** box can lift just these two
seat quotas with `LICENCIA_COMMUNITY_UNLIMITED=true` (env, needs a container recreate). The flag
applies only while no license key is configured — a paid, expired or revoked state (including a
community *fallback* after a server rejection) stays fully enforced — and it never unlocks gated
features.

## Tests

`tests/test_licensing_gate.py` (resolution rules, `403`s, `/metrics` never gated, Prometheus-only
catalog), `tests/test_licencia_client.py`, `tests/test_licencia_lifecycle.py`,
`tests/test_licencia_entitlements.py`, `tests/test_admin_license_api.py`. `tests/conftest.py`
unlocks every gate by default (enterprise), so gating tests pin community state explicitly.
