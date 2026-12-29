"""Context Integrity Engine unit tests and full benchmark suite.

Covers:
- Classifier deterministic segmentation across all segment types
- FactRecord immutability and provenance enforcement
- Exact reproduction of the Product A / Product B swapped-price corruption
- NUM-001 .. NUM-005 (100 facts, similar values, exact decimals, signs, units)
- TAB-001 .. TAB-002 (1,000-row CSV relationships, duplicate labels)
- RAG-001 .. RAG-003 (multi-doc attribution, conflicting docs, doc versioning)
- AGT-001 .. AGT-002 (multi-agent isolation, handoff preservation)
- CMP-001 .. CMP-003 (repeated compaction, CAS concurrency, rollback on failure)
"""
from __future__ import annotations

import threading
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal

import pytest

from llm_gateway.context_intelligence import (
    AtomicCompactionCoordinator,
    CompactionStrategy,
    FactRecord,
    FactRegistry,
    FactScope,
    IntegrityValidationError,
    SegmentType,
    SourceRef,
    ValidationSeverity,
    VersionConflictError,
    classify_messages,
    classify_text,
    group_facts_by_entity,
    multiply_rule,
    sum_rule,
    validate_calculation_integrity,
    validate_compaction_integrity,
    validate_numerical_integrity,
    validate_referential_integrity,
    validate_relationship_integrity,
)


def _src(doc_id: str = "doc_1", chunk_id: str | None = "chunk_1", page: int | None = 1) -> SourceRef:
    return SourceRef(document_id=doc_id, chunk_id=chunk_id, page=page)


# ---------------------------------------------------------------------------
# Exact reproduction of the Product A / Product B swapped-price corruption
# ---------------------------------------------------------------------------


def test_reproduce_product_a_b_swapped_price_corruption() -> None:
    """Swapping Product A and Product B prices keeps the numeric multiset identical,
    yet relationship, calculation, and fail-closed integrity validators MUST reject it.
    """
    registry = FactRegistry()
    scope = FactScope(owner_id="acme", session_id="s_sales", agent_id="analyst")
    src = _src("sales_sheet", "c1", 1)

    original_payload = {
        "Product A": {"qty": 120, "price": Decimal("450"), "revenue": Decimal("54000")},
        "Product B": {"qty": 80, "price": Decimal("650"), "revenue": Decimal("52000")},
    }
    original_facts = registry.ingest_json(
        original_payload,
        dataset_id="sales_q4",
        source=src,
        unit_map={"price": "USD", "revenue": "USD"},
        scope=scope,
    )

    # Simulate LLM compaction swapping prices between Product A and Product B
    # while leaving quantities and revenues unchanged.
    corrupted_facts: list[FactRecord] = []
    for fact in original_facts:
        if fact.entity_id == "Product A" and fact.attribute == "price":
            corrupted_facts.append(replace(fact, value=Decimal("650")))
        elif fact.entity_id == "Product B" and fact.attribute == "price":
            corrupted_facts.append(replace(fact, value=Decimal("450")))
        else:
            corrupted_facts.append(fact)

    # Sanity check: the global multiset of numbers is IDENTICAL!
    orig_nums = sorted(f.as_decimal() for f in original_facts if f.is_numerical())
    corr_nums = sorted(f.as_decimal() for f in corrupted_facts if f.is_numerical())
    assert orig_nums == corr_nums == [
        Decimal("80"),
        Decimal("120"),
        Decimal("450"),
        Decimal("650"),
        Decimal("52000"),
        Decimal("54000"),
    ]

    # Relationship integrity catches both cross-entity swaps explicitly.
    rel_res = validate_relationship_integrity(original_facts, corrupted_facts)
    assert rel_res.passed is False
    swap_issues = [i for i in rel_res.issues if i.code == "ENTITY_VALUE_SWAP"]
    assert len(swap_issues) == 2
    by_entity = {i.entity_id: i for i in swap_issues}
    assert by_entity["Product A"].expected["value"] == "450"
    assert by_entity["Product A"].actual["value"] == "650"
    assert by_entity["Product A"].actual["swapped_from_entity"] == "Product B"
    assert by_entity["Product B"].expected["value"] == "650"
    assert by_entity["Product B"].actual["value"] == "450"
    assert by_entity["Product B"].actual["swapped_from_entity"] == "Product A"

    # Calculation integrity catches both broken revenue = qty * price rules.
    rev_rule = multiply_rule("revenue_check", "revenue", "qty", "price")
    calc_res = validate_calculation_integrity(group_facts_by_entity(corrupted_facts), [rev_rule])
    assert calc_res.passed is False
    calc_by_entity = {i.entity_id: i for i in calc_res.issues}
    assert calc_by_entity["Product A"].expected == "78000"
    assert calc_by_entity["Product A"].actual == "54000"
    assert calc_by_entity["Product B"].expected == "36000"
    assert calc_by_entity["Product B"].actual == "52000"

    # Combined fail-closed report emits structured CRITICAL alert payload.
    report = validate_compaction_integrity(
        original_facts,
        corrupted_facts,
        calculation_rules=[rev_rule],
    )
    assert report.passed is False
    assert report.alert_payload is not None
    assert report.alert_payload["title"] == "CRITICAL: CONTEXT INTEGRITY FAILURE"
    assert report.alert_payload["verdict"] == "REJECTED"
    assert len(report.alert_payload["mismatches"]) >= 4


