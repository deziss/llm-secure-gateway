# Agent-to-Agent Communication & Payload Lineage

Contract for transfer latency decomposition, SHA-256 verification, artifact offload, and lineage chaining (`src/llm_gateway/observability/transfers.py`).

> Extends run/handoff tracking in [`agents.py`](../src/llm_gateway/observability/agents.py) (`x-llm-gateway-run-id`, `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, `x-llm-gateway-session-id`; `VALID_SPAN_KINDS` includes `"handoff"`).

## Separated Latency Dimensions

```mermaid
sequenceDiagram
    participant S as Sender
    participant Q as Transport / Queue
    participant R as Receiver
    Note over S: 1. serialization_ms
    S->>Q: Envelope (inline or artifact_ref)
    Note over Q: 2. transfer_ms · 3. queue_wait_ms
    Q->>R: Deliver
    Note over R: 4. deserialization_ms · 5. validation_ms · 6. processing_ms
```

| Field | Unit | Measures | Common Root Cause |
|---|---|---|---|
| `serialization_ms` | `ms` | Encode + canonicalize + SHA-256 (+ artifact upload) | Oversized inline payload, slow serializer |
| `transfer_ms` | `ms` | Wire / IPC transit to ingress | Cross-region hops, TLS churn, bandwidth |
| `queue_wait_ms` | `ms` | Wait in broker/worker queue | Worker saturation, head-of-line blocking |
| `deserialization_ms` | `ms` | Decode envelope + fetch artifact | Large parse, cold artifact store |
| `validation_ms` | `ms` | SHA-256, schema, `parent_message_id`, `context_epoch` | Deep schema check, remote registry |
| `processing_ms` | `ms` | Receiver work (excl. child transfers) | Slow tool/LLM call, CPU work |

Record `end_to_end_ms` separately: async overlap can make it differ from the sum (note clock skew for `transfer_ms`).

## SHA-256 Verification

1. **Sender:** canonicalize bytes (deterministic sorted JSON UTF-8 or raw binary), compute `payload_sha256`, record `payload_bytes` + `payload_sha256`.
2. **Receiver:** recompute `actual_sha256` from received inline or fetched artifact bytes; compare constant-time; set `hash_verified`.
3. **Mismatch:** fail closed (reject or quarantine — never pass to `processing`); emit `payload_hash_mismatch` (`critical`) with both digests.

## Artifact Reference Offload

Payloads over `TRANSFER_INLINE_MAX_BYTES` are written to an immutable artifact store and referenced by envelope:

```json
{
  "message_id": "msg_01J9XK2M...", "trace_id": "trc_01J9XK0A...",
  "parent_message_id": "msg_01J9XK1F...", "context_epoch": 4,
  "sender_agent": "retrieval-agent", "receiver_agent": "pricing-analyst",
  "payload_mode": "artifact_ref",
  "artifact": {
    "artifact_id": "art_8f2a9c10",
    "uri": "s3://gateway-artifacts/tenant-a/art_8f2a9c10.parquet",
    "content_type": "application/vnd.apache.parquet", "size_bytes": 4182016,
    "sha256": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
    "schema_version": "pricing_table.v2", "ttl_seconds": 3600, "tenant_scope": "project:proj_123"
  },
  "latency_ms": {
    "serialization_ms": 11.4, "transfer_ms": 2.1, "queue_wait_ms": 4.8,
    "deserialization_ms": 18.7, "validation_ms": 3.2, "processing_ms": 142.0
  }
}
```

Rules: **write-once / content-addressed**, verify `tenant_scope` before fetch (no cross-tenant reads), validate `size_bytes` + `sha256` on read, bounded `ttl_seconds` (expired → `artifact_missing_or_expired`).

## Lineage Chaining

Ties every message into a verifiable DAG pinned to [`CONTEXT_INTEGRITY.md`](CONTEXT_INTEGRITY.md)'s epoch:

| Field | Type | Purpose |
|---|---|---|
| `message_id` | `string` | Globally unique transfer ID |
| `trace_id` | `string` | Shared ID across request/run |
| `parent_message_id` | `string \| null` | Upstream message (`null` for root only) |
| `context_epoch` | `int` | Verified `FactRegistry` / compaction epoch |

```mermaid
flowchart LR
    M1["msg_001 (root, epoch 2)"] --> M2["msg_002 (retrieval, epoch 2)"]
    M1 --> M3["msg_003 (compactor, epoch 3)"]
    M2 --> M4["msg_004 (pricing-analyst, epoch 3)"]
    M3 -.->|"advances epoch"| M4
```

Invariants: single root per `trace_id`; no orphans/cycles (all `parent_message_id` resolve inside same `trace_id`); monotonic `context_epoch >= parent.context_epoch` (unless historical replay).

## Alerts

| Alert Code | Trigger | Severity | Action |
|---|---|---|---|
| `payload_hash_mismatch` | Recomputed `sha256` ≠ declared | `critical` | Fail closed; reject/quarantine |
| `payload_malformed` | Decode fail, size mismatch, schema error | `critical` | Reject; log ID, type, schema |
| `artifact_missing_or_expired` | Not found, TTL expired, bad `tenant_scope` | `critical` | Fail closed; never substitute empty |
| `lineage_broken` | Missing parent, cross-trace ref, cycle | `warning`/`critical` | Flag trace; audit headers |
| `stale_context_epoch` | Older than active verified epoch | `warning` | Re-sync against `FactRegistry` |
| `transfer_latency_anomaly` | Sustained spike in any dimension | `warning` | Isolate slow stage (offload/scale) |

```json
{
  "alert_type": "payload_hash_mismatch", "severity": "critical",
  "trace_id": "trc_01J9XK0A...", "message_id": "msg_01J9XK2M...",
  "parent_message_id": "msg_01J9XK1F...", "context_epoch": 4,
  "sender_agent": "retrieval-agent", "receiver_agent": "pricing-analyst",
  "expected_sha256": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
  "actual_sha256": "d4735e3a265e16eee03f59718b9b5d03019c07d8b6c51f90da3a666eec13ab35",
  "payload_mode": "artifact_ref", "action_taken": "transfer_rejected_fail_closed",
  "timestamp": "2026-12-29T11:08:44Z"
}
```
