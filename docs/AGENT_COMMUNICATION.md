# Agent-to-Agent Communication & Payload Lineage

This document defines the **agent-to-agent data transfer, latency decomposition, integrity verification, artifact offload, and lineage chaining** contract (`src/llm_gateway/observability/transfers.py`).

> **Relationship to existing agent observability:** Run, step, and handoff correlation already lives in [`src/llm_gateway/observability/agents.py`](../src/llm_gateway/observability/agents.py), which tracks explicit headers (`x-llm-gateway-run-id`, `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, `x-llm-gateway-session-id`) and `VALID_SPAN_KINDS` including `"handoff"`. `transfers.py` extends handoff spans with separated latency dimensions, SHA-256 payload verification, artifact references for large datasets, and strict lineage chaining.

---

## Transfer Lifecycle & Separated Latency Dimensions

A single "handoff latency" number hides whether a delay came from slow JSON encoding, network congestion, worker starvation, or schema/integrity checks. Every transfer records **six separate latency dimensions**:

```mermaid
sequenceDiagram
    participant S as Sender Agent
    participant Q as Transport / Queue
    participant R as Receiver Agent

    Note over S: 1. serialization_ms (encode + canonicalize + SHA-256)
    S->>Q: Dispatch envelope (inline payload or artifact ref)
    Note over Q: 2. transfer_ms (wire / IPC transport)
    Note over Q: 3. queue_wait_ms (time buffered before worker pickup)
    Q->>R: Deliver envelope to worker
    Note over R: 4. deserialization_ms (parse / decode / fetch artifact)
    Note over R: 5. validation_ms (SHA-256 check, schema, lineage, epoch)
    Note over R: 6. processing_ms (receiver agent work)
```

| Field | Unit | What It Measures | Typical Root Cause When High |
|---|---|---|---|
| `serialization_ms` | `ms` | Encoding payload to canonical wire format and computing SHA-256 (plus artifact upload time when offloaded) | Oversized inline payloads, slow serializer, un-offloaded binary/table blobs |
| `transfer_ms` | `ms` | Network, HTTP, gRPC, or IPC transit time from sender dispatch to broker/receiver ingress | Cross-region hops, TLS handshake churn, bandwidth saturation |
| `queue_wait_ms` | `ms` | Time spent waiting in broker, channel, or worker queue before receiver begins handling | Receiver concurrency saturation, head-of-line blocking, noisy neighbor |
| `deserialization_ms` | `ms` | Decoding envelope/payload and resolving any referenced artifact body | Large payload parsing, cold artifact-store fetch, decompression overhead |
| `validation_ms` | `ms` | Recomputing SHA-256 digest, checking schema, verifying `parent_message_id` lineage, and checking `context_epoch` | Strict deep-schema validation, remote registry lookups |
| `processing_ms` | `ms` | Receiver's own execution time after validation passes (excluding downstream child transfers) | Slow tool call, LLM inference latency, CPU-bound post-processing |

> **Accounting note:** Record `end_to_end_ms` separately from the six components. Because streaming, pipelining, or concurrent artifact fetches can overlap in async runtimes, `end_to_end_ms` may be less than or greater than the naive sum of dimensions (clock skew across hosts must also be noted when computing `transfer_ms`).

---

## SHA-256 Payload Hash Verification

Every agent-to-agent transfer is integrity-protected with **SHA-256**.

### Verification Flow

1. **Sender side (before dispatch):**
   - Canonicalize the payload bytes (deterministic key ordering, UTF-8 encoding, no insignificant whitespace for JSON; raw bytes for binary artifacts).
   - Compute `payload_sha256 = sha256(canonical_bytes).hexdigest()`.
   - Record `payload_bytes` and `payload_sha256` on the transfer envelope.
2. **Receiver side (before processing):**
   - Recompute `actual_sha256` from the received inline payload bytes—or the downloaded artifact bytes if offloaded.
   - Compare in constant time against `payload_sha256`.
   - Record `hash_verified: true | false` in the validation stage.
3. **On mismatch:**
   - **Never silently pass corrupted data to `processing`.**
   - Reject/fail closed (or quarantine the envelope for forensic inspection if policy enables quarantine).
   - Emit a `payload_hash_mismatch` critical corruption alert with both `expected_sha256` and `actual_sha256`.

---

## Artifact Reference Pattern for Large Datasets

Passing large tables, RAG bundles, logs, or raw JSON blobs inline inside prompts or message envelopes wastes tokens, increases `serialization_ms` and `queue_wait_ms`, and raises corruption/truncation risk.

When a payload exceeds the configured inline threshold (e.g., `TRANSFER_INLINE_MAX_BYTES`), the sender stores the immutable body in an artifact store and transmits a **lightweight artifact reference** in the envelope instead:

```json
{
  "message_id": "msg_01J9XK2M...",
  "trace_id": "trc_01J9XK0A...",
  "parent_message_id": "msg_01J9XK1F...",
  "context_epoch": 4,
  "sender_agent": "retrieval-agent",
  "receiver_agent": "pricing-analyst",
  "payload_mode": "artifact_ref",
  "artifact": {
    "artifact_id": "art_8f2a9c10",
    "uri": "s3://gateway-artifacts/tenant-a/art_8f2a9c10.parquet",
    "content_type": "application/vnd.apache.parquet",
    "size_bytes": 4182016,
    "sha256": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
    "schema_version": "pricing_table.v2",
    "ttl_seconds": 3600,
    "tenant_scope": "project:proj_123"
  },
  "latency_ms": {
    "serialization_ms": 11.4,
    "transfer_ms": 2.1,
    "queue_wait_ms": 4.8,
    "deserialization_ms": 18.7,
    "validation_ms": 3.2,
    "processing_ms": 142.0
  }
}
```

### Artifact Rules

- **Immutable & content-addressed:** Artifacts are write-once; overwriting an existing `artifact_id` is forbidden.
- **Scoped access:** Receiving agent must verify `tenant_scope` matches its run/project before fetching—artifact refs must never enable cross-tenant reads.
- **Full verification on read:** Receiver validates `size_bytes` and `sha256` after reading the artifact body, not just the envelope metadata.
- **Bounded retention:** Every artifact carries `ttl_seconds` so temporary datasets expire cleanly; expired reads fail loudly with `artifact_missing_or_expired`.

---

## Lineage Chaining

Every transfer envelope carries four mandatory lineage fields linking individual messages into a verifiable directed acyclic graph (DAG) tied to the context epoch (see [`CONTEXT_INTEGRITY.md`](CONTEXT_INTEGRITY.md)).

| Field | Type | Purpose |
|---|---|---|
| `message_id` | `string` (unique) | Globally unique identifier for this specific transfer/message |
| `trace_id` | `string` | Shared identifier spanning the entire user request or multi-agent run |
| `parent_message_id` | `string \| null` | `message_id` of the upstream message that caused this transfer (`null` only for the root message) |
| `context_epoch` | `int` | Exact verified `FactRegistry` / compaction epoch the payload was derived from |

### Lineage Invariants

```mermaid
flowchart LR
    M1["msg_001\nparent: null\nepoch: 2\n(orchestrator)"]
    M2["msg_002\nparent: msg_001\nepoch: 2\n(retrieval-agent)"]
    M3["msg_003\nparent: msg_001\nepoch: 3\n(compactor -> verified)"]
    M4["msg_004\nparent: msg_002\nepoch: 3\n(pricing-analyst)"]

    M1 --> M2
    M1 --> M3
    M2 --> M4
    M3 -.->|"advances context_epoch"| M4
```

- **Root uniqueness:** Only the initiating message in a `trace_id` may have `parent_message_id: null`.
- **No orphans or cycles:** Every non-null `parent_message_id` must exist within the same `trace_id`, and following parent links must terminate at the root.
- **Epoch monotonicity:** A child message should carry `context_epoch >= parent.context_epoch` (unless explicitly performing historical replay). Reading facts from a superseded epoch triggers a `stale_context_epoch` warning or rejection.
- **End-to-end auditability:** Combining `trace_id` + `parent_message_id` + `context_epoch` + `payload_sha256` reconstructs which agent produced which exact bytes from which verified state at every hop.

---

## Corruption & Transfer Alerts

When integrity, lineage, or latency invariants fail, `transfers.py` emits structured alerts compatible with the gateway's alerting pipeline.

| Alert Code | Trigger Condition | Default Severity | Action / Remediation |
|---|---|---|---|
| `payload_hash_mismatch` | Recomputed `sha256` ≠ declared `payload_sha256` (inline or artifact) | `critical` | Fail closed; reject/quarantine message; inspect transport, proxy mutation, or artifact store |
| `payload_malformed` | Deserialization failure, truncation (`actual_bytes != size_bytes`), or schema validation error | `critical` | Reject message; log `message_id`, content type, and schema version |
| `artifact_missing_or_expired` | Referenced `artifact_id` not found, TTL expired, or unauthorized `tenant_scope` | `critical` | Fail closed; never substitute empty payload; check retention TTL and ACLs |
| `lineage_broken` | Non-root `parent_message_id` missing, cross-trace reference, or cycle detected | `warning` / `critical` | Flag trace as incomplete/suspect; audit message propagation headers |
| `stale_context_epoch` | Transfer references a `context_epoch` older than the active verified epoch for mutable facts | `warning` | Re-sync against current `FactRegistry` epoch before mutating downstream state |
| `transfer_latency_anomaly` | Sustained spike in any separated dimension (`queue_wait_ms`, `transfer_ms`, `serialization_ms`, `validation_ms`) | `warning` | Isolate the offending stage (e.g., offload inline blob if `serialization_ms` dominates, scale receivers if `queue_wait_ms` dominates) |

### Alert Payload Shape

```json
{
  "alert_type": "payload_hash_mismatch",
  "severity": "critical",
  "trace_id": "trc_01J9XK0A...",
  "message_id": "msg_01J9XK2M...",
  "parent_message_id": "msg_01J9XK1F...",
  "context_epoch": 4,
  "sender_agent": "retrieval-agent",
  "receiver_agent": "pricing-analyst",
  "expected_sha256": "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
  "actual_sha256": "d4735e3a265e16eee03f59718b9b5d03019c07d8b6c51f90da3a666eec13ab35",
  "payload_mode": "artifact_ref",
  "action_taken": "transfer_rejected_fail_closed",
  "timestamp": "2026-12-29T11:08:44Z"
}
```