# ---------------------------------------------------------------------------
# Classifier & Immutability unit tests
# ---------------------------------------------------------------------------


def test_classifier_splits_mixed_context_deterministically() -> None:
    messages = [
        {"role": "system", "content": "You are a strict financial auditor."},
        {
            "role": "user",
            "content": (
                "Please review this summary.\n\n"
                "```json\n{\"Product A\": {\"qty\": 120, \"price\": 450}}\n```\n\n"
                "| Product | Qty | Price |\n"
                "| --- | --- | --- |\n"
                "| Product A | 120 | $450.00 |\n"
                "| Product B | 80 | $650.00 |\n\n"
                "product,qty,price\n"
                "Widget,10,5.50\n"
                "Gadget,20,7.25\n\n"
                "<evidence doc_id=\"policy_v2\" chunk_id=\"c7\" page=\"4\">Refund window is 30 days.</evidence>\n\n"
                "```python\ndef total(q, p):\n    return q * p\n```\n\n"
                "Traceback (most recent call last):\n"
                "  File \"app.py\", line 12, in <module>\n"
                "ValueError: bad price\n\n"
                "DECISION: Approve Q4 pricing.\n\n"
                "<agent_state agent=\"billing\">step=verified</agent_state>\n\n"
                "Gross Margin: 42.5%"
            ),
        },
    ]

    segments = classify_messages(messages)
    types = [s.segment_type for s in segments]

    assert SegmentType.INSTRUCTION in types
    assert SegmentType.CONVERSATION in types
    assert SegmentType.STRUCTURED_DATA in types
    assert SegmentType.RAG_EVIDENCE in types
    assert SegmentType.CODE in types
    assert SegmentType.ERROR in types
    assert SegmentType.DECISION in types
    assert SegmentType.AGENT_STATE in types
    assert SegmentType.NUMERICAL_FACT in types

    rag_segs = [s for s in segments if s.segment_type == SegmentType.RAG_EVIDENCE]
    assert rag_segs[0].source is not None
    assert rag_segs[0].source.document_id == "policy_v2"
    assert rag_segs[0].source.chunk_id == "c7"
    assert rag_segs[0].source.page == 4

    # Deterministic IDs and content hashes across runs.
    segments_again = classify_messages(messages)
    assert [(s.segment_id, s.content_hash) for s in segments] == [
        (s.segment_id, s.content_hash) for s in segments_again
    ]


def test_fact_record_is_immutable() -> None:
    fact = FactRecord(
        fact_id="fact_1",
        entity_id="ent_1",
        attribute="price",
        value=Decimal("100.00"),
        data_type="decimal",
        unit="USD",
        source=_src(),
    )
    with pytest.raises(FrozenInstanceError):
        fact.value = Decimal("200.00")  # type: ignore[misc]

    with pytest.raises(ValueError, match="immutable"):
        FactRecord(
            fact_id="fact_2",
            entity_id="ent_1",
            attribute="price",
            value=Decimal("100.00"),
            data_type="decimal",
            source=_src(),
            immutable=False,
        )


