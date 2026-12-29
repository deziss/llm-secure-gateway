"""Immutable, versioned, tenant/agent-isolated FactRegistry."""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from .types import (
    ContextSegment,
    FactRecord,
    FactScope,
    SegmentType,
    SourceRef,
    stable_hash,
    utc_now_iso,
)

# Order matters: longer/specific tokens before shorter prefixes.
_CURRENCY_SYMBOLS: dict[str, str] = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "¥": "JPY",
    "₹": "INR",
}

_NUMBER_WITH_UNIT_RE = re.compile(
    r"^\s*(?P<sign>[-+]?)\s*(?P<prefix_cur>[$€£¥₹])?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<suffix>[A-Za-z%]+)?\s*$"
)

_ID_CANDIDATES = (
    "entity_id",
    "id",
    "sku",
    "product_id",
    "row_id",
    "record_id",
    "order_id",
    "account_id",
    "code",
    "uuid",
)

_LABEL_CANDIDATES = ("name", "label", "product", "title", "item", "entity")


def _parse_typed_value(raw: Any, explicit_unit: str | None = None) -> tuple[Any, str, str | None]:
    """Parse a raw value into (canonical_value, data_type, unit) with exact Decimal precision."""
    if raw is None:
        return None, "null", explicit_unit
    if isinstance(raw, bool):
        return raw, "boolean", explicit_unit
    if isinstance(raw, Decimal):
        return raw, "decimal", explicit_unit
    if isinstance(raw, int):
        return Decimal(raw), "integer", explicit_unit
    if isinstance(raw, float):
        return Decimal(str(raw)), "decimal", explicit_unit
    if isinstance(raw, (dict, list)):
        return raw, "json", explicit_unit

    text = str(raw).strip()
    if not text:
        return "", "string", explicit_unit
    lower = text.lower()
    if lower in ("true", "false"):
        return lower == "true", "boolean", explicit_unit
    if lower in ("null", "none"):
        return None, "null", explicit_unit

    match = _NUMBER_WITH_UNIT_RE.match(text)
    if match:
        sign = match.group("sign") or ""
        prefix_cur = match.group("prefix_cur")
        num_str = match.group("num").replace(",", "")
        suffix = match.group("suffix")
        # Only interpret suffix as a unit if it's a known unit/currency/percent or short alphabetic token.
        unit = explicit_unit
        if prefix_cur and not unit:
            unit = _CURRENCY_SYMBOLS[prefix_cur]
        if suffix:
            if not unit:
                unit = suffix.upper() if suffix.upper() in ("USD", "EUR", "GBP", "INR", "JPY", "CAD", "AUD") else suffix
        try:
            dec = Decimal(f"{sign}{num_str}")
        except InvalidOperation:
            return text, "string", explicit_unit
        data_type = "decimal" if "." in num_str else "integer"
        return dec, data_type, unit

    # Handle trailing sign currency like "-$450.00" or "$ -450.00"
    neg_cur_match = re.match(
        r"^\s*(?P<prefix_cur>[$€£¥₹])\s*(?P<sign>[-+])\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<suffix>[A-Za-z%]+)?\s*$",
        text,
    )
    if neg_cur_match:
        sign = neg_cur_match.group("sign")
        prefix_cur = neg_cur_match.group("prefix_cur")
        num_str = neg_cur_match.group("num").replace(",", "")
        suffix = neg_cur_match.group("suffix")
        unit = explicit_unit or _CURRENCY_SYMBOLS[prefix_cur]
        if suffix and not explicit_unit:
            unit = suffix
        try:
            dec = Decimal(f"{sign}{num_str}")
        except InvalidOperation:
            return text, "string", explicit_unit
        data_type = "decimal" if "." in num_str else "integer"
        return dec, data_type, unit

    return text, "string", explicit_unit


def _detect_field(columns: Sequence[str], candidates: Sequence[str]) -> str | None:
    lower_map = {c.strip().lower(): c for c in columns}
    for cand in candidates:
        if cand in lower_map:
            return lower_map[cand]
    return None


