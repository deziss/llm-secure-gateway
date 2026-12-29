"""Tests for agent-to-agent data transfer & payload lineage tracking."""
from __future__ import annotations

import hashlib
import threading

import pytest

from llm_gateway.observability.transfers import (
    AgentTransferRecord,
    LATENCY_FIELDS,
    TransferTracker,
    compute_content_hash,
    get_transfer_tracker,
)


class TestComputeContentHash:
    def test_bytes_and_str_match_sha256(self) -> None:
        text = "hello agent-to-agent world"
        raw = text.encode("utf-8")
        expected = f"sha256:{hashlib.sha256(raw).hexdigest()}"

        assert compute_content_hash(text) == expected
        assert compute_content_hash(raw) == expected
        assert compute_content_hash(bytearray(raw)) == expected

    def test_rejects_unsupported_type(self) -> None:
        with pytest.raises(TypeError):
            compute_content_hash(12345)  # type: ignore[arg-type]


class TestIntegrityVerificationAndAlerts:
    def test_record_transfer_computes_hash_and_passes_expected_hash(self) -> None:
        alerts: list[dict] = []
        tracker = TransferTracker(on_alert=alerts.append)
        payload = '{"task":"summarize"}'
        expected = compute_content_hash(payload)

        rec = tracker.record_transfer(
            message_id="m1",
            trace_id="t1",
            source_agent="planner",
            target_agent="worker",
            owner_id="tenant-a",
            payload=payload,
            expected_hash=expected,
            payload_type="json",
            dataset_id="ds-1",
            context_epoch=3,
            artifact_ref="s3://bucket/artifacts/m1.json",
        )

        assert isinstance(rec, AgentTransferRecord)
        assert rec.content_hash == expected
        assert rec.payload_size_bytes == len(payload.encode("utf-8"))
        assert rec.integrity_ok is True
        assert rec.integrity_error is None
        assert rec.dataset_id == "ds-1"
        assert rec.context_epoch == 3
        assert rec.artifact_ref == "s3://bucket/artifacts/m1.json"
        assert alerts == []
        assert tracker.list_alerts() == []

        data = rec.to_dict()
        assert data["message_id"] == "m1"
        assert data["content_hash"] == expected
        assert data["integrity_ok"] is True

    def test_record_transfer_detects_corrupted_payload_and_emits_alert(self) -> None:
        alerts: list[dict] = []
        tracker = TransferTracker(on_alert=alerts.append)
        good_hash = compute_content_hash("original payload")

        rec = tracker.record_transfer(
            message_id="m-bad",
            trace_id="t-bad",
            parent_message_id="m-root",
            source_agent="planner",
            target_agent="verifier",
            owner_id="tenant-x",
            payload="tampered payload",
            expected_hash=good_hash,
            dataset_id="ds-9",
            context_epoch=7,
        )

        assert rec.integrity_ok is False
        assert rec.integrity_error is not None
        assert "mismatch" in rec.integrity_error
        assert len(alerts) == 1

        alert = alerts[0]
        assert alert["event_type"] == "payload_corruption"
        assert alert["severity"] == "critical"
        assert alert["message_id"] == "m-bad"
        assert alert["trace_id"] == "t-bad"
        assert alert["parent_message_id"] == "m-root"
        assert alert["owner_id"] == "tenant-x"
        assert alert["expected_hash"] == good_hash
        assert alert["actual_hash"] == compute_content_hash("tampered payload")

        stored_alerts = tracker.list_alerts(trace_id="t-bad", owner_id="tenant-x")
        assert len(stored_alerts) == 1
        assert stored_alerts[0]["message_id"] == "m-bad"

    def test_record_transfer_missing_hash_with_expected_hash_alerts(self) -> None:
        tracker = TransferTracker()
        expected = compute_content_hash("data")

        rec = tracker.record_transfer(
            message_id="m-nohash",
            trace_id="t-nohash",
            source_agent="a",
            target_agent="b",
            expected_hash=expected,
        )

        assert rec.integrity_ok is False
        assert rec.integrity_error is not None
        assert len(tracker.list_alerts()) == 1

    def test_expected_hash_accepts_bare_hex_and_rejects_other_algo(self) -> None:
        tracker = TransferTracker()
        payload = "verify-me"
        bare_hex = hashlib.sha256(payload.encode("utf-8")).hexdigest().upper()

        ok_rec = tracker.record_transfer(
            message_id="m-ok",
            trace_id="t-1",
            source_agent="a",
            target_agent="b",
            payload=payload,
            expected_hash=bare_hex,
        )
        assert ok_rec.integrity_ok is True

        bad_rec = tracker.record_transfer(
            message_id="m-md5",
            trace_id="t-1",
            source_agent="a",
            target_agent="b",
            payload=payload,
            expected_hash="md5:d41d8cd98f00b204e9800998ecf8427e",
        )
        assert bad_rec.integrity_ok is False

    def test_verify_payload_hash_pass_fail_and_missing(self) -> None:
        alerts: list[dict] = []
        tracker = TransferTracker(on_alert=alerts.append)
        tracker.record_transfer(
            message_id="m1",
            trace_id="t1",
            source_agent="a",
            target_agent="b",
            owner_id="owner-1",
            payload=b"exact bytes",
        )

        ok_res = tracker.verify_payload_hash("m1", b"exact bytes")
        assert ok_res["found"] is True
        assert ok_res["integrity_ok"] is True
        assert ok_res["error"] is None
        assert ok_res["alert"] is None
        assert alerts == []

        fail_res = tracker.verify_payload_hash("m1", b"corrupted bytes")
        assert fail_res["found"] is True
        assert fail_res["integrity_ok"] is False
        assert fail_res["expected_hash"] == compute_content_hash(b"exact bytes")
        assert fail_res["actual_hash"] == compute_content_hash(b"corrupted bytes")
        assert fail_res["alert"]["event_type"] == "payload_corruption"
        assert len(alerts) == 1

        # Record is now marked corrupted and shows up in corrupted_only filter.
        corrupted = tracker.list_transfers(corrupted_only=True)
        assert [r["message_id"] for r in corrupted] == ["m1"]

        missing_res = tracker.verify_payload_hash("does-not-exist", b"x")
        assert missing_res["found"] is False
        assert missing_res["integrity_ok"] is False
        assert missing_res["alert"] is None


