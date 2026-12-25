"""Tests for Pillar 4: SecOps correlation, timeline, notifications, and admin API."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from llm_gateway.audit import AuditLogger, get_audit_logger
from llm_gateway.auth.models import Role, User
from llm_gateway.auth.users import current_active_user
from llm_gateway.middleware import CSRFMiddleware
from llm_gateway.routers.secops import router as secops_router
from llm_gateway.services.secops_service import (
    MAX_INCIDENTS,
    SecOpsEngine,
    classify_event,
    get_secops_engine,
)


@pytest.fixture(autouse=True)
def _reset_secops_singleton():
    engine = get_secops_engine()
    engine.reset()
    yield
    engine.reset()


def _make_user(role: Role, email: str = "user@example.com") -> User:
    return User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="hash",
        is_active=True,
        is_superuser=(role == Role.ADMIN),
        role=role,
        is_verified=True,
    )


class _CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


# ---------------------------------------------------------------------------
# Classification & filtering
# ---------------------------------------------------------------------------

def test_event_classification_and_ignored_events():
    expected = {
        "prompt_injection": "OWASP-LLM01",
        "guardrail_block": "OWASP-LLM01",
        "guardrail_flag": "OWASP-LLM01",
        "pii_detected": "OWASP-LLM06",
        "secret_detected": "OWASP-LLM06",
        "guardrail_output_block": "OWASP-LLM06",
        "mcp_tool_denied": "OWASP-LLM08",
        "mcp_tool_pin_mismatch": "OWASP-LLM08",
        "dangerous_tool_args": "OWASP-LLM08",
        "unattributed_gpu_load": "INFRA-ACCESS",
        "auth_failed": "INFRA-ACCESS",
    }
    for event_type, category in expected.items():
        res = classify_event(event_type, "deny")
        assert res is not None and res[0] == category

    assert classify_event("policy_eval", "deny") == ("GOV-POLICY", "low")
    assert classify_event("policy_eval", "allow") is None
    assert classify_event("security_incident", "resolved") is None
    assert classify_event("proxy_request", "allow") is None


# ---------------------------------------------------------------------------
# Multi-step correlation & staging window
# ---------------------------------------------------------------------------

def test_multi_step_correlation_and_chronological_timeline():
    engine = SecOpsEngine(correlation_window_s=300)

    # Single low/medium event is staged, not opened
    staged = engine.ingest_audit_event(
        event_type="prompt_injection",
        identity="apikey:tenant-alpha",
        resource="/v1/chat/completions",
        decision="warn",
        run_id="run-100",
        timestamp=1000.0,
    )
    assert staged is None
    assert engine.summary()["total_incidents"] == 0
    assert engine.summary()["pending_staged"] == 1

    # Second correlated event within window opens incident with chronological timeline
    inc = engine.ingest_audit_event(
        event_type="mcp_tool_denied",
        identity="apikey:tenant-alpha",
        resource="mcp:filesystem:rm",
        decision="deny",
        run_id="run-100",
        timestamp=1015.0,
    )
    assert inc is not None
    assert inc["status"] == "open"
    assert inc["owner_id"] == "tenant-alpha"
    assert inc["event_count"] == 2
    assert inc["categories"] == ["OWASP-LLM01", "OWASP-LLM08"]
    # Cross-category medium events escalate to high
    assert inc["severity"] == "high"
    assert [e["event_type"] for e in inc["timeline"]] == [
        "prompt_injection",
        "mcp_tool_denied",
    ]

    # Out-of-order timestamp event correlates and keeps timeline chronologically sorted
    updated = engine.ingest_audit_event(
        event_type="pii_detected",
        identity="apikey:tenant-alpha",
        resource="/v1/chat/completions",
        decision="warn",
        run_id="run-100",
        timestamp=1005.0,
    )
    assert updated is not None
    assert updated["incident_id"] == inc["incident_id"]
    assert updated["event_count"] == 3
    assert [e["event_type"] for e in updated["timeline"]] == [
        "prompt_injection",
        "pii_detected",
        "mcp_tool_denied",
    ]


def test_correlation_window_expiration_does_not_merge_stale_events():
    engine = SecOpsEngine(correlation_window_s=60)

    assert engine.ingest_audit_event(
        event_type="guardrail_flag",
        owner_id="tenant-a",
        ip_address="10.1.2.3",
        decision="flag",
        timestamp=1000.0,
    ) is None

    # Arrives after 60s window expires -> previous staged event expired, this one stages alone
    assert engine.ingest_audit_event(
        event_type="auth_failed",
        owner_id="tenant-a",
        ip_address="10.1.2.3",
        decision="deny",
        timestamp=1065.0,
    ) is None
    assert engine.summary()["total_incidents"] == 0
    assert engine.summary()["pending_staged"] == 1


# ---------------------------------------------------------------------------
# Single high/critical immediate creation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("event_type", "expected_cat", "expected_sev"),
    [
        ("secret_detected", "OWASP-LLM06", "critical"),
        ("mcp_tool_pin_mismatch", "OWASP-LLM08", "critical"),
        ("guardrail_block", "OWASP-LLM01", "high"),
        ("unattributed_gpu_load", "INFRA-ACCESS", "high"),
    ],
)
def test_single_high_or_critical_opens_incident_immediately(
    event_type: str, expected_cat: str, expected_sev: str
):
    engine = SecOpsEngine()
    inc = engine.ingest_audit_event(
        event_type=event_type,
        owner_id="tenant-sec",
        identity="apikey:tenant-sec",
        resource="/v1/chat/completions",
        decision="block",
    )
    assert inc is not None
    assert inc["category"] == expected_cat
    assert inc["severity"] == expected_sev
    assert inc["status"] == "open"
    assert inc["event_count"] == 1
    assert len(inc["timeline"]) == 1


# ---------------------------------------------------------------------------
# Strict tenant isolation & capacity bounds
# ---------------------------------------------------------------------------

def test_strict_tenant_isolation_never_merges_across_tenants():
    engine = SecOpsEngine(correlation_window_s=300)

    # Identical run_id, identity, and ip_address across two distinct tenants
    r1 = engine.ingest_audit_event(
        event_type="prompt_injection",
        owner_id="tenant-one",
        run_id="shared-run-9",
        identity="spiffe://trust/ns/shared-svc",
        ip_address="192.0.2.10",
        decision="warn",
        timestamp=2000.0,
    )
    r2 = engine.ingest_audit_event(
        event_type="mcp_tool_denied",
        owner_id="tenant-two",
        run_id="shared-run-9",
        identity="spiffe://trust/ns/shared-svc",
        ip_address="192.0.2.10",
        decision="deny",
        timestamp=2005.0,
    )
    assert r1 is None
    assert r2 is None
    assert engine.summary()["total_incidents"] == 0
    assert engine.summary()["pending_staged"] == 2

    # Open a critical incident in tenant-one; tenant-two event must NOT merge into it
    inc1 = engine.ingest_audit_event(
        event_type="secret_detected",
        owner_id="tenant-one",
        run_id="shared-run-9",
        identity="spiffe://trust/ns/shared-svc",
        ip_address="192.0.2.10",
        decision="block",
        timestamp=2010.0,
    )
    assert inc1 is not None
    assert inc1["owner_id"] == "tenant-one"
    assert inc1["event_count"] == 2  # tenant-one staged prompt_injection + secret_detected

    inc2 = engine.ingest_audit_event(
        event_type="dangerous_tool_args",
        owner_id="tenant-two",
        run_id="shared-run-9",
        identity="spiffe://trust/ns/shared-svc",
        ip_address="192.0.2.10",
        decision="deny",
        timestamp=2012.0,
    )
    assert inc2 is not None
    assert inc2["incident_id"] != inc1["incident_id"]
    assert inc2["owner_id"] == "tenant-two"
    assert inc2["event_count"] == 2  # tenant-two mcp_tool_denied + dangerous_tool_args


def test_max_incidents_bound_and_thread_safety():
    assert MAX_INCIDENTS == 1000
    engine = SecOpsEngine(max_incidents=5)

    for i in range(7):
        engine.ingest_audit_event(
            event_type="secret_detected",
            owner_id=f"tenant-{i}",
            identity=f"apikey:tenant-{i}",
            decision="block",
        )
    assert engine.list_incidents()["total"] == 5

    # Concurrent multi-threaded ingestion should never raise or corrupt state
    concurrent_engine = SecOpsEngine()
    errors: list[Exception] = []

    def _worker(tid: int) -> None:
        try:
            for j in range(15):
                concurrent_engine.ingest_audit_event(
                    event_type="guardrail_block",
                    owner_id=f"t-{tid}",
                    run_id=f"r-{j}",
                    decision="block",
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert concurrent_engine.list_incidents(limit=500)["total"] == 90


# ---------------------------------------------------------------------------
# Notification deduplication & escalation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_notification_cooldown_dedup_and_severity_escalation():
    engine = SecOpsEngine(correlation_window_s=300, notification_cooldown_s=300)
    mock_webhook = AsyncMock()

    with patch("llm_gateway.webhooks.send_webhook", mock_webhook):
        # 1. New high incident -> sends notification
        inc = engine.ingest_audit_event(
            event_type="guardrail_block",
            owner_id="tenant-notify",
            run_id="run-n1",
            decision="block",
            timestamp=5000.0,
        )
        await asyncio.sleep(0)
        assert inc is not None
        assert inc["notification_count"] == 1
        assert mock_webhook.await_count == 1
        assert mock_webhook.await_args_list[0].args[0] == "security_incident"
        assert mock_webhook.await_args_list[0].args[1]["reason"] == "created"

        # 2. Same/lower severity event on open incident -> no notification
        engine.ingest_audit_event(
            event_type="prompt_injection",
            owner_id="tenant-notify",
            run_id="run-n1",
            decision="warn",
            timestamp=5005.0,
        )
        await asyncio.sleep(0)
        assert mock_webhook.await_count == 1

        # 3. Escalate open incident from high -> critical -> notifies immediately
        escalated = engine.ingest_audit_event(
            event_type="secret_detected",
            owner_id="tenant-notify",
            run_id="run-n1",
            decision="block",
            timestamp=5010.0,
        )
        await asyncio.sleep(0)
        assert escalated is not None
        assert escalated["severity"] == "critical"
        assert escalated["notification_count"] == 2
        assert mock_webhook.await_count == 2
        assert mock_webhook.await_args_list[1].args[1]["reason"] == "escalated"

        # 4. Resolve and re-open same key at critical within cooldown -> deduplicated!
        engine.update_incident_status(inc["incident_id"], "resolved", actor="admin@test.local")
        retriggered = engine.ingest_audit_event(
            event_type="secret_detected",
            owner_id="tenant-notify",
            run_id="run-n1",
            decision="block",
            timestamp=5020.0,
        )
        await asyncio.sleep(0)
        assert retriggered is not None
        assert retriggered["incident_id"] != inc["incident_id"]
        assert retriggered["notification_count"] == 0
        assert mock_webhook.await_count == 2
        assert engine.summary()["notifications_suppressed"] == 1

        # 5. Past cooldown window -> notifies again
        after_cd = engine.ingest_audit_event(
            event_type="secret_detected",
            owner_id="tenant-notify",
            run_id="run-n1",
            decision="block",
            timestamp=5400.0,
        )
        await asyncio.sleep(0)
        assert after_cd is not None
        assert mock_webhook.await_count == 3


# ---------------------------------------------------------------------------
# AuditLogger.log() hook & recursion safety
# ---------------------------------------------------------------------------

def test_audit_logger_feeds_secops_and_skips_security_incident():
    audit = AuditLogger()
    cap = _CaptureHandler()
    audit._log.addHandler(cap)
    try:
        user = SimpleNamespace(owner_id="tenant-audit")
        audit.log(
            "secret_detected",
            user,
            "/v1/chat/completions",
            "block",
            metadata={"run_id": "run-aud-1"},
            ip_address="198.51.100.7",
        )
        incidents = get_secops_engine().list_incidents(owner_id="tenant-audit")
        assert incidents["total"] == 1
        assert incidents["incidents"][0]["category"] == "OWASP-LLM06"

        # Logging security_incident must NOT recurse into SecOpsEngine
        audit.log(
            "security_incident",
            user,
            "secops:incident:sec-123",
            "resolved",
            metadata={"owner_id": "tenant-audit"},
        )
        assert get_secops_engine().list_incidents(owner_id="tenant-audit")["total"] == 1

        # Non-blocking safety: SecOps failure must never break AuditLogger.log()
        with patch("llm_gateway.services.secops_service.ingest_audit_event", side_effect=RuntimeError("boom")):
            audit.log("guardrail_block", user, "/v1/chat/completions", "block")
    finally:
        audit._log.removeHandler(cap)


# ---------------------------------------------------------------------------
# Router API: RBAC, CSRF, Validation, and security_incident Audit Row
# ---------------------------------------------------------------------------

@pytest.fixture
def secops_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.include_router(secops_router)
    return app


@pytest.mark.asyncio
async def test_secops_router_rbac_csrf_validation_and_audit(secops_app: FastAPI):
    engine = get_secops_engine()
    inc1 = engine.ingest_audit_event(
        event_type="secret_detected",
        owner_id="tenant-api",
        identity="apikey:tenant-api",
        resource="/v1/chat/completions",
        decision="block",
    )
    assert inc1 is not None
    inc_id = inc1["incident_id"]

    csrf_headers = {"x-csrf-token": "test-csrf-token"}
    cookies = {"csrf_token": "test-csrf-token"}

    async with AsyncClient(
        transport=ASGITransport(app=secops_app),
        base_url="http://test",
        cookies=cookies,
    ) as client:
        # 1. Unauthenticated -> 401
        for method, path in (
            ("GET", "/admin/secops/summary"),
            ("GET", "/admin/secops/incidents"),
            ("GET", f"/admin/secops/incidents/{inc_id}"),
            ("PATCH", f"/admin/secops/incidents/{inc_id}"),
        ):
            res = await client.request(method, path, headers=csrf_headers)
            assert res.status_code == 401

        # 2. VIEWER and DEVELOPER -> 403
        for role in (Role.VIEWER, Role.DEVELOPER):
            u = _make_user(role, f"{role.value.lower()}@example.com")
            secops_app.dependency_overrides[current_active_user] = lambda user=u: user
            for method, path in (
                ("GET", "/admin/secops/summary"),
                ("GET", "/admin/secops/incidents"),
                ("GET", f"/admin/secops/incidents/{inc_id}"),
            ):
                res = await client.request(method, path)
                assert res.status_code == 403
            res = await client.patch(
                f"/admin/secops/incidents/{inc_id}",
                json={"status": "acknowledged"},
                headers=csrf_headers,
            )
            assert res.status_code == 403

        # 3. MANAGER -> 200 on GET endpoints
        mgr = _make_user(Role.MANAGER, "mgr@example.com")
        secops_app.dependency_overrides[current_active_user] = lambda: mgr

        r_sum = await client.get("/admin/secops/summary?hours=24")
        assert r_sum.status_code == 200
        assert r_sum.json()["total_incidents"] == 1
        assert r_sum.json()["open_incidents"] == 1

        r_list = await client.get("/admin/secops/incidents?status=open&severity=critical&owner_id=tenant-api")
        assert r_list.status_code == 200
        assert r_list.json()["total"] == 1
        assert r_list.json()["incidents"][0]["incident_id"] == inc_id

        r_get = await client.get(f"/admin/secops/incidents/{inc_id}")
        assert r_get.status_code == 200
        assert len(r_get.json()["timeline"]) == 1

        # 4. Validation errors -> 422 & missing incident -> 404
        assert (await client.get("/admin/secops/incidents?status=invalid")).status_code == 422
        assert (await client.get("/admin/secops/incidents?severity=invalid")).status_code == 422
        assert (await client.get("/admin/secops/summary?hours=0")).status_code == 422
        assert (await client.get("/admin/secops/incidents/sec-does-not-exist")).status_code == 404
        assert (
            await client.patch(
                f"/admin/secops/incidents/{inc_id}",
                json={"status": "invalid_state"},
                headers=csrf_headers,
            )
        ).status_code == 422
        assert (
            await client.patch(
                "/admin/secops/incidents/sec-does-not-exist",
                json={"status": "resolved"},
                headers=csrf_headers,
            )
        ).status_code == 404

        # 5. CSRF enforcement on PATCH (both via middleware and router-level check)
        r_no_csrf = await client.patch(
            f"/admin/secops/incidents/{inc_id}",
            json={"status": "acknowledged"},
        )
        assert r_no_csrf.status_code == 403
        r_bad_csrf = await client.patch(
            f"/admin/secops/incidents/{inc_id}",
            json={"status": "acknowledged"},
            headers={"x-csrf-token": "wrong-token"},
        )
        assert r_bad_csrf.status_code == 403

        # 6. Valid PATCH updates status, logs security_incident audit row, and does NOT recurse
        cap = _CaptureHandler()
        audit_logger = get_audit_logger()
        audit_logger._log.addHandler(cap)
        try:
            r_patch = await client.patch(
                f"/admin/secops/incidents/{inc_id}",
                json={"status": "resolved", "note": "Rotated leaked key"},
                headers=csrf_headers,
            )
        finally:
            audit_logger._log.removeHandler(cap)

        assert r_patch.status_code == 200
        body = r_patch.json()
        assert body["status"] == "resolved"
        assert body["resolved_by"] == "mgr@example.com"
        assert body["notes"][-1]["note"] == "Rotated leaked key"

        # Verify security_incident audit row emitted
        assert len(cap.records) == 1
        audit_entry = json.loads(cap.records[0])
        assert audit_entry["event"] == "security_incident"
        assert audit_entry["resource"] == f"secops:incident:{inc_id}"
        assert audit_entry["decision"] == "resolved"
        assert audit_entry["metadata"]["actor"] == "mgr@example.com"
        assert engine.summary()["total_incidents"] == 1


@pytest.mark.asyncio
async def test_secops_router_csrf_enforced_even_without_middleware():
    """Router's own PATCH CSRF check protects cookie calls even without CSRFMiddleware."""
    bare_app = FastAPI()
    bare_app.include_router(secops_router)
    mgr = _make_user(Role.MANAGER, "mgr2@example.com")
    bare_app.dependency_overrides[current_active_user] = lambda: mgr

    inc = get_secops_engine().ingest_audit_event(
        event_type="guardrail_block",
        owner_id="tenant-bare",
        decision="block",
    )
    assert inc is not None

    async with AsyncClient(
        transport=ASGITransport(app=bare_app),
        base_url="http://test",
        cookies={"csrf_token": "tok-1"},
    ) as client:
        r_missing = await client.patch(
            f"/admin/secops/incidents/{inc['incident_id']}",
            json={"status": "false_positive"},
        )
        assert r_missing.status_code == 403

        r_ok = await client.patch(
            f"/admin/secops/incidents/{inc['incident_id']}",
            json={"status": "false_positive", "note": "Benign test prompt"},
            headers={"x-csrf-token": "tok-1"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "false_positive"