def _disambiguate_row_entity_id(
    row: Mapping[str, Any],
    *,
    dataset_id: str,
    row_index: int,
    entity_id_field: str | None,
    label_field: str | None,
    seen_ids: set[str],
) -> tuple[str, str | None]:
    """Build a collision-free entity_id while preserving duplicate human labels."""
    label_val = str(row[label_field]).strip() if (label_field and row.get(label_field) is not None) else None
    raw_id: str | None = None
    if entity_id_field and row.get(entity_id_field) is not None:
        candidate = str(row[entity_id_field]).strip()
        if candidate:
            raw_id = candidate

    if raw_id is None:
        if label_val:
            base_id = f"{dataset_id}:{label_val}"
        else:
            base_id = f"{dataset_id}:row_{row_index:04d}"
    else:
        base_id = raw_id

    entity_id = base_id
    if entity_id in seen_ids:
        entity_id = f"{base_id}#row_{row_index:04d}"
        suffix = 1
        while entity_id in seen_ids:
            entity_id = f"{base_id}#row_{row_index:04d}_{suffix}"
            suffix += 1
    seen_ids.add(entity_id)
    return entity_id, (label_val or raw_id)


@dataclass(frozen=True)
class ConflictRecord:
    """Recorded conflict when distinct sources disagree on an entity attribute."""

    conflict_id: str
    entity_id: str
    attribute: str
    existing_fact_id: str
    conflicting_fact_id: str
    existing_source: SourceRef | None
    conflicting_source: SourceRef | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "entity_id": self.entity_id,
            "attribute": self.attribute,
            "existing_fact_id": self.existing_fact_id,
            "conflicting_fact_id": self.conflicting_fact_id,
            "existing_source": self.existing_source.to_dict() if self.existing_source else None,
            "conflicting_source": self.conflicting_source.to_dict() if self.conflicting_source else None,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class RegistrySnapshot:
    """Immutable snapshot enabling atomic rollback of FactRegistry state."""

    snapshot_id: str
    scope_key: tuple[str, str, str] | None
    version: int
    facts_by_id: dict[str, FactRecord]
    active_index: dict[tuple[str, str, str, str, str], str]
    history_index: dict[tuple[str, str, str, str, str], tuple[str, ...]]
    conflicts: tuple[ConflictRecord, ...]
    fact_seq: int
    created_at: str