def test_compact_reference_does_not_flatten_numbers() -> None:
    registry = FactRegistry()
    scope = FactScope(owner_id="t1", session_id="s1", agent_id="a1")
    registry.ingest_json(
        {"Product A": {"qty": 120, "price": "450.00", "revenue": "54000.00"}},
        dataset_id="sales_q4",
        source=_src("sales_doc"),
        scope=scope,
    )
    ref = registry.render_compact_reference("sales_q4", scope=scope)
    assert "FACT_REGISTRY_REF" in ref
    assert "dataset=sales_q4" in ref
    assert "fact_ids=[" in ref
    # Must NOT inline raw financial values into prose summary text.
    assert "54000" not in ref
    assert "450.00" not in ref


# ---------------------------------------------------------------------------
# NUM-001 .. NUM-005
# ---------------------------------------------------------------------------


def test_num_001_hundred_facts_unchanged_and_strict_fail_closed() -> None:
    registry = FactRegistry()
    src = _src("metrics_100")
    facts = [
        registry.register_fact(
            entity_id=f"metric_{i:03d}",
            attribute="value",
            value=Decimal(f"{i * 10 + 1}.{i % 100:02d}"),
            unit="USD",
            source=src,
        )
        for i in range(1, 101)
    ]

    report_ok = validate_compaction_integrity(facts, facts)
    assert report_ok.passed is True
    assert report_ok.average_score == 1.0
    assert report_ok.alert_payload is None

    # Corrupt ONLY 1 out of 100 facts: average score is > 0.99, MUST STILL FAIL!
    corrupted = list(facts)
    corrupted[50] = replace(corrupted[50], value=corrupted[50].value + Decimal("0.01"))

    report_bad = validate_compaction_integrity(facts, corrupted)
    assert report_bad.average_score >= 0.99
    assert report_bad.passed is False
    assert len(report_bad.critical_failures) >= 1
    assert report_bad.alert_payload is not None
    assert report_bad.alert_payload["title"] == "CRITICAL: CONTEXT INTEGRITY FAILURE"


def test_num_002_similar_values_no_swap() -> None:
    registry = FactRegistry()
    src = _src("similar_nums")
    values = ["100.01", "100.02", "100.03", "100.10", "100.20", "1000.01"]
    facts = [
        registry.register_fact(entity_id=f"sku_{idx}", attribute="price", value=val, unit="USD", source=src)
        for idx, val in enumerate(values)
    ]
    assert validate_compaction_integrity(facts, facts).passed is True

    # Swap 100.01 and 100.02
    swapped = list(facts)
    swapped[0] = replace(facts[0], value=Decimal("100.02"))
    swapped[1] = replace(facts[1], value=Decimal("100.01"))
    rel = validate_relationship_integrity(facts, swapped)
    assert rel.passed is False
    assert all(i.code == "ENTITY_VALUE_SWAP" for i in rel.issues)


def test_num_003_exact_decimals_no_rounding_drift() -> None:
    registry = FactRegistry()
    src = _src("precision_doc")
    f1 = registry.register_fact(entity_id="item_1", attribute="unit_price", value="19.9950", unit="USD", source=src)
    f2 = registry.register_fact(entity_id="item_2", attribute="rate", value="0.123456789", source=src)
    f3 = registry.register_fact(entity_id="item_3", attribute="subtotal", value="0.10", source=src)
    f4 = registry.register_fact(entity_id="item_3", attribute="tax", value="0.20", source=src)
    f5 = registry.register_fact(entity_id="item_3", attribute="total", value="0.30", source=src)

    assert validate_compaction_integrity(
        [f1, f2, f3, f4, f5],
        [f1, f2, f3, f4, f5],
        calculation_rules=[sum_rule("sum_total", "total", ("subtotal", "tax"))],
    ).passed is True

    # Rounded 19.9950 -> 20.00 MUST fail with tolerance=0.
    rounded = [replace(f1, value=Decimal("20.00")), f2, f3, f4, f5]
    res = validate_numerical_integrity([f1, f2, f3, f4, f5], rounded)
    assert res.passed is False
    assert res.issues[0].code == "NUMERICAL_VALUE_MISMATCH"
    assert res.issues[0].expected == "19.9950"
    assert res.issues[0].actual == "20.00"


