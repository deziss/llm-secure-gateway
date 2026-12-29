"""Deterministic integrity validators with strict fail-closed semantics."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Sequence

from .types import (
    FactRecord,
    IntegrityReport,
    ValidationCheckResult,
    ValidationIssue,
    ValidationSeverity,
    canonical_value_key,
    serialize_value,
)


@dataclass(frozen=True)
class CalculationRule:
    """Deterministic business formula checked with exact Decimal arithmetic."""

    name: str
    target_field: str
    formula: Callable[[Mapping[str, Decimal]], Decimal]
    required_fields: tuple[str, ...] = ()
    tolerance: Decimal = Decimal("0")


def multiply_rule(
    name: str,
    target_field: str,
    left_field: str,
    right_field: str,
    *,
    tolerance: Decimal = Decimal("0"),
) -> CalculationRule:
    """Convenience rule asserting target_field == left_field * right_field."""
    return CalculationRule(
        name=name,
        target_field=target_field,
        required_fields=(left_field, right_field),
        formula=lambda row: row[left_field] * row[right_field],
        tolerance=tolerance,
    )


def sum_rule(
    name: str,
    target_field: str,
    fields: Sequence[str],
    *,
    tolerance: Decimal = Decimal("0"),
) -> CalculationRule:
    """Convenience rule asserting target_field == sum(fields)."""
    req = tuple(fields)
    return CalculationRule(
        name=name,
        target_field=target_field,
        required_fields=req,
        formula=lambda row: sum((row[f] for f in req), Decimal("0")),
        tolerance=tolerance,
    )


def _to_decimal(val: Any) -> Decimal | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, Decimal):
        return val
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        return Decimal(str(val))
    if isinstance(val, str):
        cleaned = val.strip().replace(",", "")
        if not cleaned:
            return None
        try:
            return Decimal(cleaned)
        except InvalidOperation:
            return None
    return None


def _active_only(facts: Sequence[FactRecord]) -> list[FactRecord]:
    return [f for f in facts if f.status == "active"]


def _score(total: int, failed: int) -> float:
    if total == 0:
        return 1.0
    return max(0.0, (total - failed) / total)


def group_facts_by_entity(facts: Sequence[FactRecord]) -> dict[str, dict[str, Any]]:
    """Build entity_id -> {attribute: value} mapping from active facts."""
    grouped: dict[str, dict[str, Any]] = defaultdict(dict)
    for fact in _active_only(facts):
        grouped[fact.entity_id][fact.attribute] = fact.value
    return dict(grouped)


def validate_numerical_integrity(
    original_facts: Sequence[FactRecord],
    candidate_facts: Sequence[FactRecord],
    *,
    tolerance: Decimal = Decimal("0"),
) -> ValidationCheckResult:
    """Validate exact Decimal precision, sign, and unit preservation for numeric facts."""
    orig_numeric = [f for f in _active_only(original_facts) if f.is_numerical()]
    cand_map: dict[tuple[str, str, str, str, str], FactRecord] = {
        f.scoped_binding_key: f for f in _active_only(candidate_facts)
    }

    issues: list[ValidationIssue] = []
    failed = 0

    for orig in orig_numeric:
        cand = cand_map.get(orig.scoped_binding_key)
        if cand is None:
            failed += 1
            issues.append(
                ValidationIssue(
                    code="MISSING_NUMERICAL_FACT",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="numerical_integrity",
                    message=f"Missing numerical fact {orig.entity_id}.{orig.attribute} (original={orig.value}).",
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected={"value": serialize_value(orig.value), "unit": orig.unit},
                    actual=None,
                    source=orig.source,
                )
            )
            continue

        orig_dec = orig.as_decimal()
        cand_dec = cand.as_decimal()
        fact_failed = False

        if orig_dec is not None and cand_dec is None:
            fact_failed = True
            issues.append(
                ValidationIssue(
                    code="NUMERICAL_CORRUPTION",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="numerical_integrity",
                    message=(
                        f"Numerical value for {orig.entity_id}.{orig.attribute} corrupted to non-numeric "
                        f"{cand.value!r} (original={orig_dec})."
                    ),
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected=serialize_value(orig_dec),
                    actual=serialize_value(cand.value),
                    source=orig.source,
                )
            )
        elif orig_dec is not None and cand_dec is not None:
            # Explicit sign flip check (even when tolerance is non-zero).
            if (orig_dec < 0) != (cand_dec < 0) and (orig_dec != 0 or cand_dec != 0):
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="SIGN_FLIP",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="numerical_integrity",
                        message=(
                            f"Sign flip detected for {orig.entity_id}.{orig.attribute}: "
                            f"original={orig_dec}, reconstructed={cand_dec}."
                        ),
                        entity_id=orig.entity_id,
                        attribute=orig.attribute,
                        fact_id=orig.fact_id,
                        expected=serialize_value(orig_dec),
                        actual=serialize_value(cand_dec),
                        source=orig.source,
                    )
                )
            elif abs(orig_dec - cand_dec) > tolerance:
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="NUMERICAL_VALUE_MISMATCH",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="numerical_integrity",
                        message=(
                            f"Numerical mismatch for {orig.entity_id}.{orig.attribute}: "
                            f"original={orig_dec}, reconstructed={cand_dec}."
                        ),
                        entity_id=orig.entity_id,
                        attribute=orig.attribute,
                        fact_id=orig.fact_id,
                        expected=serialize_value(orig_dec),
                        actual=serialize_value(cand_dec),
                        source=orig.source,
                    )
                )

        # Unit preservation check (always exact).
        if (orig.unit or None) != (cand.unit or None):
            fact_failed = True
            issues.append(
                ValidationIssue(
                    code="UNIT_MISMATCH",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="numerical_integrity",
                    message=(
                        f"Unit mismatch for {orig.entity_id}.{orig.attribute}: "
                        f"original={orig.unit!r}, reconstructed={cand.unit!r}."
                    ),
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected={"value": serialize_value(orig.value), "unit": orig.unit},
                    actual={"value": serialize_value(cand.value), "unit": cand.unit},
                    source=orig.source,
                )
            )

        if fact_failed:
            failed += 1

    total = len(orig_numeric)
    return ValidationCheckResult(
        check_name="numerical_integrity",
        passed=failed == 0 and len(issues) == 0,
        score=_score(total, failed),
        total_checked=total,
        failed_count=failed,
        issues=tuple(issues),
    )


def validate_relationship_integrity(
    original_facts: Sequence[FactRecord],
    candidate_facts: Sequence[FactRecord],
) -> ValidationCheckResult:
    """Validate entity-attribute-value bindings, row grouping, and detect swapped values.

    Crucially catches swapped Product A <-> Product B values even when the
    global multiset of numbers is identical.
    """
    orig_active = _active_only(original_facts)
    cand_active = _active_only(candidate_facts)

    orig_map = {f.scoped_binding_key: f for f in orig_active}
    cand_map = {f.scoped_binding_key: f for f in cand_active}

    # Index original values per (scope, attribute) to detect cross-entity swaps.
    orig_by_attr_val: dict[tuple[str, str, str, str, str], list[FactRecord]] = defaultdict(list)
    for f in orig_active:
        orig_by_attr_val[(f.owner_id, f.session_id, f.agent_id, f.attribute, canonical_value_key(f.value))].append(f)

    issues: list[ValidationIssue] = []
    failed = 0
    total = len(orig_map)

    for key, orig in orig_map.items():
        cand = cand_map.get(key)
        if cand is None:
            failed += 1
            issues.append(
                ValidationIssue(
                    code="MISSING_FACT_BINDING",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="relationship_integrity",
                    message=f"Missing entity-attribute binding {orig.entity_id}.{orig.attribute}.",
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected=serialize_value(orig.value),
                    actual=None,
                    source=orig.source,
                )
            )
            continue

        binding_failed = False
        orig_vk = canonical_value_key(orig.value)
        cand_vk = canonical_value_key(cand.value)
        if orig_vk != cand_vk or (orig.unit or None) != (cand.unit or None):
            binding_failed = True
            # Detect whether cand.value originally belonged to a different entity for this attribute!
            swap_sources = [
                other
                for other in orig_by_attr_val.get(
                    (orig.owner_id, orig.session_id, orig.agent_id, orig.attribute, cand_vk), []
                )
                if other.entity_id != orig.entity_id
            ]
            if swap_sources:
                swap_partner = swap_sources[0]
                issues.append(
                    ValidationIssue(
                        code="ENTITY_VALUE_SWAP",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="relationship_integrity",
                        message=(
                            f"Value swap detected on attribute '{orig.attribute}': "
                            f"{orig.entity_id}.{orig.attribute} changed from {orig.value} to {cand.value} "
                            f"(value originally belonged to {swap_partner.entity_id})."
                        ),
                        entity_id=orig.entity_id,
                        attribute=orig.attribute,
                        fact_id=orig.fact_id,
                        expected={
                            "entity_id": orig.entity_id,
                            "attribute": orig.attribute,
                            "value": serialize_value(orig.value),
                            "unit": orig.unit,
                        },
                        actual={
                            "entity_id": orig.entity_id,
                            "attribute": orig.attribute,
                            "value": serialize_value(cand.value),
                            "unit": cand.unit,
                            "swapped_from_entity": swap_partner.entity_id,
                        },
                        source=orig.source,
                    )
                )
            else:
                issues.append(
                    ValidationIssue(
                        code="ENTITY_BINDING_MISMATCH",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="relationship_integrity",
                        message=(
                            f"Binding mismatch for {orig.entity_id}.{orig.attribute}: "
                            f"original={orig.value} ({orig.unit}), reconstructed={cand.value} ({cand.unit})."
                        ),
                        entity_id=orig.entity_id,
                        attribute=orig.attribute,
                        fact_id=orig.fact_id,
                        expected={"value": serialize_value(orig.value), "unit": orig.unit},
                        actual={"value": serialize_value(cand.value), "unit": cand.unit},
                        source=orig.source,
                    )
                )

        # Preserve row/relationship grouping identity.
        if orig.relationship_id != cand.relationship_id:
            binding_failed = True
            issues.append(
                ValidationIssue(
                    code="RELATIONSHIP_GROUP_MISMATCH",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="relationship_integrity",
                    message=(
                        f"Relationship group changed for {orig.entity_id}.{orig.attribute}: "
                        f"original={orig.relationship_id!r}, reconstructed={cand.relationship_id!r}."
                    ),
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected=orig.relationship_id,
                    actual=cand.relationship_id,
                    source=orig.source,
                )
            )

        # Preserve source document attribution (RAG-001).
        orig_doc = orig.source.document_id if orig.source else None
        cand_doc = cand.source.document_id if cand.source else None
        if orig_doc != cand_doc:
            binding_failed = True
            issues.append(
                ValidationIssue(
                    code="SOURCE_ATTRIBUTION_MISMATCH",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="relationship_integrity",
                    message=(
                        f"Source attribution changed for {orig.entity_id}.{orig.attribute}: "
                        f"original={orig_doc!r}, reconstructed={cand_doc!r}."
                    ),
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected=orig_doc,
                    actual=cand_doc,
                    source=orig.source,
                )
            )

        # Preserve human-readable label (important when labels are duplicated).
        if orig.entity_label != cand.entity_label:
            binding_failed = True
            issues.append(
                ValidationIssue(
                    code="ENTITY_LABEL_MISMATCH",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="relationship_integrity",
                    message=(
                        f"Entity label changed for {orig.entity_id}.{orig.attribute}: "
                        f"original={orig.entity_label!r}, reconstructed={cand.entity_label!r}."
                    ),
                    entity_id=orig.entity_id,
                    attribute=orig.attribute,
                    fact_id=orig.fact_id,
                    expected=orig.entity_label,
                    actual=cand.entity_label,
                    source=orig.source,
                )
            )

        if binding_failed:
            failed += 1

    # Detect unexpected injected bindings.
    for key, cand in cand_map.items():
        if key not in orig_map:
            failed += 1
            total += 1
            issues.append(
                ValidationIssue(
                    code="UNEXPECTED_FACT_BINDING",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="relationship_integrity",
                    message=f"Unexpected entity-attribute binding introduced: {cand.entity_id}.{cand.attribute}={cand.value}.",
                    entity_id=cand.entity_id,
                    attribute=cand.attribute,
                    fact_id=cand.fact_id,
                    expected=None,
                    actual=serialize_value(cand.value),
                    source=cand.source,
                )
            )

    return ValidationCheckResult(
        check_name="relationship_integrity",
        passed=failed == 0 and len(issues) == 0,
        score=_score(total, failed),
        total_checked=total,
        failed_count=failed,
        issues=tuple(issues),
    )


def validate_referential_integrity(facts: Sequence[FactRecord]) -> ValidationCheckResult:
    """Validate provenance, immutability, uniqueness of active bindings, and version lineage."""
    by_id: dict[str, FactRecord] = {f.fact_id: f for f in facts}
    active_seen: dict[tuple[str, str, str, str, str], FactRecord] = {}
    versions_by_key: dict[tuple[str, str, str, str, str], list[FactRecord]] = defaultdict(list)

    issues: list[ValidationIssue] = []
    failed = 0

    for fact in facts:
        fact_failed = False
        versions_by_key[fact.scoped_binding_key].append(fact)

        if fact.immutable is not True:
            fact_failed = True
            issues.append(
                ValidationIssue(
                    code="MUTABILITY_VIOLATION",
                    severity=ValidationSeverity.CRITICAL,
                    check_name="referential_integrity",
                    message=f"Fact {fact.fact_id} is not marked immutable.",
                    entity_id=fact.entity_id,
                    attribute=fact.attribute,
                    fact_id=fact.fact_id,
                    expected=True,
                    actual=fact.immutable,
                    source=fact.source,
                )
            )

        if fact.status == "active":
            if fact.source is None or not fact.source.is_valid():
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="MISSING_SOURCE_REF",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="referential_integrity",
                        message=f"Active fact {fact.fact_id} ({fact.entity_id}.{fact.attribute}) lacks a valid SourceRef.",
                        entity_id=fact.entity_id,
                        attribute=fact.attribute,
                        fact_id=fact.fact_id,
                        expected="valid SourceRef",
                        actual=None,
                    )
                )
            existing = active_seen.get(fact.scoped_binding_key)
            if existing is not None:
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="DUPLICATE_ACTIVE_FACT",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="referential_integrity",
                        message=(
                            f"Multiple active facts for {fact.entity_id}.{fact.attribute} "
                            f"in scope {fact.scope.label()}: {existing.fact_id} and {fact.fact_id}."
                        ),
                        entity_id=fact.entity_id,
                        attribute=fact.attribute,
                        fact_id=fact.fact_id,
                        expected=existing.fact_id,
                        actual=fact.fact_id,
                        source=fact.source,
                    )
                )
            else:
                active_seen[fact.scoped_binding_key] = fact

        elif fact.status == "superseded" and fact.corrected_by:
            successor = by_id.get(fact.corrected_by)
            if successor is None:
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="BROKEN_LINEAGE",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="referential_integrity",
                        message=f"Superseded fact {fact.fact_id} references missing successor {fact.corrected_by}.",
                        entity_id=fact.entity_id,
                        attribute=fact.attribute,
                        fact_id=fact.fact_id,
                        expected=fact.corrected_by,
                        actual=None,
                        source=fact.source,
                    )
                )
            elif successor.version <= fact.version:
                fact_failed = True
                issues.append(
                    ValidationIssue(
                        code="INVALID_VERSION_ORDER",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="referential_integrity",
                        message=(
                            f"Superseded fact {fact.fact_id} (v{fact.version}) points to "
                            f"{successor.fact_id} with non-increasing version v{successor.version}."
                        ),
                        entity_id=fact.entity_id,
                        attribute=fact.attribute,
                        fact_id=fact.fact_id,
                        expected=f"> {fact.version}",
                        actual=successor.version,
                        source=fact.source,
                    )
                )

        if fact_failed:
            failed += 1

    # Detect duplicate version numbers for the same scoped binding key.
    for key, grp in versions_by_key.items():
        seen_versions: set[int] = set()
        for f in grp:
            if f.version in seen_versions:
                failed += 1
                issues.append(
                    ValidationIssue(
                        code="DUPLICATE_FACT_VERSION",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="referential_integrity",
                        message=f"Duplicate version v{f.version} for {f.entity_id}.{f.attribute}.",
                        entity_id=f.entity_id,
                        attribute=f.attribute,
                        fact_id=f.fact_id,
                        expected="unique version",
                        actual=f.version,
                        source=f.source,
                    )
                )
            seen_versions.add(f.version)

    total = len(facts)
    return ValidationCheckResult(
        check_name="referential_integrity",
        passed=failed == 0 and len(issues) == 0,
        score=_score(total, failed),
        total_checked=total,
        failed_count=failed,
        issues=tuple(issues),
    )


def validate_calculation_integrity(
    entity_records: Mapping[str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    rules: Sequence[CalculationRule],
) -> ValidationCheckResult:
    """Validate deterministic Decimal business rules across entity records."""
    if not rules:
        return ValidationCheckResult(
            check_name="calculation_integrity",
            passed=True,
            score=1.0,
            total_checked=0,
            failed_count=0,
            issues=(),
        )

    if isinstance(entity_records, Mapping):
        items = [(str(ent_id), rec) for ent_id, rec in entity_records.items()]
    else:
        items = [
            (str(rec.get("entity_id") or rec.get("id") or f"row_{idx}"), rec)
            for idx, rec in enumerate(entity_records, start=1)
        ]

    issues: list[ValidationIssue] = []
    total = 0
    failed = 0

    for entity_id, rec in items:
        for rule in rules:
            if rule.target_field not in rec:
                continue
            if any(req not in rec for req in rule.required_fields):
                continue

            total += 1
            actual_dec = _to_decimal(rec[rule.target_field])
            if actual_dec is None:
                failed += 1
                issues.append(
                    ValidationIssue(
                        code="CALCULATION_INVALID_TARGET",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="calculation_integrity",
                        message=(
                            f"Rule '{rule.name}' failed on {entity_id}.{rule.target_field}: "
                            f"value {rec[rule.target_field]!r} is not numeric."
                        ),
                        entity_id=entity_id,
                        attribute=rule.target_field,
                        expected="numeric value",
                        actual=serialize_value(rec[rule.target_field]),
                    )
                )
                continue

            numeric_env: dict[str, Decimal] = {}
            parse_ok = True
            for k, v in rec.items():
                d = _to_decimal(v)
                if d is not None:
                    numeric_env[k] = d
            for req in rule.required_fields:
                if req not in numeric_env:
                    parse_ok = False
                    break
            if not parse_ok:
                failed += 1
                issues.append(
                    ValidationIssue(
                        code="CALCULATION_INVALID_OPERAND",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="calculation_integrity",
                        message=f"Rule '{rule.name}' on {entity_id} has non-numeric operands.",
                        entity_id=entity_id,
                        attribute=rule.target_field,
                        expected="numeric operands",
                        actual=serialize_value({r: rec.get(r) for r in rule.required_fields}),
                    )
                )
                continue

            expected_dec = rule.formula(numeric_env)
            if abs(expected_dec - actual_dec) > rule.tolerance:
                failed += 1
                issues.append(
                    ValidationIssue(
                        code="CALCULATION_MISMATCH",
                        severity=ValidationSeverity.CRITICAL,
                        check_name="calculation_integrity",
                        message=(
                            f"Calculation rule '{rule.name}' violated for {entity_id}.{rule.target_field}: "
                            f"expected={expected_dec}, actual={actual_dec}."
                        ),
                        entity_id=entity_id,
                        attribute=rule.target_field,
                        expected=serialize_value(expected_dec),
                        actual=serialize_value(actual_dec),
                    )
                )

    return ValidationCheckResult(
        check_name="calculation_integrity",
        passed=failed == 0 and len(issues) == 0,
        score=_score(total, failed),
        total_checked=total,
        failed_count=failed,
        issues=tuple(issues),
    )


def validate_compaction_integrity(
    original_facts: Sequence[FactRecord],
    candidate_facts: Sequence[FactRecord],
    *,
    calculation_rules: Sequence[CalculationRule] | None = None,
    numerical_tolerance: Decimal = Decimal("0"),
    all_lineage_facts: Sequence[FactRecord] | None = None,
) -> IntegrityReport:
    """Run all deterministic validators and produce a strict fail-closed IntegrityReport."""
    numerical = validate_numerical_integrity(
        original_facts,
        candidate_facts,
        tolerance=numerical_tolerance,
    )
    relationship = validate_relationship_integrity(
        original_facts,
        candidate_facts,
    )
    referential = validate_referential_integrity(
        all_lineage_facts if all_lineage_facts is not None else candidate_facts
    )
    calculation = validate_calculation_integrity(
        group_facts_by_entity(candidate_facts),
        calculation_rules or (),
    )
    return IntegrityReport.from_checks((numerical, relationship, referential, calculation))
