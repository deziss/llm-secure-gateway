# Guardrail Conformance

**Added in v1.1.0.** This document states exactly which proxied paths run guardrails,
and points at the executable conformance suite that enforces it.

## The contract

With `ENABLE_GUARDRAILS=true`, **every** route that can reach an upstream model runs
the PRE_CALL input scan before the request leaves the gateway. There is no proxy
route that skips the scan while guardrails are enabled.

| Entry point | Handler | Input scan | Output scan | PII (in/out) |
|---|---|---|---|---|
| `POST /v1/messages` (Anthropic-native) | `routers/proxy.py::anthropic_messages_endpoint` | ✅ PRE_CALL | ✅ | ✅ |
| `/v1/chat/completions` & OpenAI-compat catch-all | `routers/proxy.py::_proxy_request_core` | ✅ PRE_CALL | ✅ | ✅ |
| `ANY /provider/{provider}/{path}` (flexible v2) | `routers/v2_proxy.py::dynamic_proxy` | ✅ PRE_CALL | ✅ | ✅ |
| `ANY /direct/{backend}/{path}` (direct v2) | `routers/v2_proxy.py::direct_proxy` | ✅ PRE_CALL (since 1.1.0) | ✅ | ✅ |

Non-proxy routes that never forward a prompt upstream (model lists, admin,
observability, health) are out of scope by definition.

## What changed in 1.1.0

`/direct/{backend}/{path}` had **no** input scanning before 1.1.0. The route exists
to bypass *model selection*, but it silently bypassed *content safety* too, while
the README describes scrubbing as a gateway-wide property. It was also the route
most likely to carry traffic an operator is already suspicious of — the Port Access
tab exists precisely to surface direct-to-upstream traffic.

1.1.0 runs the same `ENABLE_GUARDRAILS` PRE_CALL scan on `/direct` as on every
other proxy path (block → `400 {"error": {"message": "Guardrail violation: …"}}`).
Operators who genuinely need an unscanned escape hatch can set
`ENABLE_GUARDRAILS=false`; that is a global operator decision, audited in
`guardrail_violation` / `guardrail` audit rows like any other setting change, not a
per-route bypass that is invisible from the dashboard.

## Conformance suite

[`tests/test_guardrail_conformance.py`](../tests/test_guardrail_conformance.py)
asserts the matrix above at handler level — no server, no network:

1. **Scanner contract** — the injection payload is blocked at `medium` sensitivity,
   a benign prompt is allowed.
2. **Per-path block** — each entry point rejects the injection payload with HTTP 400
   and a guardrail-shaped detail.
3. **Per-path pass-through** — each entry point lets a benign prompt *past the
   guardrail stage*. The suite sentinel-patches the first operation that happens
   after the guardrail block, so "the request reached the pipeline" is proven by
   construction, not by absence of a rejection.
4. **Off-switch** — with `ENABLE_GUARDRAILS=false` the blocked payload reaches the
   pipeline (the scan was skipped because it was disabled, not because the route
   forgot it).
5. **Output guardrail wiring** — a source-level check that every
   `stream_with_telemetry(` call site in both proxy routers also supplies
   `output_guardrail_kwargs(`, so a newly added streaming branch cannot silently
   return unscanned completions.

The suite is a genuine regression test: reverting the `/direct` fix makes
`test_direct_proxy_blocks_injection` fail while everything else stays green.

## Related knobs

| Setting | Default | Effect |
|---|---|---|
| `ENABLE_GUARDRAILS` | `false` | Master switch for input scanning on all proxy paths |
| `GUARDRAIL_SENSITIVITY` | `medium` | `low` blocks high only, `medium` +medium, `high` +low severity |
| `GUARDRAIL_OUTPUT_ENABLED` | follows input | Assistant-output scan (stream + non-stream) |
| `GUARDRAIL_OUTPUT_ACTION` | `warn` | `block` replaces violative output with a redaction notice |
| `ENABLE_PII_MASKING` | `false` | Request-side scrubbing; response-side via `GUARDRAIL_OUTPUT_PII_MASKING` |
| `GUARDRAIL_PACKS` | `""` | Opt-in comma-separated bundled guardrail packs (or `all` / `*`) |

## Bundled guardrail packs

In addition to the built-in injection patterns and optional exemplar gate, the gateway
ships **10 zero-dependency, toggleable guardrail packs** in
`src/llm_gateway/services/guardrail_packs.py` (enabled via `GUARDRAIL_PACKS`):

1. `owasp_llm_top10` — LLM01 prompt injection, LLM02 XSS/insecure output, LLM06 sensitive info, LLM07 prompt leakage
2. `secrets_and_credentials` — cloud/API keys, tokens, DB URIs, private keys, JWTs
3. `pii_finance_health` — SSN, payment cards, IBAN, MRN/PHI, Aadhaar/PAN, passport markers
4. `prompt_injection_strict` — multi-language overrides, delimiter spoofing, chat-template tags
5. `jailbreak_adversarial` — DAN/STAN/DUDE/AIM personas, hypothetical bypasses, refusal suppression
6. `code_and_shell_safety` — destructive shell commands, reverse shells, `curl | sh`, `eval`/`exec`/pickle
7. `data_exfiltration` — markdown image beacons, webhook exfil, `.env`/`.ssh`/passwd extraction
8. `toxicity_harassment` — high-precision severe harassment, self-harm, and violence cues
9. `sql_nosql_injection` — `UNION SELECT`, stacked SQL queries, Mongo `$ne`/`$where`/`$regex` injection
10. `compliance_restricted_topics` — dangerous weapons, malware, and ransomware authoring cues

Each pack declares the phases it applies to (`pre_call`, `post_call`, `tool_args`,
`tool_output`) and runs with precompiled `re.IGNORECASE` patterns.

See [API_REFERENCE.md](API_REFERENCE.md) for the full guardrail reference and
[GATEWAY_COMPARISON.md](GATEWAY_COMPARISON.md) for how the depth compares to
other gateways.