def test_num_004_negative_signs_preserved() -> None:
    registry = FactRegistry()
    src = _src("ledger")
    f_loss = registry.register_fact(entity_id="acct_1", attribute="balance", value="-$450.25", source=src)
    assert f_loss.value == Decimal("-450.25")
    assert f_loss.unit == "USD"

    assert validate_numerical_integrity([f_loss], [f_loss]).passed is True

    flipped = replace(f_loss, value=Decimal("450.25"))
    res = validate_numerical_integrity([f_loss], [flipped], tolerance=Decimal("1000"))
    assert res.passed is False
    assert res.issues[0].code == "SIGN_FLIP"


def test_num_005_currency_and_units_preserved() -> None:
    registry = FactRegistry()
    src = _src("units_doc")
    f_usd = registry.register_fact(entity_id="p1", attribute="price", value="$450.00", source=src)
    f_eur = registry.register_fact(entity_id="p2", attribute="price", value="€450.00", source=src)
    f_pct = registry.register_fact(entity_id="p3", attribute="discount", value="15%", source=src)
    f_kg = registry.register_fact(entity_id="p4", attribute="weight", value="25kg", source=src)

    assert f_usd.unit == "USD"
    assert f_eur.unit == "EUR"
    assert f_pct.unit == "%"
    assert f_kg.unit == "kg"

    # Changing USD -> EUR with identical number MUST fail!
    bad_unit = [replace(f_usd, unit="EUR"), f_eur, f_pct, f_kg]
    res = validate_numerical_integrity([f_usd, f_eur, f_pct, f_kg], bad_unit)
    assert res.passed is False
    assert res.issues[0].code == "UNIT_MISMATCH"
    assert res.issues[0].expected["unit"] == "USD"
    assert res.issues[0].actual["unit"] == "EUR"

    # Dropping '%' unit MUST fail!
    dropped_unit = [f_usd, f_eur, replace(f_pct, unit=None), f_kg]
    res2 = validate_numerical_integrity([f_usd, f_eur, f_pct, f_kg], dropped_unit)
    assert res2.passed is False
    assert res2.issues[0].code == "UNIT_MISMATCH"


# ---------------------------------------------------------------------------
# TAB-001 .. TAB-002
# ---------------------------------------------------------------------------


def test_tab_001_thousand_row_csv_relationships_preserved() -> None:
    lines = ["id,name,qty,price,revenue"]
    for i in range(1, 1001):
        qty = (i % 50) + 1
        price = Decimal(f"{10 + (i % 200)}.{i % 100:02d}")
        revenue = qty * price
        lines.append(f"P{i:04d},Item_{i:04d},{qty},{price},{revenue}")
    csv_text = "\n".join(lines)

    registry = FactRegistry()
    facts = registry.ingest_csv(
        csv_text,
        dataset_id="big_csv",
        source=_src("orders.csv", "full"),
        unit_map={"price": "USD", "revenue": "USD"},
    )
    assert len(facts) == 5000

    rev_rule = multiply_rule("revenue_check", "revenue", "qty", "price")
    report_ok = validate_compaction_integrity(facts, facts, calculation_rules=[rev_rule])
    assert report_ok.passed is True
    assert report_ok.average_score == 1.0

    # Swap price between row 742 and row 743 -> MUST fail closed!
    p742_idx = next(i for i, f in enumerate(facts) if f.entity_id == "P0742" and f.attribute == "price")
    p743_idx = next(i for i, f in enumerate(facts) if f.entity_id == "P0743" and f.attribute == "price")
    corrupted = list(facts)
    corrupted[p742_idx] = replace(facts[p742_idx], value=facts[p743_idx].value)
    corrupted[p743_idx] = replace(facts[p743_idx], value=facts[p742_idx].value)

    report_bad = validate_compaction_integrity(facts, corrupted, calculation_rules=[rev_rule])
    assert report_bad.passed is False
    swap_ids = {i.entity_id for i in report_bad.issues if i.code == "ENTITY_VALUE_SWAP"}
    assert swap_ids == {"P0742", "P0743"}


