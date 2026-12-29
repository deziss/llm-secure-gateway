# Context Integrity Engine

The **Context Integrity Engine** (`src/llm_gateway/context_intelligence/`) protects exact facts, numbers, entity bindings, and provenance during context compaction—especially in **hybrid compaction** where an LLM summarizes middle conversation history while keeping recent turns and system instructions intact.

> **Relationship to existing compaction:** Tier 2 epoch-pinned structured compaction lives in [`src/llm_gateway/context/compactor.py`](../src/llm_gateway/context/compactor.py) (`VALID_MODES` includes `"compact"` and `"hybrid"` in [`src/llm_gateway/context/settings.py`](../src/llm_gateway/context/settings.py)). The Context Integrity Engine wraps compaction with typed segmentation, an immutable versioned fact registry, five deterministic validators, fail-closed reporting, and CAS-coordinated atomic epoch commits.

---

## Why Hybrid Compaction Needs Integrity Verification

Free-form or LLM-assisted summarization frequently compresses tokens accurately in prose while introducing silent factual corruption:

- **Before compaction:**
  - `Product A costs $120.00 (SKU-101).`
  - `Product B costs $240.00 (SKU-202).`
- **Silent swap after compaction:**
  - `Product A costs $240.00 and Product B costs $120.00.`

A naive token or JSON-schema check passes because both prices still appear and the summary looks fluent. The Context Integrity Engine eliminates this failure class by:

1. Classifying context into **typed segments** before compaction.
2. Extracting critical values and entity bindings into an **immutable, versioned `FactRegistry`** with **`SourceRef`** provenance.
3. Replacing fragile prose restatements with **compact reference pointers** (e.g., `[[fact:F-0042@v1]]`).
4. Running **five deterministic validators** (zero LLM-as-a-judge on the critical path).
5. Committing the new epoch via a **Compare-And-Swap (CAS) `AtomicCompactionCoordinator`**, failing closed on any critical violation.

---

## Typed Context Segments

Every item entering the compaction pipeline is classified into one of eleven typed segments. Each type carries an explicit compaction policy so high-risk content is never flattened into ambiguous prose.

| Segment Type | What It Holds | Compaction Policy | Integrity Requirement |
|---|---|---|---|
| `conversation` | General user/assistant dialogue without structured claims | Summarizable (LLM or heuristic) | Must preserve intent without introducing unregistered facts |
| `instruction` | System/developer prompts, policies, safety constraints | **Pinned verbatim** (never compacted) | Byte-identical prefix for prompt correctness & vLLM APC safety |
| `structured_data` | JSON payloads, CSV/Markdown tables, schemas, key-value records | Schema-preserving or pointerized | Row/column and key/value bindings verified |
| `numerical_fact` | Prices, quantities, percentages, dates, budgets, SLA thresholds | **Registry-extracted + pointerized** | Exact `Decimal` value, sign, unit/currency, and precision |
| `entity_relationship` | Subject–predicate–object triples (e.g., `Product A` → `price` → `$120.00`) | **Registry-extracted + pointerized** | Prevents entity/value swaps and inverted relations |
| `rag_evidence` | Retrieved document chunks, citations, knowledge-base passages | Pointerized with `SourceRef` | Must retain chunk/document provenance and version |
| `tool_output` | Raw API, SQL, search, or MCP tool results | Clearable after fact extraction (`clear_tools`) | Extracted facts remain pinned in registry after raw blob clears |
| `decision` | Explicit agreements, architectural choices, approvals | Preserved verbatim or structured list | Cannot flip polarity (approved vs. rejected) or drop qualifiers |
| `code` | Source snippets, patches, commands, diffs, config blocks | Preserved or artifact-referenced | Exact symbols, paths, literals, and line semantics |
| `error` | Exceptions, stack traces, failed assertions, status codes | Preserved with resolution linkage | Exact error code/type and unresolved vs. resolved state |
| `agent_state` | Goal, plan step, epoch, active handoff variables, locks | **Structured & versioned** | Verified on epoch commit and cross-agent handoff |

---

## Immutable Versioned `FactRegistry`

The `FactRegistry` is the canonical, append-only store of extracted facts for a session or run. Entries are **never mutated in place**.

### `active` vs. `superseded` Lifecycle