class FactRegistry:
    """Tenant/agent-isolated immutable fact store with versioning and provenance."""

    def __init__(self) -> None:
        self._facts_by_id: dict[str, FactRecord] = {}
        self._active_index: dict[tuple[str, str, str, str, str], str] = {}
        self._history_index: dict[tuple[str, str, str, str, str], list[str]] = {}
        self._conflicts: dict[tuple[str, str, str], list[ConflictRecord]] = {}
        self._version: int = 0
        self._scope_versions: dict[tuple[str, str, str], int] = {}
        self._fact_seq: int = 0
        self._snapshot_seq: int = 0

    def _next_fact_id(self) -> str:
        self._fact_seq += 1
        return f"fact_{self._fact_seq:06d}"

    def _bump_version(self, scope: FactScope) -> None:
        self._version += 1
        key = scope.key()
        self._scope_versions[key] = self._scope_versions.get(key, 0) + 1

    def current_version(self, scope: FactScope | None = None) -> int:
        if scope is None:
            return self._version
        return self._scope_versions.get(scope.key(), 0)

    def _require_source(self, source: SourceRef | None) -> SourceRef:
        if source is None or not source.is_valid():
            raise ValueError("Every FactRecord requires a valid SourceRef with non-empty document_id.")
        return source

    def register_fact(
        self,
        *,
        entity_id: str,
        attribute: str,
        value: Any,
        source: SourceRef,
        unit: str | None = None,
        data_type: str | None = None,
        relationship_id: str | None = None,
        dataset_id: str | None = None,
        entity_label: str | None = None,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> FactRecord:
        """Register an immutable fact.

        conflict_policy:
            - "version": supersede any existing active fact for (scope, entity_id, attribute)
            - "preserve_both": if a different document_id supplies a conflicting value,
              keep BOTH facts active under distinct source-qualified attribute keys and
              log a ConflictRecord (for RAG-002).
            - "error": raise ValueError if an active fact already exists.
        """
        eff_scope = scope or FactScope()
        eff_source = self._require_source(source)
        parsed_val, inferred_type, inferred_unit = _parse_typed_value(value, explicit_unit=unit)
        final_type = data_type or inferred_type
        final_unit = unit if unit is not None else inferred_unit

        skey = (eff_scope.owner_id, eff_scope.session_id, eff_scope.agent_id, entity_id, attribute)
        existing_id = self._active_index.get(skey)

        if existing_id is not None:
            existing = self._facts_by_id[existing_id]
            if conflict_policy == "error":
                raise ValueError(
                    f"Active fact already exists for {entity_id}.{attribute} in scope {eff_scope.label()}"
                )
            if conflict_policy == "preserve_both":
                # Different document stating a different value -> preserve both without overwriting.
                same_doc = existing.source is not None and existing.source.document_id == eff_source.document_id
                same_val = existing.value == parsed_val and existing.unit == final_unit
                if not same_doc and not same_val:
                    qualified_attr = f"{attribute}@{eff_source.document_id}"
                    qkey = (
                        eff_scope.owner_id,
                        eff_scope.session_id,
                        eff_scope.agent_id,
                        entity_id,
                        qualified_attr,
                    )
                    suffix = 1
                    while qkey in self._active_index:
                        suffix += 1
                        qualified_attr = f"{attribute}@{eff_source.document_id}#{suffix}"
                        qkey = (
                            eff_scope.owner_id,
                            eff_scope.session_id,
                            eff_scope.agent_id,
                            entity_id,
                            qualified_attr,
                        )
                    new_fact = FactRecord(
                        fact_id=self._next_fact_id(),
                        entity_id=entity_id,
                        attribute=qualified_attr,
                        value=parsed_val,
                        data_type=final_type,
                        unit=final_unit,
                        source=eff_source,
                        relationship_id=relationship_id,
                        version=1,
                        status="active",
                        corrected_by=None,
                        immutable=True,
                        owner_id=eff_scope.owner_id,
                        session_id=eff_scope.session_id,
                        agent_id=eff_scope.agent_id,
                        dataset_id=dataset_id,
                        entity_label=entity_label,
                    )
                    self._facts_by_id[new_fact.fact_id] = new_fact
                    self._active_index[qkey] = new_fact.fact_id
                    self._history_index.setdefault(qkey, []).append(new_fact.fact_id)
                    conflict = ConflictRecord(
                        conflict_id=f"conflict_{len(self._conflicts.get(eff_scope.key(), [])) + 1:04d}",
                        entity_id=entity_id,
                        attribute=attribute,
                        existing_fact_id=existing.fact_id,
                        conflicting_fact_id=new_fact.fact_id,
                        existing_source=existing.source,
                        conflicting_source=eff_source,
                        created_at=utc_now_iso(),
                    )
                    self._conflicts.setdefault(eff_scope.key(), []).append(conflict)
                    self._bump_version(eff_scope)
                    return new_fact

            # Default "version": supersede prior version immutably and create v+1.
            return self.update_fact(
                entity_id=entity_id,
                attribute=attribute,
                new_value=parsed_val,
                source=eff_source,
                unit=final_unit,
                data_type=final_type,
                relationship_id=relationship_id if relationship_id is not None else existing.relationship_id,
                dataset_id=dataset_id if dataset_id is not None else existing.dataset_id,
                entity_label=entity_label if entity_label is not None else existing.entity_label,
                scope=eff_scope,
            )

        new_fact = FactRecord(
            fact_id=self._next_fact_id(),
            entity_id=entity_id,
            attribute=attribute,
            value=parsed_val,
            data_type=final_type,
            unit=final_unit,
            source=eff_source,
            relationship_id=relationship_id,
            version=1,
            status="active",
            corrected_by=None,
            immutable=True,
            owner_id=eff_scope.owner_id,
            session_id=eff_scope.session_id,
            agent_id=eff_scope.agent_id,
            dataset_id=dataset_id,
            entity_label=entity_label,
        )
        self._facts_by_id[new_fact.fact_id] = new_fact
        self._active_index[skey] = new_fact.fact_id
        self._history_index.setdefault(skey, []).append(new_fact.fact_id)
        self._bump_version(eff_scope)
        return new_fact

    def update_fact(
        self,
        *,
        entity_id: str,
        attribute: str,
        new_value: Any,
        source: SourceRef,
        unit: str | None = None,
        data_type: str | None = None,
        relationship_id: str | None = None,
        dataset_id: str | None = None,
        entity_label: str | None = None,
        scope: FactScope | None = None,
    ) -> FactRecord:
        """Create version v+1 of an entity attribute and mark v as superseded."""
        eff_scope = scope or FactScope()
        eff_source = self._require_source(source)
        skey = (eff_scope.owner_id, eff_scope.session_id, eff_scope.agent_id, entity_id, attribute)
        prior_id = self._active_index.get(skey)
        if prior_id is None:
            raise KeyError(
                f"No active fact found for {entity_id}.{attribute} in scope {eff_scope.label()}"
            )

        prior = self._facts_by_id[prior_id]
        parsed_val, inferred_type, inferred_unit = _parse_typed_value(
            new_value,
            explicit_unit=unit if unit is not None else prior.unit,
        )
        new_fact_id = self._next_fact_id()
        superseded_prior = replace(
            prior,
            status="superseded",
            corrected_by=new_fact_id,
        )
        new_fact = FactRecord(
            fact_id=new_fact_id,
            entity_id=entity_id,
            attribute=attribute,
            value=parsed_val,
            data_type=data_type or inferred_type,
            unit=unit if unit is not None else inferred_unit,
            source=eff_source,
            relationship_id=relationship_id if relationship_id is not None else prior.relationship_id,
            version=prior.version + 1,
            status="active",
            corrected_by=None,
            immutable=True,
            owner_id=eff_scope.owner_id,
            session_id=eff_scope.session_id,
            agent_id=eff_scope.agent_id,
            dataset_id=dataset_id if dataset_id is not None else prior.dataset_id,
            entity_label=entity_label if entity_label is not None else prior.entity_label,
        )
        self._facts_by_id[prior_id] = superseded_prior
        self._facts_by_id[new_fact_id] = new_fact
        self._active_index[skey] = new_fact_id
        self._history_index.setdefault(skey, []).append(new_fact_id)
        self._bump_version(eff_scope)
        return new_fact

    def get_fact(self, fact_id: str, *, scope: FactScope | None = None) -> FactRecord | None:
        """Retrieve a single fact strictly within caller's isolation scope."""
        fact = self._facts_by_id.get(fact_id)
        if fact is None:
            return None
        eff_scope = scope or FactScope()
        if fact.scope.key() != eff_scope.key():
            return None
        return fact

    def get_active_facts(self, *, scope: FactScope | None = None, dataset_id: str | None = None) -> list[FactRecord]:
        """Return all active facts belonging strictly to the caller's scope."""
        eff_scope = scope or FactScope()
        skey_prefix = eff_scope.key()
        results: list[FactRecord] = []
        for (owner, sess, agent, _, _), fact_id in self._active_index.items():
            if (owner, sess, agent) != skey_prefix:
                continue
            fact = self._facts_by_id[fact_id]
            if dataset_id is not None and fact.dataset_id != dataset_id:
                continue
            results.append(fact)
        return results

    def get_all_facts(self, *, scope: FactScope | None = None) -> list[FactRecord]:
        """Return both active and superseded facts strictly within scope."""
        eff_scope = scope or FactScope()
        skey_prefix = eff_scope.key()
        return [
            fact
            for fact in self._facts_by_id.values()
            if fact.scope.key() == skey_prefix
        ]

    def get_fact_history(
        self,
        entity_id: str,
        attribute: str,
        *,
        scope: FactScope | None = None,
    ) -> list[FactRecord]:
        """Return ordered immutable version history (v1..vN) for an attribute."""
        eff_scope = scope or FactScope()
        skey = (eff_scope.owner_id, eff_scope.session_id, eff_scope.agent_id, entity_id, attribute)
        ids = self._history_index.get(skey, [])
        return [self._facts_by_id[fid] for fid in ids]

    def get_entity_facts(self, entity_id: str, *, scope: FactScope | None = None) -> list[FactRecord]:
        """Return all active facts for a specific entity within scope."""
        return [f for f in self.get_active_facts(scope=scope) if f.entity_id == entity_id]

    def get_entity_claims(
        self,
        entity_id: str,
        base_attribute: str,
        *,
        scope: FactScope | None = None,
    ) -> list[FactRecord]:
        """Return active fact plus any conflict-preserved source-qualified claims."""
        prefix = f"{base_attribute}@"
        return [
            f
            for f in self.get_entity_facts(entity_id, scope=scope)
            if f.attribute == base_attribute or f.attribute.startswith(prefix)
        ]

    def get_dataset_facts(self, dataset_id: str, *, scope: FactScope | None = None) -> list[FactRecord]:
        return self.get_active_facts(scope=scope, dataset_id=dataset_id)

    def get_conflicts(self, *, scope: FactScope | None = None) -> list[ConflictRecord]:
        eff_scope = scope or FactScope()
        return list(self._conflicts.get(eff_scope.key(), []))

    def handoff_facts(
        self,
        *,
        from_scope: FactScope,
        to_scope: FactScope,
        entity_ids: Sequence[str] | None = None,
        fact_ids: Sequence[str] | None = None,
    ) -> list[FactRecord]:
        """Explicitly copy selected active facts across agent scopes without contaminating source."""
        entity_filter = set(entity_ids) if entity_ids is not None else None
        fact_filter = set(fact_ids) if fact_ids is not None else None
        copied: list[FactRecord] = []
        for fact in self.get_active_facts(scope=from_scope):
            if entity_filter is not None and fact.entity_id not in entity_filter:
                continue
            if fact_filter is not None and fact.fact_id not in fact_filter:
                continue
            if fact.source is None:
                continue
            handoff_source = SourceRef(
                document_id=fact.source.document_id,
                chunk_id=fact.source.chunk_id,
                page=fact.source.page,
                message_index=fact.source.message_index,
                segment_id=fact.source.segment_id or fact.fact_id,
                content_hash=fact.source.content_hash,
            )
            new_fact = self.register_fact(
                entity_id=fact.entity_id,
                attribute=fact.attribute,
                value=fact.value,
                source=handoff_source,
                unit=fact.unit,
                data_type=fact.data_type,
                relationship_id=fact.relationship_id,
                dataset_id=fact.dataset_id,
                entity_label=fact.entity_label,
                scope=to_scope,
                conflict_policy="version",
            )
            copied.append(new_fact)
        return copied

    def ingest_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        dataset_id: str,
        source: SourceRef,
        entity_id_field: str | None = None,
        label_field: str | None = None,
        unit_map: Mapping[str, str] | None = None,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> list[FactRecord]:
        """Ingest tabular row dicts into immutable entity-attribute FactRecords."""
        if not rows:
            return []
        columns = list(rows[0].keys())
        id_col = entity_id_field or _detect_field(columns, _ID_CANDIDATES)
        lbl_col = label_field or _detect_field(columns, _LABEL_CANDIDATES)
        seen_ids: set[str] = set()
        created: list[FactRecord] = []

        for row_idx, row in enumerate(rows, start=1):
            entity_id, entity_label = _disambiguate_row_entity_id(
                row,
                dataset_id=dataset_id,
                row_index=row_idx,
                entity_id_field=id_col,
                label_field=lbl_col,
                seen_ids=seen_ids,
            )
            relationship_id = f"rel:{dataset_id}:row:{row_idx:04d}"
            for attr, raw_val in row.items():
                explicit_unit = unit_map.get(attr) if unit_map else None
                fact = self.register_fact(
                    entity_id=entity_id,
                    attribute=str(attr).strip(),
                    value=raw_val,
                    source=source,
                    unit=explicit_unit,
                    relationship_id=relationship_id,
                    dataset_id=dataset_id,
                    entity_label=entity_label,
                    scope=scope,
                    conflict_policy=conflict_policy,
                )
                created.append(fact)
        return created

    def ingest_json(
        self,
        payload: str | Mapping[str, Any] | Sequence[Any],
        *,
        dataset_id: str,
        source: SourceRef,
        entity_id_field: str | None = None,
        label_field: str | None = None,
        unit_map: Mapping[str, str] | None = None,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> list[FactRecord]:
        """Ingest a JSON object or array of objects using exact Decimal parsing."""
        if isinstance(payload, str):
            data = json.loads(payload, parse_float=Decimal)
        else:
            data = payload

        if isinstance(data, Mapping):
            # Support dict-of-dicts like {"Product A": {"qty": 120, "price": 450}, ...}
            if data and all(isinstance(v, Mapping) for v in data.values()):
                created: list[FactRecord] = []
                for idx, (ent_key, attrs) in enumerate(data.items(), start=1):
                    rel_id = f"rel:{dataset_id}:entity:{idx:04d}"
                    for attr, raw_val in attrs.items():
                        explicit_unit = unit_map.get(attr) if unit_map else None
                        created.append(
                            self.register_fact(
                                entity_id=str(ent_key),
                                attribute=str(attr),
                                value=raw_val,
                                source=source,
                                unit=explicit_unit,
                                relationship_id=rel_id,
                                dataset_id=dataset_id,
                                entity_label=str(ent_key),
                                scope=scope,
                                conflict_policy=conflict_policy,
                            )
                        )
                return created
            return self.ingest_rows(
                [data],
                dataset_id=dataset_id,
                source=source,
                entity_id_field=entity_id_field,
                label_field=label_field,
                unit_map=unit_map,
                scope=scope,
                conflict_policy=conflict_policy,
            )

        if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
            dict_rows = [r for r in data if isinstance(r, Mapping)]
            return self.ingest_rows(
                dict_rows,
                dataset_id=dataset_id,
                source=source,
                entity_id_field=entity_id_field,
                label_field=label_field,
                unit_map=unit_map,
                scope=scope,
                conflict_policy=conflict_policy,
            )

        raise ValueError("Unsupported JSON payload for FactRegistry ingestion.")

    def ingest_csv(
        self,
        csv_text: str,
        *,
        dataset_id: str,
        source: SourceRef,
        entity_id_field: str | None = None,
        label_field: str | None = None,
        unit_map: Mapping[str, str] | None = None,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> list[FactRecord]:
        """Ingest CSV text into immutable row-linked FactRecords."""
        reader = csv.DictReader(io.StringIO(csv_text.strip()))
        rows = [
            {k.strip(): v.strip() if isinstance(v, str) else v for k, v in row.items() if k is not None}
            for row in reader
        ]
        return self.ingest_rows(
            rows,
            dataset_id=dataset_id,
            source=source,
            entity_id_field=entity_id_field,
            label_field=label_field,
            unit_map=unit_map,
            scope=scope,
            conflict_policy=conflict_policy,
        )

    def ingest_markdown_table(
        self,
        table_text: str,
        *,
        dataset_id: str,
        source: SourceRef,
        entity_id_field: str | None = None,
        label_field: str | None = None,
        unit_map: Mapping[str, str] | None = None,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> list[FactRecord]:
        """Ingest a Markdown table into immutable row-linked FactRecords."""
        lines = [ln.strip() for ln in table_text.strip().splitlines() if ln.strip()]
        if len(lines) < 3:
            return []

        def split_row(line: str) -> list[str]:
            trimmed = line.strip().strip("|")
            return [cell.strip() for cell in trimmed.split("|")]

        headers = split_row(lines[0])
        rows: list[dict[str, str]] = []
        for data_line in lines[2:]:
            cells = split_row(data_line)
            if len(cells) != len(headers):
                continue
            rows.append(dict(zip(headers, cells)))
        return self.ingest_rows(
            rows,
            dataset_id=dataset_id,
            source=source,
            entity_id_field=entity_id_field,
            label_field=label_field,
            unit_map=unit_map,
            scope=scope,
            conflict_policy=conflict_policy,
        )

    def ingest_rag_evidence(
        self,
        text: str,
        *,
        source: SourceRef,
        entity_id: str | None = None,
        attribute: str = "evidence_text",
        scope: FactScope | None = None,
        conflict_policy: str = "preserve_both",
    ) -> list[FactRecord]:
        """Register RAG evidence with strict source attribution."""
        ent_id = entity_id or f"rag:{source.document_id}:{source.chunk_id or '0'}"
        fact = self.register_fact(
            entity_id=ent_id,
            attribute=attribute,
            value=text.strip(),
            source=source,
            data_type="string",
            relationship_id=f"rel:rag:{source.document_id}:{source.chunk_id or '0'}",
            dataset_id=source.document_id,
            scope=scope,
            conflict_policy=conflict_policy,
        )
        return [fact]

    def ingest_segments(
        self,
        segments: Sequence[ContextSegment],
        *,
        scope: FactScope | None = None,
        conflict_policy: str = "version",
    ) -> list[FactRecord]:
        """Extract immutable facts from classified ContextSegments."""
        extracted: list[FactRecord] = []
        for seg in segments:
            src = seg.source or SourceRef(document_id=seg.segment_id, segment_id=seg.segment_id)
            fmt = seg.metadata.get("format")
            if seg.segment_type == SegmentType.STRUCTURED_DATA:
                dataset_id = str(seg.metadata.get("dataset_id") or seg.segment_id)
                if fmt == "json":
                    extracted.extend(
                        self.ingest_json(
                            seg.content,
                            dataset_id=dataset_id,
                            source=src,
                            scope=scope,
                            conflict_policy=conflict_policy,
                        )
                    )
                elif fmt == "csv":
                    extracted.extend(
                        self.ingest_csv(
                            seg.content,
                            dataset_id=dataset_id,
                            source=src,
                            scope=scope,
                            conflict_policy=conflict_policy,
                        )
                    )
                elif fmt == "markdown_table":
                    extracted.extend(
                        self.ingest_markdown_table(
                            seg.content,
                            dataset_id=dataset_id,
                            source=src,
                            scope=scope,
                            conflict_policy=conflict_policy,
                        )
                    )
            elif seg.segment_type == SegmentType.RAG_EVIDENCE:
                extracted.extend(
                    self.ingest_rag_evidence(
                        seg.content,
                        source=src,
                        scope=scope,
                        conflict_policy="preserve_both",
                    )
                )
            elif seg.segment_type == SegmentType.NUMERICAL_FACT and ":" in seg.content:
                key_part, val_part = seg.content.split(":", 1)
                extracted.append(
                    self.register_fact(
                        entity_id=seg.segment_id,
                        attribute=key_part.strip(),
                        value=val_part.strip(),
                        source=src,
                        relationship_id=f"rel:{seg.segment_id}",
                        scope=scope,
                        conflict_policy=conflict_policy,
                    )
                )
        return extracted

    def render_compact_reference(
        self,
        dataset_id: str | None = None,
        *,
        scope: FactScope | None = None,
        include_fact_ids: bool = True,
        max_fact_ids: int = 20,
    ) -> str:
        """Render a deterministic prose pointer instead of flattening numbers into summaries."""
        eff_scope = scope or FactScope()
        facts = sorted(
            self.get_active_facts(scope=eff_scope, dataset_id=dataset_id),
            key=lambda f: (f.entity_id, f.attribute, f.fact_id),
        )
        digest_payload = "|".join(
            f"{f.fact_id}:{f.entity_id}:{f.attribute}:{f.value}:{f.unit or ''}:{f.version}"
            for f in facts
        )
        digest = stable_hash(digest_payload)[:16]
        entity_count = len({f.entity_id for f in facts})
        dataset_label = dataset_id or "all"
        parts = [
            f"scope={eff_scope.label()}",
            f"dataset={dataset_label}",
            f"entities={entity_count}",
            f"active_facts={len(facts)}",
            f"version={self.current_version(eff_scope)}",
            f"hash={digest}",
        ]
        if include_fact_ids and facts:
            shown = [f.fact_id for f in facts[:max_fact_ids]]
            suffix = f",...(+{len(facts) - max_fact_ids})" if len(facts) > max_fact_ids else ""
            parts.append(f"fact_ids=[{','.join(shown)}{suffix}]")
        return (
            f"[FACT_REGISTRY_REF {' '.join(parts)}] "
            "Resolve exact values from FactRegistry by dataset_id/fact_id; "
            "do not paraphrase or approximate numeric values."
        )

    def snapshot(self, *, scope: FactScope | None = None) -> RegistrySnapshot:
        """Create an immutable snapshot for rollback."""
        self._snapshot_seq += 1
        snap_id = f"snap_{self._snapshot_seq:06d}"
        if scope is None:
            all_conflicts = tuple(
                c for clist in self._conflicts.values() for c in clist
            )
            return RegistrySnapshot(
                snapshot_id=snap_id,
                scope_key=None,
                version=self._version,
                facts_by_id=dict(self._facts_by_id),
                active_index=dict(self._active_index),
                history_index={k: tuple(v) for k, v in self._history_index.items()},
                conflicts=all_conflicts,
                fact_seq=self._fact_seq,
                created_at=utc_now_iso(),
            )
        skey = scope.key()
        scoped_facts = {
            fid: f for fid, f in self._facts_by_id.items() if f.scope.key() == skey
        }
        scoped_active = {
            k: fid for k, fid in self._active_index.items() if k[:3] == skey
        }
        scoped_history = {
            k: tuple(v) for k, v in self._history_index.items() if k[:3] == skey
        }
        scoped_conflicts = tuple(self._conflicts.get(skey, []))
        return RegistrySnapshot(
            snapshot_id=snap_id,
            scope_key=skey,
            version=self._scope_versions.get(skey, 0),
            facts_by_id=scoped_facts,
            active_index=scoped_active,
            history_index=scoped_history,
            conflicts=scoped_conflicts,
            fact_seq=self._fact_seq,
            created_at=utc_now_iso(),
        )

    def restore(self, snapshot: RegistrySnapshot) -> None:
        """Restore FactRegistry state atomically from a RegistrySnapshot."""
        if snapshot.scope_key is None:
            self._facts_by_id = dict(snapshot.facts_by_id)
            self._active_index = dict(snapshot.active_index)
            self._history_index = {k: list(v) for k, v in snapshot.history_index.items()}
            rebuilt_conflicts: dict[tuple[str, str, str], list[ConflictRecord]] = {}
            for c in snapshot.conflicts:
                # Re-associate conflicts by looking up fact scope if present.
                fact = self._facts_by_id.get(c.existing_fact_id)
                ckey = fact.scope.key() if fact else ("default", "default", "default")
                rebuilt_conflicts.setdefault(ckey, []).append(c)
            self._conflicts = rebuilt_conflicts
            self._version = snapshot.version
            self._fact_seq = max(self._fact_seq, snapshot.fact_seq)
            return

        skey = snapshot.scope_key
        # Remove current entries belonging to this scope only.
        self._facts_by_id = {
            fid: f for fid, f in self._facts_by_id.items() if f.scope.key() != skey
        }
        self._active_index = {
            k: fid for k, fid in self._active_index.items() if k[:3] != skey
        }
        self._history_index = {
            k: v for k, v in self._history_index.items() if k[:3] != skey
        }
        # Re-insert snapshot entries.
        self._facts_by_id.update(snapshot.facts_by_id)
        self._active_index.update(snapshot.active_index)
        for k, v in snapshot.history_index.items():
            self._history_index[k] = list(v)
        self._conflicts[skey] = list(snapshot.conflicts)
        self._scope_versions[skey] = snapshot.version
        self._fact_seq = max(self._fact_seq, snapshot.fact_seq)