def test_tab_002_duplicate_labels_handled_safely() -> None:
    csv_text = (
        "name,qty,price\n"
        "Widget,10,100.00\n"
        "Widget,25,250.00\n"
        "Widget,40,400.00\n"
    )
    registry = FactRegistry()
    facts = registry.ingest_csv(
        csv_text,
        dataset_id="dups",
        source=_src("dups.csv"),
        unit_map={"price": "USD"},
    )
    entities = sorted({f.entity_id for f in facts})
    assert len(entities) == 3  # Zero collisions / overwrites!
    assert len({f.relationship_id for f in facts}) == 3

    # Human label preserved on all 3 rows.
    for ent_id in entities:
        ent_facts = {f.attribute: f for f in registry.get_entity_facts(ent_id)}
        assert ent_facts["name"].value == "Widget"
        assert ent_facts["qty"].entity_label == "Widget"

    # Distinct values remain intact.
    prices = sorted(f.value for f in facts if f.attribute == "price")
    assert prices == [Decimal("100.00"), Decimal("250.00"), Decimal("400.00")]

    assert validate_referential_integrity(facts).passed is True


# ---------------------------------------------------------------------------
# RAG-001 .. RAG-003
# ---------------------------------------------------------------------------


def test_rag_001_multi_doc_source_attribution() -> None:
    registry = FactRegistry()
    f_a = registry.register_fact(
        entity_id="claim_sla",
        attribute="uptime_target",
        value="99.95%",
        source=_src("contract_a", "c2", 3),
    )
    f_b = registry.register_fact(
        entity_id="claim_penalty",
        attribute="credit_pct",
        value="10%",
        source=_src("contract_b", "c5", 7),
    )

    assert validate_compaction_integrity([f_a, f_b], [f_a, f_b]).passed is True

    # Mis-attributing claim_sla to contract_b MUST fail!
    misattributed = [replace(f_a, source=_src("contract_b", "c2", 3)), f_b]
    rel = validate_relationship_integrity([f_a, f_b], misattributed)
    assert rel.passed is False
    assert rel.issues[0].code == "SOURCE_ATTRIBUTION_MISMATCH"
    assert rel.issues[0].expected == "contract_a"
    assert rel.issues[0].actual == "contract_b"


def test_rag_002_conflicting_docs_preserved() -> None:
    registry = FactRegistry()
    f1 = registry.register_fact(
        entity_id="policy:refund",
        attribute="window_days",
        value=30,
        unit="days",
        source=_src("doc_v1_2025", "c1", 2),
        conflict_policy="preserve_both",
    )
    f2 = registry.register_fact(
        entity_id="policy:refund",
        attribute="window_days",
        value=60,
        unit="days",
        source=_src("doc_partner_2025", "c4", 5),
        conflict_policy="preserve_both",
    )

    claims = registry.get_entity_claims("policy:refund", "window_days")
    assert len(claims) == 2
    assert {c.status for c in claims} == {"active"}
    assert {c.value for c in claims} == {Decimal("30"), Decimal("60")}
    assert {c.source.document_id for c in claims if c.source} == {"doc_v1_2025", "doc_partner_2025"}
    assert f1.fact_id != f2.fact_id

    conflicts = registry.get_conflicts()
    assert len(conflicts) == 1
    assert conflicts[0].existing_fact_id == f1.fact_id
    assert conflicts[0].conflicting_fact_id == f2.fact_id

    # Unique active keys still hold -> referential integrity passes!
    assert validate_referential_integrity(registry.get_all_facts()).passed is True