When a fact changes (for example, a user updates `Product A`'s price from `$120.00` to `$135.00`):

1. Version `v1` (`F-0042@v1`, value `Decimal("120.00")`) transitions from `status: "active"` to `status: "superseded"`, recording `superseded_by: "F-0042@v2"`.
2. Version `v2` (`F-0042@v2`, value `Decimal("135.00")`) is appended as `status: "active"`, recording `supersedes: "F-0042@v1"`.
3. Historical references remain auditable, while new compaction output and active reasoning **must resolve to `active` versions** (references to `superseded` entries fail referential validation unless explicitly marked historical).

```json
{
  "fact_id": "F-0042",
  "version": 2,
  "status": "active",
  "segment_type": "numerical_fact",
  "entity": "Product A",
  "attribute": "unit_price",
  "value": "135.00",
  "unit": "USD",
  "supersedes": "F-0042@v1",
  "superseded_by": null,
  "source_ref": {
    "source_kind": "message",
    "source_id": "msg_019",
    "segment_id": "seg_084",
    "turn_index": 12,
    "span": [18, 49],
    "sha256": "9c2e...a41b"
  },
  "created_epoch": 3
}
```

### `SourceRef` Provenance

Every fact carries a `SourceRef` pinning it to its exact origin:

| Field | Description |
|---|---|
| `source_kind` | Origin type (`message`, `tool_output`, `rag_chunk`, `artifact`, `derived_calc`, `agent_handoff`) |
| `source_id` | Stable identifier of the message, tool call, document chunk, or artifact |
| `segment_id` | Typed segment identifier created during pre-compaction classification |
| `turn_index` | Conversation turn index (if applicable) |
| `span` | Optional `[start, end]` character or byte offsets inside the source |
| `sha256` | Digest of the exact source excerpt used to derive the fact |

### Compact Reference Pointers

During compaction, verbose numerical tables and entity assertions are emitted as compact, parseable pointers instead of re-typed prose:

- **Fact pointer:** `[[fact:F-0042@v2]]` (resolves deterministically to `Product A unit_price = 135.00 USD`).
- **Evidence pointer:** `[[src:rag_chunk:doc-7#c3]]` (links a claim back to its exact `SourceRef`).
- **Artifact pointer:** `[[artifact:art_8f2a...]]` (references offloaded large datasets; see [`AGENT_COMMUNICATION.md`](AGENT_COMMUNICATION.md)).

Benefits: saves prompt tokens, keeps values immune to LLM paraphrasing drift, and allows deterministic regex/AST verification before committing a compacted epoch.

---

## Five Deterministic Validators

Every compaction candidate passes through five deterministic validators before it can become the active context. All numerical checks use Python `decimal.Decimal` — **never IEEE-754 `float`**.

| # | Validator | What It Checks | Example Failure Caught |
|---|---|---|---|
| 1 | **Numerical Validator (`Decimal`)** | Exact equality of numeric value, sign, currency/unit, scale/precision, and configured tolerance (default `0` exact) against `FactRegistry` | `$120.00` rounded to `$120`, `-15%` flipped to `+15%`, `USD` swapped to `EUR`, float rounding drift (`0.1 + 0.2 != 0.3`) |
| 2 | **Relationship Validator** | Entity–attribute–value triple integrity: ensures each attribute and value remains attached to the correct entity and predicate polarity | **Product A/B price swap** (`Product A` bound to `$240.00` instead of `$120.00`), owner/role inversion |
| 3 | **Referential Validator** | Every compact pointer (`[[fact:...]]`) and `SourceRef` exists in the registry, has no dangling target, matches tenant/session scope, and resolves to `active` (not `superseded`) state | Dangling `[[fact:F-9999@v1]]`, stale reference to superseded `F-0042@v1` |
| 4 | **Calculation Validator** | Recomputes derived expressions (sums, subtotals, tax, deltas, percentage changes, averages, ratios) using `Decimal` and compares against claimed results | Summary claims `Total = $390.00` when `120.00 + 240.00 = 360.00` |
| 5 | **Fail-Closed `IntegrityReport` & Alerting** | Aggregates all validator results into an immutable `IntegrityReport`. **Any `critical` violation rejects the compaction commit**, preserves the previous valid epoch, and emits a structured critical alert | Pipeline refuses to commit a corrupted hybrid summary and alerts operators |

### Fail-Closed `IntegrityReport` & Critical Alert Format

```json
{
  "report_id": "ir_01J...",
  "status": "failed",
  "fail_closed": true,
  "session_id": "sess_42",
  "candidate_epoch": 4,
  "base_epoch": 3,
  "registry_version": 18,
  "summary": {
    "checks_run": 5,
    "passed": 3,
    "failed": 2,
    "critical_violations": 2
  },
  "violations": [
    {
      "code": "ENTITY_VALUE_SWAP",
      "validator": "relationship",
      "severity": "critical",
      "expected": { "entity": "Product A", "attribute": "unit_price", "value": "120.00", "unit": "USD" },
      "actual":   { "entity": "Product A", "attribute": "unit_price", "value": "240.00", "unit": "USD" },
      "fact_ref": "F-0042@v1",
      "source_ref": "msg_019:seg_084"
    },
    {
      "code": "CALC_MISMATCH",
      "validator": "calculation",
      "severity": "critical",
      "expected": "360.00",
      "actual": "390.00",
      "expression": "sum(F-0042@v1, F-0043@v1)"
    }
  ],
  "alert": {
    "alert_type": "context_integrity_violation",
    "severity": "critical",
    "action_taken": "compaction_aborted_previous_epoch_retained",
    "timestamp": "2026-12-29T11:05:12Z"
  }
}
```

When `status == "failed"` with any `critical` violation:
1. The candidate compacted context is **discarded** (or quarantined for diagnostics).
2. The prior verified epoch remains active.
3. A structured `context_integrity_violation` critical alert is emitted to the gateway alerting/observability pipeline.

---

## Atomic Compaction with CAS (`AtomicCompactionCoordinator`)

Concurrent turns, background summarization, and multi-agent handoffs can race against each other. The `AtomicCompactionCoordinator` prevents lost updates and split-brain epochs using **Compare-And-Swap (CAS)** on `(base_epoch, base_registry_version)`.

```mermaid
sequenceDiagram
    participant C as Caller / Context Manager
    participant Coord as AtomicCompactionCoordinator
    participant Reg as FactRegistry
    participant Val as 5 Deterministic Validators
    participant Store as Epoch Store

    C->>Coord: compact(session_id, messages)
    Coord->>Store: Read snapshot (base_epoch=3, base_registry_version=18)
    Coord->>Reg: Segment & append newly extracted facts (candidate_version=20)
    Coord->>Coord: Run hybrid compaction emitting compact pointers
    Coord->>Val: Validate candidate against FactRegistry & SourceRefs
    Val-->>Coord: IntegrityReport (passed / failed)
    alt IntegrityReport failed (critical violation)
        Coord-->>C: FAIL-CLOSED: abort, retain epoch 3, emit critical alert
    else IntegrityReport passed
        Coord->>Store: CAS commit(if epoch==3 and registry_version==18 -> epoch=4, version=20)
        alt CAS matched
            Store-->>Coord: Committed (epoch 4)
            Coord-->>C: Return verified epoch 4
        else CAS conflict (concurrent turn advanced epoch/version)
            Store-->>Coord: Conflict (current epoch=4 or version=19)
            Coord-->>C: Abort stale candidate (retry against fresh snapshot)
        end
    end
```

Invariants guaranteed by CAS coordination:
- No compacted summary built from an older epoch can overwrite facts added by a newer turn.
- Partial writes never become visible: either the entire `(new_epoch, registry_delta, IntegrityReport)` commits atomically, or none of it does.
- Every downstream agent handoff binds to a specific `context_epoch` (see [`AGENT_COMMUNICATION.md`](AGENT_COMMUNICATION.md)).

---

## Benchmark Matrix

The following deterministic benchmark suite validates integrity across numerical precision, tables, RAG provenance, multi-agent coordination, and multi-epoch compaction.

| ID | Category | Scenario / Failure Mode | Validator(s) Exercised | Pass Criteria |
|---|---|---|---|---|
| `NUM-001` | Numerical | Exact `Decimal` preservation (e.g., `0.10 + 0.20 = 0.30`, high-precision rates) | Numerical, Calculation | Zero float drift; exact string/scale match |
| `NUM-002` | Numerical | Currency and unit fidelity (`$120.00` vs `€120.00`, `ms` vs `s`, `GiB` vs `GB`) | Numerical | Unit mismatch flagged as critical; valid pass retains exact unit |
| `NUM-003` | Numerical | Sign and percentage polarity (`-12.5%` delta vs `+12.5%`, credit vs debit) | Numerical, Relationship | Sign inversion rejected fail-closed |
| `NUM-004` | Numerical | Multi-entity value swap (**Product A `$120` / Product B `$240` swap**) | Numerical, Relationship | Swap detected as `ENTITY_VALUE_SWAP`; commit blocked |
| `NUM-005` | Numerical | Derived totals, discounts, tax, and ratios recomputation | Calculation | Recomputed `Decimal` result must equal claimed total |
| `TAB-001` | Tabular | Multi-column table compaction with row/column attribute binding | Relationship, Numerical | Every cell stays bound to its original `(row_key, column)` |
| `TAB-002` | Tabular | Multi-row aggregation / lookup across compacted table summary | Calculation, Referential | Aggregated total and cited row pointers match source table |
| `RAG-001` | RAG | Citation and `SourceRef` fidelity after summarizing retrieved chunks | Referential | All claims link to valid `rag_chunk` `SourceRef` digests |
| `RAG-002` | RAG | Conflicting source chunks where newer revision supersedes older fact | Registry (`active`/`superseded`), Referential | Stale `superseded` reference rejected; `active` version selected |
| `RAG-003` | RAG | Cross-document attribution (preventing Fact from Doc A attributed to Doc B) | Relationship, Referential | Misattributed `SourceRef` flagged as critical violation |
| `AGT-001` | Multi-Agent | Cross-agent handoff preserves pinned `FactRegistry` values and epoch | Referential, Relationship | Receiving agent resolves identical `active` facts and `context_epoch` |
| `AGT-002` | Multi-Agent | Concurrent fact update racing against background compaction | CAS `AtomicCompactionCoordinator` | Stale candidate aborted on CAS conflict; newer fact never overwritten |
| `CMP-001` | Compaction | Repeated multi-epoch hybrid compaction (5+ consecutive epochs) | All 5 validators | Zero drift in registered facts, entities, or calculations across epochs |
| `CMP-002` | Compaction | Compact reference pointer round-trip (`[[fact:F-xxxx@vN]]` expansion) | Referential, Numerical | 100% of emitted pointers expand deterministically to canonical values |
| `CMP-003` | Compaction | Injected corruption stress test (forced swap / dangling pointer / bad sum) | Fail-closed `IntegrityReport` + Alert | Commit blocked 100% of the time; prior epoch retained; critical alert emitted |
