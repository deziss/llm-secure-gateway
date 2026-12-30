# Context Integrity Engine

Protects exact facts, numbers, entity bindings, and provenance during compaction (`src/llm_gateway/context_intelligence/`), especially in **hybrid compaction**.

> Wraps Tier 2 epoch-pinned compaction in [`compactor.py`](../src/llm_gateway/context/compactor.py) (`VALID_MODES` includes `"compact"` and `"hybrid"` in [`settings.py`](../src/llm_gateway/context/settings.py)).

## Problem & Pipeline

LLM summarization can compress fluently while silently swapping values (e.g., `Product A: $120.00, Product B: $240.00` → `Product A: $240.00, Product B: $120.00`). Pipeline steps:

1. Classify input into **11 typed segments**.
2. Extract critical values/bindings into an append-only, versioned **`FactRegistry`** with **`SourceRef`** provenance.
3. Replace prose restatements with **compact reference pointers** (e.g., `[[fact:F-0042@v1]]`).
4. Run **5 deterministic validators** (zero LLM-as-a-judge).
5. Commit via CAS **`AtomicCompactionCoordinator`** (fail closed on any `critical` violation).

## Typed Context Segments

| Segment Type | Holds | Compaction Policy | Integrity Requirement |
|---|---|---|---|
| `conversation` | General user/assistant dialogue | Summarizable | Preserve intent; no unregistered facts |
| `instruction` | System/developer prompts, policies | **Pinned verbatim** | Byte-identical prefix (APC-safe) |
| `structured_data` | JSON, CSV/Markdown tables, KV records | Schema-preserving / pointerized | Row/col and key/value bindings verified |
| `numerical_fact` | Prices, quantities, %, dates, budgets, SLAs | **Registry + pointerized** | Exact `Decimal`, sign, unit, precision |
| `entity_relationship` | Subject–predicate–object triples | **Registry + pointerized** | Prevents entity/value swaps & polarity flips |
| `rag_evidence` | Retrieved chunks, citations | Pointerized with `SourceRef` | Chunk/doc provenance + version |
| `tool_output` | Raw API, SQL, search, MCP results | Clearable after extraction (`clear_tools`) | Extracted facts remain pinned |
| `decision` | Agreements, approvals, design choices | Verbatim or structured list | Polarity and qualifiers intact |
| `code` | Snippets, patches, commands, diffs | Preserved or artifact-ref | Exact symbols, paths, literals |
| `error` | Exceptions, stack traces, status codes | Preserved w/ resolution link | Exact code/type & resolved state |
| `agent_state` | Goal, plan step, epoch, handoff vars, locks | **Structured & versioned** | Verified on commit & handoff |

## Immutable Versioned `FactRegistry`

Entries are append-only (never mutated). When `Product A` changes from `$120.00` to `$135.00`, `F-0042@v1` moves `status: "active"` → `"superseded"` (`superseded_by: "F-0042@v2"`), and `F-0042@v2` is appended as `"active"` (`supersedes: "F-0042@v1"`). Active output must resolve only to `active` versions.

```json
{
  "fact_id": "F-0042", "version": 2, "status": "active",
  "segment_type": "numerical_fact", "entity": "Product A", "attribute": "unit_price",
  "value": "135.00", "unit": "USD", "supersedes": "F-0042@v1", "superseded_by": null,
  "source_ref": {
    "source_kind": "message", "source_id": "msg_019", "segment_id": "seg_084",
    "turn_index": 12, "span": [18, 49], "sha256": "9c2e...a41b"
  },
  "created_epoch": 3
}
```

**`SourceRef` fields:** `source_kind` (`message` | `tool_output` | `rag_chunk` | `artifact` | `derived_calc` | `agent_handoff`), `source_id`, `segment_id`, `turn_index`, `span` (`[start, end]`), `sha256`.

**Compact pointers:**
- Fact: `[[fact:F-0042@v2]]`
- Evidence: `[[src:rag_chunk:doc-7#c3]]`
- Artifact: `[[artifact:art_8f2a...]]` (see [`AGENT_COMMUNICATION.md`](AGENT_COMMUNICATION.md))

## Five Deterministic Validators

All numeric checks use Python `decimal.Decimal` — **never IEEE-754 `float`**.

| # | Validator | Checks | Example Caught |
|---|---|---|---|
| 1 | **Numerical (`Decimal`)** | Exact value, sign, currency/unit, scale, tolerance (default `0`) | `$120.00` → `$120`, `-15%` → `+15%`, `USD` → `EUR`, float drift |
| 2 | **Relationship** | Entity–attribute–value triple & predicate polarity | **Product A/B price swap** (`ENTITY_VALUE_SWAP`) |
| 3 | **Referential** | Pointer/`SourceRef` exists, tenant/session scoped, `active` (not `superseded`) | Dangling `[[fact:F-9999@v1]]`, stale `F-0042@v1` |
| 4 | **Calculation** | Recomputes sums, subtotals, tax, deltas, %, averages, ratios in `Decimal` | Claimed `$390.00` vs `120.00 + 240.00 = 360.00` (`CALC_MISMATCH`) |
| 5 | **Fail-Closed `IntegrityReport` & Alert** | Aggregates checks; **any `critical` violation aborts commit**, retains prior epoch, emits alert | Blocks corrupted hybrid summary |