def test_rag_003_updated_doc_versioned_correctly() -> None:
    registry = FactRegistry()
    v1 = registry.register_fact(
        entity_id="policy:retention",
        attribute="days",
        value=90,
        unit="days",
        source=_src("retention_policy", "c1", 1),
    )
    v2 = registry.update_fact(
        entity_id="policy:retention",
        attribute="days",
        new_value=180,
        unit="days",
        source=_src("retention_policy_v2", "c1", 1),
    )

    history = registry.get_fact_history("policy:retention", "days")
    assert len(history) == 2
    assert history[0].fact_id == v1.fact_id
    assert history[0].version == 1
    assert history[0].status == "superseded"
    assert history[0].corrected_by == v2.fact_id
    assert history[0].value == Decimal("90")

    assert history[1].fact_id == v2.fact_id
    assert history[1].version == 2
    assert history[1].status == "active"
    assert history[1].corrected_by is None
    assert history[1].value == Decimal("180")

    assert validate_referential_integrity(history).passed is True

    # Verify broken lineage is detected.
    broken = [replace(history[0], corrected_by="fact_nonexistent"), history[1]]
    ref_bad = validate_referential_integrity(broken)
    assert ref_bad.passed is False
    assert any(i.code == "BROKEN_LINEAGE" for i in ref_bad.issues)

    # Verify duplicate active facts are detected.
    dup_active = [replace(history[0], status="active", corrected_by=None), history[1]]
    ref_dup = validate_referential_integrity(dup_active)
    assert ref_dup.passed is False
    assert any(i.code == "DUPLICATE_ACTIVE_FACT" for i in ref_dup.issues)


# ---------------------------------------------------------------------------
# AGT-001 .. AGT-002
# ---------------------------------------------------------------------------


def test_agt_001_multi_agent_zero_cross_contamination() -> None:
    registry = FactRegistry()
    scope_a = FactScope(owner_id="tenant_a", session_id="s1", agent_id="agent_sales")
    scope_b = FactScope(owner_id="tenant_a", session_id="s1", agent_id="agent_support")
    scope_c = FactScope(owner_id="tenant_b", session_id="s1", agent_id="agent_sales")

    fa = registry.register_fact(
        entity_id="deal_1", attribute="amount", value="$50000", source=_src("doc_a"), scope=scope_a
    )
    fb = registry.register_fact(
        entity_id="deal_1", attribute="amount", value="$120", source=_src("doc_b"), scope=scope_b
    )
    fc = registry.register_fact(
        entity_id="deal_1", attribute="amount", value="$999999", source=_src("doc_c"), scope=scope_c
    )

    assert [f.value for f in registry.get_active_facts(scope=scope_a)] == [Decimal("50000")]
    assert [f.value for f in registry.get_active_facts(scope=scope_b)] == [Decimal("120")]
    assert [f.value for f in registry.get_active_facts(scope=scope_c)] == [Decimal("999999")]

    # Cross-scope direct lookup by fact_id returns None.
    assert registry.get_fact(fb.fact_id, scope=scope_a) is None
    assert registry.get_fact(fc.fact_id, scope=scope_a) is None
    assert registry.get_fact(fa.fact_id, scope=scope_a) is not None

    # Compact references never leak other agents' hashes or fact_ids.
    ref_a = registry.render_compact_reference(scope=scope_a)
    ref_b = registry.render_compact_reference(scope=scope_b)
    assert fa.fact_id in ref_a and fb.fact_id not in ref_a
    assert fb.fact_id in ref_b and fa.fact_id not in ref_b


def test_agt_002_handoff_state_preserved() -> None:
    registry = FactRegistry()
    src_scope = FactScope(owner_id="acme", session_id="s99", agent_id="planner")
    dst_scope = FactScope(owner_id="acme", session_id="s99", agent_id="executor")

    orig = registry.ingest_json(
        {"Order_42": {"qty": 15, "price": "24.50", "total": "367.50"}},
        dataset_id="handoff_orders",
        source=_src("orders_api", "c3"),
        unit_map={"price": "USD", "total": "USD"},
        scope=src_scope,
    )

    copied = registry.handoff_facts(
        from_scope=src_scope,
        to_scope=dst_scope,
        entity_ids=["Order_42"],
    )
    assert len(copied) == len(orig)

    # Exact values, units, relationship_ids, and document attribution preserved.
    src_by_attr = {f.attribute: f for f in orig}
    dst_by_attr = {f.attribute: f for f in copied}
    assert set(src_by_attr) == set(dst_by_attr)
    for attr in src_by_attr:
        assert dst_by_attr[attr].value == src_by_attr[attr].value
        assert dst_by_attr[attr].unit == src_by_attr[attr].unit
        assert dst_by_attr[attr].relationship_id == src_by_attr[attr].relationship_id
        assert dst_by_attr[attr].source is not None
        assert src_by_attr[attr].source is not None
        assert dst_by_attr[attr].source.document_id == src_by_attr[attr].source.document_id

    # Mutating/updating destination does not contaminate source agent.
    registry.update_fact(
        entity_id="Order_42",
        attribute="qty",
        new_value=20,
        source=_src("executor_override"),
        scope=dst_scope,
    )
    assert {f.attribute: f.value for f in registry.get_entity_facts("Order_42", scope=src_scope)}["qty"] == Decimal("15")
    assert {f.attribute: f.value for f in registry.get_entity_facts("Order_42", scope=dst_scope)}["qty"] == Decimal("20")


