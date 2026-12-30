# LLM Gateway — Telemetry & OpenInference Guide

> For API usage, routing, and the Admin UI, see [USER_GUIDE.md](USER_GUIDE.md).

## 1. Enabling Telemetry

Export is **opt-in** via `ENABLE_TELEMETRY` (`false` default: in-process metrics only, nothing exported; `true`: traces → Phoenix, metrics → OTLP collector):

```bash
ENABLE_TELEMETRY=true
PHOENIX_COLLECTOR_ENDPOINT=http://phoenix:6006
OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
```

- **`docker restart` ignores env changes** — use `docker compose up -d`.
- **Never use `localhost` inside Docker** (causes `Errno 111 Connection refused` retries). Use `host.docker.internal` or the compose service name.
- Verify: `docker compose logs gateway | grep -i telemetry`

### Export Presets (v0.14.0)
Live model, GPU, and process stats can also be exported via `OBS_EXPORTERS` (`phoenix,langfuse,grafana,...`). See [docs/OBSERVABILITY.md#environment-variables](docs/OBSERVABILITY.md#environment-variables) for all `OBS_*` variables.

---

## 2. Phoenix Configuration & Auth

```yaml
services:
  gateway:
    environment:
      - PHOENIX_COLLECTOR_ENDPOINT=http://host.docker.internal:6006
      - OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
      - PHOENIX_API_KEY=${PHOENIX_API_KEY:-}
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

Set `PHOENIX_API_KEY=your-phoenix-api-key` in `.env`. On `401` errors, use `phoenix.otel.register()` with `headers` and remove any duplicate unauthenticated OTLP exporter.

---

## 3. Multi-Tenant Project Isolation

Arize Phoenix assigns traces to projects using the **root span's** `openinference.project.name` (`gateway-<owner_id>-<provider>`). Ambient FastAPI middleware or incoming W3C `traceparent` headers would otherwise attach tenant spans under the global `llm-gateway` project.

**Gateway solution:**
1. Pass `context=trace.Context()` to strip ambient parent context.
2. Create tenant roots via `PhoenixTraceManager.start_root_span(owner_id, backend_name, span_name)`.
3. Omit `FastAPIInstrumentor`.

```python
span = PhoenixTraceManager.start_root_span(
    owner_id=owner_id, backend_name=provider, span_name="llm_request"
)
with trace.use_span(span):
    child_span = tenant_tracer.start_span("tool_call")
```

**Toggle project separation:**
- **Env**: `PHOENIX_PROJECT_PER_TENANT=true` (`false` routes all to `llm-gateway`).
- **Admin UI**: `/admin/observability` → Integrations → Arize Phoenix → **"Separate project per gateway project and provider"** (takes effect immediately, no restart).

### Cross-Platform Multi-Tenancy

| Platform | Grouping Model | Gateway Integration | Project / Tenant Views |
| :--- | :--- | :--- | :--- |
| **Arize Phoenix / AX** | `openinference.project.name` on root span resource | Per-tenant `TracerProvider` caching / managed span processor | Separate workspaces (`gateway-<owner>-<provider>`) |
| **Langfuse** | API key pair (`pk-lf-...` / `sk-lf-...`); metadata within project | Emits `user.id` (= `owner.id`), `metadata` (`provider`, `backend.url`, `backend.type`, `model`), `tags` | Separate API keys or filter by `user.id` / `owner.id` |
| **OpenObserve** | Orgs (`ZO_ORG`), streams (`stream-name: gateway_<tenant>`), or attributes | OTLP traces with Basic Auth and `owner.id`, `provider`, `model` | SQL queries or per-tenant `ZO_ORG` for RBAC |
| **Grafana Tempo** | `X-Scope-OrgID` header or TraceQL attribute filter | OTLP traces with `owner.id` / `provider` tags | TraceQL queries & `$owner` / `$owner_id` variables |

**Query examples:**
```sql
-- OpenObserve
SELECT trace_id, duration, span_kind, "llm.model_name"
FROM "default" WHERE "owner.id" = 'anshu' ORDER BY start_time DESC
```
```traceql
# Grafana Tempo
{ .owner.id = "anshu" && .openinference.span.kind = "LLM" }
{ .owner.id = "anshu" && status = error }
```

---

## 4. OpenInference Span Attributes

| Attribute | Description | Example |
| :--- | :--- | :--- |
| `openinference.span.kind` | Span type | `LLM` |
| `llm.model_name` | Model name | `llama3.2:latest` |
| `llm.input_messages` | Input messages (JSON array) | `[{"role":"user","content":"Hello"}]` |
| `llm.output_messages` | Output messages (JSON array) | `[{"role":"assistant","content":"Hi!"}]` |
| `llm.invocation_parameters` | Model parameters | `{"temperature": 0.7}` |
| `llm.token_count.prompt` | Input tokens | `150` |
| `llm.token_count.completion` | Output tokens | `50` |
| `llm.token_count.total` | Total tokens | `200` |
| `owner.id` | Tenant identifier | `test-user-v3` |
| `backend.name` | Backend name | `ollama` |
| `backend.url` | Backend URL | `http://192.0.2.25:11434` |

### Code Components

| File | Symbol | Purpose |
| :--- | :--- | :--- |
| `telemetry.py` | `setup_telemetry()` | Initialize OpenTelemetry, Phoenix tracing, and metrics |
| `telemetry.py` | `PhoenixTraceManager` | Per-tenant tracer management and project isolation |
| `telemetry.py` | `stream_with_telemetry()` | Parse streaming responses, capture output and tokens |
| `telemetry.py` | `record_request_metrics()` | Record metrics with token counts |
| `v2_proxy.py` | `direct_proxy()` | Traced direct routing |
| `v2_proxy.py` | `dynamic_proxy()` | Traced dynamic routing |

---

## 5. Verification

```bash
# Direct chat request
curl -X POST http://localhost:6130/direct/ollama/api/chat \
  -H "X-API-Key: YOUR_GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "mistral", "messages": [{"role": "user", "content": "Hello!"}], "stream": false}'

# Native Anthropic /v1/messages (Claude Code / Cursor)
curl -X POST http://localhost:6130/v1/messages \
  -H "x-api-key: YOUR_GATEWAY_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model": "claude-3-7-sonnet", "max_tokens": 1024, "messages": [{"role": "user", "content": "Hello via Claude Code!"}], "stream": true}'
```

Anthropic traces appear under `gateway-{owner}-{backend}` with root span `anthropic_messages`, token metrics, TTFT, and `agent.client` (`claude_code` or `cursor`). View traces at `http://localhost:6006` → **Traces**.

```bash
docker logs llm-gateway-v3-gateway-1 | grep "401"
docker logs llm-gateway-v3-gateway-1 | grep -i "phoenix\|tracer"
```

---

## 6. Fallbacks & Performance

- **Unreachable OTLP endpoint**: Automatically falls back to console exporter.
- **Response parsing**: Handles SSE (`data: {"choices":[{"delta":{"content":"..."}}]}`), JSON (`{"message":{"content":"..."}}`), and raw fallback (`output.value`).
- **Overhead**: Output truncated to 10,000 chars; non-blocking stream parsing adds ~1–2ms per chunk.

---

## 7. Troubleshooting

| Issue | Cause | Solution |
| :--- | :--- | :--- |
| `401 Invalid Token` | Exporter missing auth headers | Use `phoenix.otel.register()` with `headers` |
| Kind shows `"unknown"` | Missing `openinference.span.kind` | Set as first attribute on root span |
| Separate traces | No parent-child link | Create root span with `start_as_current_span` |
| Wrong project name | FastAPI auto-instrumentation | Disable `FastAPIInstrumentor` |
| Empty `output.value` | Non-SSE backend format | Check backend response format |
| No token counts | Backend omits usage in stream | Some backends require `stream=false` |
| `500 Upstream Err` (<50ms, 0 tokens) | Upstream socket abort (Unicode, thinking history, keepalive) | Gateway escapes JSON (`ensure_ascii=True`) and sanitizes history; check upstream health |
| Admin tables empty rows | Stale browser cache | Hard refresh (`Ctrl+Shift+R`) for updated `?v={{ asset_v }}` bundle |