class TestCompressionAndLatencies:
    def test_compression_ratio_computed_and_zero_safe(self) -> None:
        tracker = TransferTracker()

        rec = tracker.record_transfer(
            message_id="c1",
            trace_id="tc",
            source_agent="a",
            target_agent="b",
            payload_size_bytes=1000,
            compressed_size_bytes=250,
        )
        assert rec.compression_ratio == pytest.approx(0.25)

        rec_zero = tracker.record_transfer(
            message_id="c2",
            trace_id="tc",
            source_agent="a",
            target_agent="b",
            payload_size_bytes=0,
            compressed_size_bytes=0,
        )
        assert rec_zero.compression_ratio is None

    def test_separated_latency_aggregation_never_conflated(self) -> None:
        tracker = TransferTracker()
        tracker.record_transfer(
            message_id="l1",
            trace_id="tl",
            source_agent="planner",
            target_agent="coder",
            payload_size_bytes=400,
            compressed_size_bytes=200,
            structured_data_bytes=120,
            token_count=100,
            retry_count=1,
            serialization_ms=1.0,
            deserialization_ms=2.0,
            transfer_latency_ms=10.0,
            queue_wait_ms=5.0,
            processing_ms=50.0,
            validation_ms=3.0,
        )
        tracker.record_transfer(
            message_id="l2",
            trace_id="tl",
            source_agent="planner",
            target_agent="coder",
            payload_size_bytes=600,
            compressed_size_bytes=150,
            structured_data_bytes=280,
            token_count=200,
            retry_count=2,
            serialization_ms=3.0,
            deserialization_ms=6.0,
            transfer_latency_ms=30.0,
            # Omit queue_wait_ms, processing_ms, validation_ms to verify unmeasured
            # phases do NOT dilute averages with zeros.
        )
        tracker.record_transfer(
            message_id="l3",
            trace_id="tl",
            source_agent="coder",
            target_agent="reviewer",
            payload_size_bytes=200,
            payload="bad",
            expected_hash=compute_content_hash("good"),
        )

        summary = tracker.get_transfer_summary(trace_id="tl")
        assert summary["total_count"] == 3
        assert summary["total_bytes"] == 1200
        assert summary["total_compressed_bytes"] == 350
        assert summary["total_structured_data_bytes"] == 400
        assert summary["total_tokens"] == 300
        assert summary["avg_compression_ratio"] == pytest.approx(0.375)
        assert summary["retry_count"] == 3
        assert summary["corrupted_count"] == 1

        lat = summary["latencies"]
        assert set(lat.keys()) == set(LATENCY_FIELDS)
        assert lat["serialization_ms"] == {"count": 2, "avg_ms": 2.0, "max_ms": 3.0}
        assert lat["deserialization_ms"] == {"count": 2, "avg_ms": 4.0, "max_ms": 6.0}
        assert lat["transfer_latency_ms"] == {"count": 2, "avg_ms": 20.0, "max_ms": 30.0}
        assert lat["queue_wait_ms"] == {"count": 1, "avg_ms": 5.0, "max_ms": 5.0}
        assert lat["processing_ms"] == {"count": 1, "avg_ms": 50.0, "max_ms": 50.0}
        assert lat["validation_ms"] == {"count": 1, "avg_ms": 3.0, "max_ms": 3.0}

        edges = summary["top_edges"]
        assert edges[0]["source_agent"] == "planner"
        assert edges[0]["target_agent"] == "coder"
        assert edges[0]["count"] == 2
        assert edges[0]["total_bytes"] == 1000
        assert edges[0]["retry_count"] == 3
        assert edges[1]["source_agent"] == "coder"
        assert edges[1]["target_agent"] == "reviewer"
        assert edges[1]["count"] == 1
        assert edges[1]["corrupted_count"] == 1

    def test_rejects_negative_or_non_finite_latency(self) -> None:
        tracker = TransferTracker()
        with pytest.raises(ValueError):
            tracker.record_transfer(source_agent="a", target_agent="b", transfer_latency_ms=-1.0)
        with pytest.raises(ValueError):
            tracker.record_transfer(source_agent="a", target_agent="b", processing_ms=float("nan"))
        with pytest.raises(ValueError):
            tracker.record_transfer(source_agent="a", target_agent="b", validation_ms=float("inf"))