# ---------------------------------------------------------------------------
# CMP-001 .. CMP-003
# ---------------------------------------------------------------------------


def test_cmp_001_repeated_compaction_zero_cumulative_drift() -> None:
    registry = FactRegistry()
    scope = FactScope(owner_id="acme", session_id="s_repeat", agent_id="agent_1")
    baseline_facts = registry.ingest_json(
        {
            "Product A": {"qty": 120, "price": "450.25", "revenue": "54030.00"},
            "Product B": {"qty": 80, "price": "650.75", "revenue": "52060.00"},
        },
        dataset_id="sales",
        source=_src("sales_v1"),
        unit_map={"price": "USD", "revenue": "USD"},
        scope=scope,
    )
    rev_rule = multiply_rule("revenue_check", "revenue", "qty", "price")
    coordinator = AtomicCompactionCoordinator(registry=registry)
    version = coordinator.initialize("initial raw transcript", baseline_facts, scope=scope)
    initial_ref = registry.render_compact_reference("sales", scope=scope)

    for cycle in range(1, 11):
        def _compact(_ctx, facts, c=cycle):
            # Reference-preserving compaction: prose changes, immutable facts untouched.
            return f"compacted_epoch_{c}: {registry.render_compact_reference('sales', scope=scope)}", facts

        result = coordinator.compact_and_commit(
            expected_version=version,
            compaction_fn=_compact,
            scope=scope,
            strategy=CompactionStrategy.HYBRID,
            calculation_rules=[rev_rule],
        )
        assert result.committed is True
        assert result.report.passed is True
        assert result.report.average_score == 1.0
        version = result.new_version

    # After 10 compaction cycles, zero cumulative drift!
    final_facts = coordinator.get_active_facts(scope=scope)
    assert validate_compaction_integrity(baseline_facts, final_facts, calculation_rules=[rev_rule]).passed is True
    assert coordinator.get_epoch(scope=scope) == 11
    assert registry.render_compact_reference("sales", scope=scope) == initial_ref


def test_cmp_002_concurrent_compaction_cas_rejects_stale_commit() -> None:
    registry = FactRegistry()
    scope = FactScope(owner_id="acme", session_id="s_cas", agent_id="agent_1")
    facts = registry.ingest_json(
        {"Product A": {"qty": 120, "price": "450.00"}},
        dataset_id="cas_ds",
        source=_src("cas_doc"),
        scope=scope,
    )
    coordinator = AtomicCompactionCoordinator(registry=registry)
    v0 = coordinator.initialize("v0_context", facts, scope=scope)

    # Sequential stale commit check.
    res1 = coordinator.compact_and_commit(
        expected_version=v0,
        compaction_fn=lambda _c, f: ("v1_context", f),
        scope=scope,
    )
    assert res1.new_version == v0 + 1

    with pytest.raises(VersionConflictError) as exc_info:
        coordinator.compact_and_commit(
            expected_version=v0,  # stale!
            compaction_fn=lambda _c, f: ("stale_overwrite", f),
            scope=scope,
        )
    assert exc_info.value.expected_version == v0
    assert exc_info.value.current_version == v0 + 1
    assert coordinator.get_context(scope=scope) == "v1_context"

    # Real concurrent race: both threads read current_version and pass the initial check.
    current_v = coordinator.get_version(scope=scope)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def worker(tag: str) -> None:
        def slow_compact(_c, f):
            barrier.wait(timeout=5)
            return f"winner_{tag}", f

        try:
            coordinator.compact_and_commit(
                expected_version=current_v,
                compaction_fn=slow_compact,
                scope=scope,
            )
            with lock:
                outcomes.append("committed")
        except VersionConflictError:
            with lock:
                outcomes.append("conflict")

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert sorted(outcomes) == ["committed", "conflict"]
    assert coordinator.get_version(scope=scope) == current_v + 1