```json
{
  "report_id": "ir_01J...", "status": "failed", "fail_closed": true,
  "session_id": "sess_42", "candidate_epoch": 4, "base_epoch": 3, "registry_version": 18,
  "summary": { "checks_run": 5, "passed": 3, "failed": 2, "critical_violations": 2 },
  "violations": [
    { "code": "ENTITY_VALUE_SWAP", "validator": "relationship", "severity": "critical",
      "expected": { "entity": "Product A", "attribute": "unit_price", "value": "120.00", "unit": "USD" },
      "actual": { "entity": "Product A", "attribute": "unit_price", "value": "240.00", "unit": "USD" },
      "fact_ref": "F-0042@v1", "source_ref": "msg_019:seg_084" },
    { "code": "CALC_MISMATCH", "validator": "calculation", "severity": "critical",
      "expected": "360.00", "actual": "390.00", "expression": "sum(F-0042@v1, F-0043@v1)" }
  ],
  "alert": {
    "alert_type": "context_integrity_violation", "severity": "critical",
    "action_taken": "compaction_aborted_previous_epoch_retained", "timestamp": "2026-12-29T11:05:12Z"
  }
}
```

## Atomic Compaction with CAS (`AtomicCompactionCoordinator`)

Prevents concurrent turns, background summaries, and handoffs from clobbering newer facts by compare-and-swapping on `(base_epoch, base_registry_version)`.

```mermaid
sequenceDiagram
    participant C as Caller
    participant Coord as AtomicCompactionCoordinator
    participant Reg as FactRegistry
    participant Val as 5 Validators
    participant Store as Epoch Store
    C->>Coord: compact(session_id, messages)
    Coord->>Store: Read (base_epoch=3, base_registry_version=18)
    Coord->>Reg: Segment & append facts (candidate_version=20)
    Coord->>Val: Validate compacted candidate
    alt failed (critical)
        Coord-->>C: FAIL-CLOSED: retain epoch 3, emit alert
    else passed
        Coord->>Store: CAS(epoch==3 & version==18 -> epoch=4, version=20)
        alt matched
            Coord-->>C: Committed epoch 4
        else conflict
            Coord-->>C: Abort stale candidate (retry fresh)
        end
    end
```

All-or-nothing commit of `(new_epoch, registry_delta, IntegrityReport)`. Downstream handoffs pin to `context_epoch` ([`AGENT_COMMUNICATION.md`](AGENT_COMMUNICATION.md)).

## Benchmark Matrix

| ID | Category | Scenario | Validator(s) | Pass Criteria |
|---|---|---|---|---|
| `NUM-001` | Numerical | Exact `Decimal` (`0.10 + 0.20 = 0.30`, high precision) | Numerical, Calculation | Zero float drift; exact scale |
| `NUM-002` | Numerical | Currency/unit fidelity (`$120` vs `€120`, `ms` vs `s`, `GiB` vs `GB`) | Numerical | Mismatch flagged critical |
| `NUM-003` | Numerical | Sign/polarity (`-12.5%` vs `+12.5%`, credit vs debit) | Numerical, Relationship | Sign inversion rejected |
| `NUM-004` | Numerical | Multi-entity swap (**Product A `$120` / B `$240`**) | Numerical, Relationship | Blocked as `ENTITY_VALUE_SWAP` |
| `NUM-005` | Numerical | Derived totals, discounts, tax, ratios | Calculation | Recomputed `Decimal` == claimed |
| `TAB-001` | Tabular | Multi-column table compaction | Relationship, Numerical | Cells stay bound to `(row_key, column)` |
| `TAB-002` | Tabular | Multi-row aggregation / lookup | Calculation, Referential | Total + row pointers match source |
| `RAG-001` | RAG | Citation/`SourceRef` fidelity after summary | Referential | All claims link valid `rag_chunk` digests |
| `RAG-002` | RAG | Newer chunk supersedes older fact | Registry, Referential | Stale `superseded` rejected; `active` used |
| `RAG-003` | RAG | Cross-document attribution | Relationship, Referential | Misattributed `SourceRef` flagged critical |
| `AGT-001` | Multi-Agent | Cross-agent handoff pins facts & epoch | Referential, Relationship | Identical `active` facts & `context_epoch` |
| `AGT-002` | Multi-Agent | Concurrent fact update races compaction | CAS Coordinator | Stale candidate aborted; no overwrite |
| `CMP-001` | Compaction | 5+ consecutive hybrid epochs | All 5 | Zero drift in facts, entities, calcs |
| `CMP-002` | Compaction | Pointer round-trip (`[[fact:F-xxxx@vN]]`) | Referential, Numerical | 100% deterministic expansion |
| `CMP-003` | Compaction | Injected swap / dangling ref / bad sum | Fail-closed + Alert | 100% blocked; prior epoch kept; alert emitted |