class TestLineageAndFiltering:
    def test_lineage_chain_chronological_and_parent_linked(self) -> None:
        tracker = TransferTracker()
        # Insert out of chronological order intentionally.
        tracker.record_transfer(
            message_id="m3",
            trace_id="trace-chain",
            parent_message_id="m2",
            source_agent="coder",
            target_agent="reviewer",
            created_at="2026-01-01T00:00:03+00:00",
        )
        tracker.record_transfer(
            message_id="m1",
            trace_id="trace-chain",
            parent_message_id=None,
            source_agent="orchestrator",
            target_agent="planner",
            created_at="2026-01-01T00:00:01+00:00",
        )
        tracker.record_transfer(
            message_id="m2",
            trace_id="trace-chain",
            parent_message_id="m1",
            source_agent="planner",
            target_agent="coder",
            created_at="2026-01-01T00:00:02+00:00",
        )
        # Unrelated trace must not appear.
        tracker.record_transfer(
            message_id="other",
            trace_id="trace-other",
            source_agent="x",
            target_agent="y",
            created_at="2026-01-01T00:00:00+00:00",
        )

        chain = tracker.get_lineage_chain("trace-chain")
        assert chain["trace_id"] == "trace-chain"
        assert chain["total_messages"] == 3
        assert chain["roots"] == ["m1"]
        assert [n["message_id"] for n in chain["nodes"]] == ["m1", "m2", "m3"]
        assert [n["depth"] for n in chain["nodes"]] == [0, 1, 2]
        assert chain["nodes"][0]["children"] == ["m2"]
        assert chain["nodes"][1]["children"] == ["m3"]
        assert chain["nodes"][2]["children"] == []
        assert chain["edges"] == [
            {
                "from_message_id": "m1",
                "to_message_id": "m2",
                "source_agent": "planner",
                "target_agent": "coder",
            },
            {
                "from_message_id": "m2",
                "to_message_id": "m3",
                "source_agent": "coder",
                "target_agent": "reviewer",
            },
        ]

    def test_lineage_chain_handles_cycle_without_recursion_error(self) -> None:
        tracker = TransferTracker()
        tracker.record_transfer(
            message_id="a",
            trace_id="cyc",
            parent_message_id="b",
            source_agent="s1",
            target_agent="s2",
            created_at="2026-01-01T00:00:01+00:00",
        )
        tracker.record_transfer(
            message_id="b",
            trace_id="cyc",
            parent_message_id="a",
            source_agent="s2",
            target_agent="s1",
            created_at="2026-01-01T00:00:02+00:00",
        )

        chain = tracker.get_lineage_chain("cyc")
        assert chain["total_messages"] == 2
        assert all(isinstance(n["depth"], int) for n in chain["nodes"])

    def test_tenant_and_agent_filtering(self) -> None:
        tracker = TransferTracker()
        tracker.record_transfer(
            message_id="a1",
            trace_id="t1",
            source_agent="planner",
            target_agent="coder",
            owner_id="tenant-a",
            payload="ok",
        )
        tracker.record_transfer(
            message_id="a2",
            trace_id="t1",
            source_agent="coder",
            target_agent="reviewer",
            owner_id="tenant-a",
            payload="bad",
            expected_hash=compute_content_hash("expected"),
        )
        tracker.record_transfer(
            message_id="b1",
            trace_id="t2",
            source_agent="planner",
            target_agent="coder",
            owner_id="tenant-b",
            payload="ok-b",
        )

        tenant_a = tracker.list_transfers(owner_id="tenant-a")
        assert [r["message_id"] for r in tenant_a] == ["a2", "a1"]

        tenant_b_summary = tracker.get_transfer_summary(owner_id="tenant-b")
        assert tenant_b_summary["total_count"] == 1
        assert tenant_b_summary["corrupted_count"] == 0

        by_source = tracker.list_transfers(source_agent="planner", target_agent="coder", owner_id="tenant-a")
        assert [r["message_id"] for r in by_source] == ["a1"]

        corrupted_b = tracker.list_transfers(corrupted_only=True, owner_id="tenant-b")
        assert corrupted_b == []

        assert tracker.list_transfers(limit=1, owner_id="tenant-a")[0]["message_id"] == "a2"
        assert tracker.list_transfers(limit=0) == []