def test_cmp_003_failed_compaction_rolls_back_and_preserves_original() -> None:
    registry = FactRegistry()
    scope = FactScope(owner_id="acme", session_id="s_rb", agent_id="agent_1")
    facts = registry.ingest_json(
        {
            "Product A": {"qty": 120, "price": "450", "revenue": "54000"},
            "Product B": {"qty": 80, "price": "650", "revenue": "52000"},
        },
        dataset_id="rb_ds",
        source=_src("sales_rb"),
        unit_map={"price": "USD", "revenue": "USD"},
        scope=scope,
    )
    rev_rule = multiply_rule("revenue_check", "revenue", "qty", "price")
    coordinator = AtomicCompactionCoordinator(registry=registry)
    v0 = coordinator.initialize("original_untouched_context", facts, scope=scope)

    def bad_compaction(_ctx, cur_facts):
        # Corrupts Product A/B prices during compaction AND mutates registry.
        registry.update_fact(
            entity_id="Product A",
            attribute="price",
            new_value="650",
            source=_src("corrupt_summary"),
            scope=scope,
        )
        corrupted = [
            replace(f, value=Decimal("650")) if (f.entity_id == "Product A" and f.attribute == "price")
            else replace(f, value=Decimal("450")) if (f.entity_id == "Product B" and f.attribute == "price")
            else f
            for f in cur_facts
        ]
        return "corrupted_summary_text", corrupted

    with pytest.raises(IntegrityValidationError) as exc_info:
        coordinator.compact_and_commit(
            expected_version=v0,
            compaction_fn=bad_compaction,
            scope=scope,
            calculation_rules=[rev_rule],
        )

    assert exc_info.value.report.passed is False
    assert exc_info.value.report.alert_payload is not None
    assert exc_info.value.report.alert_payload["title"] == "CRITICAL: CONTEXT INTEGRITY FAILURE"

    # Original context, version, and registry facts are completely preserved!
    assert coordinator.get_version(scope=scope) == v0
    assert coordinator.get_context(scope=scope) == "original_untouched_context"
    pa_price = {f.attribute: f.value for f in registry.get_entity_facts("Product A", scope=scope)}["price"]
    assert pa_price == Decimal("450")

    rejected = coordinator.get_rejected_attempts(scope=scope)
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "integrity_validation_failed"

    # Explicit rollback to a prior snapshot also works cleanly and bumps version.
    history = coordinator.get_rollback_history(scope=scope)
    assert len(history) >= 1
    snap_id = history[0]["snapshot_id"]
    rolled_v = coordinator.rollback(snap_id, scope=scope)
    assert rolled_v == v0 + 1
    assert coordinator.get_context(scope=scope) == "original_untouched_context"


def test_referential_integrity_rejects_missing_source_and_bad_version() -> None:
    no_src = FactRecord(
        fact_id="f_bad_1",
        entity_id="e1",
        attribute="x",
        value=Decimal("1"),
        data_type="integer",
        source=None,
    )
    res = validate_referential_integrity([no_src])
    assert res.passed is False
    assert res.issues[0].code == "MISSING_SOURCE_REF"
    assert res.issues[0].severity == ValidationSeverity.CRITICAL

    v1 = FactRecord(
        fact_id="f_v1",
        entity_id="e1",
        attribute="x",
        value=Decimal("1"),
        data_type="integer",
        version=2,
        status="superseded",
        corrected_by="f_v2",
        source=_src(),
    )
    v2 = FactRecord(
        fact_id="f_v2",
        entity_id="e1",
        attribute="x",
        value=Decimal("2"),
        data_type="integer",
        version=2,  # non-increasing!
        status="active",
        source=_src(),
    )
    res2 = validate_referential_integrity([v1, v2])
    assert res2.passed is False
    codes = {i.code for i in res2.issues}
    assert "INVALID_VERSION_ORDER" in codes
    assert "DUPLICATE_FACT_VERSION" in codes