class TestRingBufferEvictionAndConcurrency:
    def test_bounded_ring_buffer_evicts_oldest_and_cleans_index(self) -> None:
        tracker = TransferTracker(maxlen=3)
        for i in range(5):
            tracker.record_transfer(
                message_id=f"m{i}",
                trace_id="te",
                source_agent="a",
                target_agent="b",
                payload=f"payload-{i}",
            )

        assert len(tracker) == 3
        listed = tracker.list_transfers(limit=10)
        assert [r["message_id"] for r in listed] == ["m4", "m3", "m2"]

        # Evicted records are no longer verifiable in the index.
        assert tracker.verify_payload_hash("m0", "payload-0")["found"] is False
        assert tracker.verify_payload_hash("m1", "payload-1")["found"] is False
        assert tracker.verify_payload_hash("m2", "payload-2")["found"] is True
        assert tracker.verify_payload_hash("m2", "payload-2")["integrity_ok"] is True

    def test_invalid_maxlen_rejected(self) -> None:
        with pytest.raises(ValueError):
            TransferTracker(maxlen=0)

    def test_concurrent_recording_is_thread_safe(self) -> None:
        tracker = TransferTracker(maxlen=200)
        errors: list[Exception] = []

        def worker(tid: int) -> None:
            try:
                for i in range(50):
                    tracker.record_transfer(
                        message_id=f"t{tid}-m{i}",
                        trace_id=f"trace-{tid}",
                        source_agent=f"agent-{tid}",
                        target_agent="sink",
                        owner_id="shared",
                        payload=f"{tid}:{i}",
                        transfer_latency_ms=1.5,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert len(tracker) == 200
        summary = tracker.get_transfer_summary(owner_id="shared")
        assert summary["total_count"] == 200
        assert summary["latencies"]["transfer_latency_ms"]["avg_ms"] == 1.5

    def test_singleton_tracker(self) -> None:
        t1 = get_transfer_tracker()
        t2 = get_transfer_tracker()
        assert t1 is t2
        assert isinstance(t1, TransferTracker)
        assert t1.maxlen == 2000
