"""AI Security Operations (SecOps) event correlation and incident timeline service.

Correlates high-signal audit events (prompt injections, guardrail blocks,
PII/secret detections, MCP tool denials/pin mismatches, policy denials,
unattributed GPU load, and auth failures) into per-tenant ``SecurityIncident``
timelines.

Design properties:
- Thread-safe (protected by an ``RLock``) and strictly non-blocking on the
  request/audit hot path.
- Strictly tenant-scoped correlation keys ``(owner_id, run_id)``,
  ``(owner_id, identity)``, and ``(owner_id, ip_address)`` so cross-tenant
  events never merge.
- Stages single low/medium events in a pending correlation window; opens an
  incident immediately on high/critical single events or when >= 2 correlated
  events arrive within ``SECOPS_CORRELATION_WINDOW_S`` (default 300s).
- Deduplicates admin notifications (alert logger + non-blocking webhook) via
  per-key cooldown while allowing immediate notification on severity escalation.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)
alert_logger = logging.getLogger("llm_gateway.secops.alerts")

MAX_INCIDENTS = 1000
DEFAULT_CORRELATION_WINDOW_S = 300.0
DEFAULT_NOTIFICATION_COOLDOWN_S = 300.0

VALID_STATUSES: tuple[str, ...] = ("open", "acknowledged", "resolved", "false_positive")
VALID_SEVERITIES: tuple[str, ...] = ("low", "medium", "high", "critical")
SEVERITY_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "critical": 4,
}

IMMEDIATE_OPEN_EVENTS: frozenset[str] = frozenset({
    "secret_detected",
    "guardrail_block",
    "mcp_tool_pin_mismatch",
    "unattributed_gpu_load",
    "direct_port_access",
})

# event_type -> (category, default_severity)
_EVENT_CLASSIFICATION: dict[str, tuple[str, str]] = {
    # OWASP-LLM01: Prompt Injection & Input Guardrails
    "prompt_injection": ("OWASP-LLM01", "medium"),
    "guardrail_block": ("OWASP-LLM01", "high"),
    "guardrail_flag": ("OWASP-LLM01", "low"),
    # OWASP-LLM06: Sensitive Information Disclosure
    "pii_detected": ("OWASP-LLM06", "medium"),
    "secret_detected": ("OWASP-LLM06", "critical"),
    "guardrail_output_block": ("OWASP-LLM06", "medium"),
    # OWASP-LLM08: Excessive Agency & MCP Tool Security
    "mcp_tool_denied": ("OWASP-LLM08", "medium"),
    "mcp_tool_pin_mismatch": ("OWASP-LLM08", "critical"),
    "dangerous_tool_args": ("OWASP-LLM08", "medium"),
    # GOV-POLICY: Governance & Policy Enforcement
    "policy_eval": ("GOV-POLICY", "low"),
    # INFRA-ACCESS: Infrastructure & Access Security
    "unattributed_gpu_load": ("INFRA-ACCESS", "high"),
    "direct_port_access": ("INFRA-ACCESS", "high"),
    "auth_failed": ("INFRA-ACCESS", "medium"),
}


def classify_event(event_type: str, decision: str = "") -> Optional[tuple[str, str]]:
    """Classify an audit event into ``(category, severity)`` or ``None`` if ignored."""
    if not event_type or event_type == "security_incident":
        return None
    normalized_type = event_type.strip()
    if normalized_type not in _EVENT_CLASSIFICATION:
        return None
    if normalized_type == "policy_eval" and str(decision).strip().lower() == "allow":
        return None
    return _EVENT_CLASSIFICATION[normalized_type]


def _parse_timestamp(timestamp: Optional[Any]) -> tuple[float, str]:
    """Convert optional timestamp (float/int/datetime/ISO str) to ``(epoch_s, iso_utc)``."""
    if timestamp is None:
        now = datetime.now(timezone.utc)
        return now.timestamp(), now.isoformat()
    if isinstance(timestamp, (int, float)):
        dt = datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
        return float(timestamp), dt.isoformat()
    if isinstance(timestamp, datetime):
        dt = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return dt.timestamp(), dt.isoformat()
    if isinstance(timestamp, str):
        raw = timestamp.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return dt.timestamp(), dt.isoformat()
    raise ValueError(f"Unsupported timestamp type: {type(timestamp).__name__}")


def _extract_owner_id(
    owner_id: Optional[str],
    identity: str,
    meta: dict[str, Any],
) -> str:
    """Resolve the tenant identifier strictly for correlation scoping."""
    for candidate in (
        owner_id,
        meta.get("owner_id"),
        meta.get("owner"),
        meta.get("tenant_id"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    if isinstance(identity, str) and identity.startswith("apikey:"):
        suffix = identity[len("apikey:"):].strip()
        if suffix:
            return suffix
    return "unknown"


def _compute_incident_severity(timeline: list[dict[str, Any]]) -> str:
    """Compute incident severity from correlated events and cross-category chaining."""
    max_rank = max(SEVERITY_RANK.get(ev["severity"], 1) for ev in timeline)
    distinct_categories = {ev["category"] for ev in timeline}
    if len(distinct_categories) >= 2 or len(timeline) >= 3:
        if max_rank == SEVERITY_RANK["low"]:
            max_rank = SEVERITY_RANK["medium"]
        elif max_rank == SEVERITY_RANK["medium"]:
            max_rank = SEVERITY_RANK["high"]
    for name, rank in SEVERITY_RANK.items():
        if rank == max_rank:
            return name
    return "medium"


def _build_title(category: str, timeline: list[dict[str, Any]]) -> str:
    seen: list[str] = []
    for ev in timeline:
        et = ev["event_type"]
        if et not in seen:
            seen.append(et)
    summary = ", ".join(seen[:4])
    if len(seen) > 4:
        summary += f" (+{len(seen) - 4} more)"
    return f"{category}: {summary}"


@dataclass
class SecurityIncident:
    """Correlated security incident with chronological event timeline."""

    incident_id: str
    title: str
    category: str
    categories: list[str]
    severity: str
    status: str
    owner_id: str
    correlation_key: str
    identity: str
    run_id: Optional[str]
    ip_address: Optional[str]
    event_count: int
    timeline: list[dict[str, Any]]
    created_at: str
    updated_at: str
    created_ts: float
    updated_ts: float
    acknowledged_by: Optional[str] = None
    acknowledged_at: Optional[str] = None
    resolved_by: Optional[str] = None
    resolved_at: Optional[str] = None
    notes: list[dict[str, Any]] = field(default_factory=list)
    last_notified_ts: Optional[float] = None
    last_notified_severity: Optional[str] = None
    notification_count: int = 0
    _keys: set[tuple[str, str, str]] = field(default_factory=set, repr=False)

    def to_dict(self) -> dict[str, Any]:
        """Return a detached JSON-serializable dictionary copy."""
        return {
            "incident_id": self.incident_id,
            "title": self.title,
            "category": self.category,
            "categories": list(self.categories),
            "severity": self.severity,
            "status": self.status,
            "owner_id": self.owner_id,
            "correlation_key": self.correlation_key,
            "identity": self.identity,
            "run_id": self.run_id,
            "ip_address": self.ip_address,
            "event_count": self.event_count,
            "timeline": copy.deepcopy(self.timeline),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "acknowledged_by": self.acknowledged_by,
            "acknowledged_at": self.acknowledged_at,
            "resolved_by": self.resolved_by,
            "resolved_at": self.resolved_at,
            "notes": copy.deepcopy(self.notes),
            "notification_count": self.notification_count,
        }


async def _deliver_webhook(payload: dict[str, Any]) -> None:
    """Deliver a SecOps incident webhook asynchronously. Never raises."""
    try:
        from ..webhooks import send_webhook

        await send_webhook("security_incident", payload)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("SecOps webhook delivery failed (non-fatal): %s", exc)


class SecOpsEngine:
    """Thread-safe in-memory SecOps correlation and incident timeline engine."""

    def __init__(
        self,
        max_incidents: int = MAX_INCIDENTS,
        correlation_window_s: Optional[float] = None,
        notification_cooldown_s: Optional[float] = None,
    ) -> None:
        if max_incidents <= 0:
            raise ValueError("max_incidents must be positive")
        self.max_incidents = max_incidents
        self._correlation_window_override = correlation_window_s
        self._notification_cooldown_override = notification_cooldown_s
        self._lock = threading.RLock()
        self._incidents: OrderedDict[str, SecurityIncident] = OrderedDict()
        # Tenant-scoped correlation key -> active incident_id
        self._active_keys: dict[tuple[str, str, str], str] = {}
        # tenant -> list of staged {"event": dict, "keys": set[tuple]}
        self._pending: dict[str, list[dict[str, Any]]] = {}
        # (tenant, primary_key) -> (last_notified_ts, last_notified_severity)
        self._notification_cooldowns: dict[tuple[str, str], tuple[float, str]] = {}
        self._notifications_sent = 0
        self._notifications_suppressed = 0
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    def _correlation_window_s(self) -> float:
        if self._correlation_window_override is not None:
            return max(1.0, float(self._correlation_window_override))
        raw = os.getenv("SECOPS_CORRELATION_WINDOW_S", str(DEFAULT_CORRELATION_WINDOW_S))
        try:
            return max(1.0, float(raw))
        except ValueError:
            return DEFAULT_CORRELATION_WINDOW_S

    def _notification_cooldown_s(self) -> float:
        if self._notification_cooldown_override is not None:
            return max(0.0, float(self._notification_cooldown_override))
        raw = os.getenv("SECOPS_NOTIFICATION_COOLDOWN_S", str(DEFAULT_NOTIFICATION_COOLDOWN_S))
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_NOTIFICATION_COOLDOWN_S

    def reset(self) -> None:
        """Clear all incidents, staged events, and notification cooldown state."""
        with self._lock:
            self._incidents.clear()
            self._active_keys.clear()
            self._pending.clear()
            self._notification_cooldowns.clear()
            self._notifications_sent = 0
            self._notifications_suppressed = 0

    def ingest_audit_event(
        self,
        event_type: str,
        identity: str = "unknown",
        resource: str = "",
        decision: str = "",
        metadata: Optional[dict[str, Any]] = None,
        ip_address: Optional[str] = None,
        owner_id: Optional[str] = None,
        run_id: Optional[str] = None,
        timestamp: Optional[Any] = None,
    ) -> Optional[dict[str, Any]]:
        """Ingest one audit event.

        Returns the opened/updated incident dict when an incident is active, or
        ``None`` when the event was ignored or staged in the pending window.
        """
        classified = classify_event(event_type, decision)
        if classified is None:
            return None

        category, severity = classified
        meta = dict(metadata or {})
        now_ts, now_iso = _parse_timestamp(timestamp)

        resolved_identity = (str(identity).strip() if identity else "") or "unknown"
        if resolved_identity == "unknown" and isinstance(meta.get("identity"), str) and meta["identity"].strip():
            resolved_identity = meta["identity"].strip()

        tenant = _extract_owner_id(owner_id, resolved_identity, meta)
        resolved_run_id = run_id or meta.get("run_id") or meta.get("agent_run_id")
        resolved_run_id = str(resolved_run_id).strip() if resolved_run_id else None
        resolved_ip = ip_address or meta.get("ip_address") or meta.get("remote") or meta.get("client_ip")
        resolved_ip = str(resolved_ip).strip() if resolved_ip else None

        # Strictly tenant-scoped correlation keys: first element after kind is always tenant.
        keys: list[tuple[str, str, str]] = []
        if resolved_run_id:
            keys.append(("run", tenant, resolved_run_id))
        if resolved_identity and resolved_identity != "unknown":
            keys.append(("identity", tenant, resolved_identity))
        if resolved_ip:
            keys.append(("ip", tenant, resolved_ip))
        if not keys:
            keys.append(("tenant", tenant, resource or event_type))

        primary_key = f"{keys[0][1]}:{keys[0][0]}:{keys[0][2]}"
        keys_set = set(keys)

        event_record: dict[str, Any] = {
            "timestamp": now_iso,
            "ts": now_ts,
            "event_type": event_type,
            "category": category,
            "severity": severity,
            "identity": resolved_identity,
            "owner_id": tenant,
            "run_id": resolved_run_id,
            "resource": resource,
            "decision": decision,
            "ip_address": resolved_ip,
            "metadata": meta,
        }

        notify_payload: Optional[dict[str, Any]] = None
        result_dict: Optional[dict[str, Any]] = None

        with self._lock:
            window_s = self._correlation_window_s()
            self._prune_pending_locked(tenant, now_ts, window_s)

            # 1. Check active (open / acknowledged) incidents for this tenant within window.
            matched_inc: Optional[SecurityIncident] = None
            for k in keys:
                inc_id = self._active_keys.get(k)
                if inc_id is None:
                    continue
                candidate = self._incidents.get(inc_id)
                if (
                    candidate is not None
                    and candidate.owner_id == tenant
                    and candidate.status in ("open", "acknowledged")
                    and (now_ts - candidate.updated_ts) <= window_s
                ):
                    matched_inc = candidate
                    break

            if matched_inc is not None:
                prev_sev = matched_inc.severity
                matched_inc.timeline.append(event_record)
                matched_inc.timeline.sort(key=lambda e: e["ts"])
                matched_inc.event_count = len(matched_inc.timeline)
                if category not in matched_inc.categories:
                    matched_inc.categories.append(category)
                if now_ts >= matched_inc.updated_ts:
                    matched_inc.updated_ts = now_ts
                    matched_inc.updated_at = now_iso
                if matched_inc.run_id is None and resolved_run_id:
                    matched_inc.run_id = resolved_run_id
                if matched_inc.ip_address is None and resolved_ip:
                    matched_inc.ip_address = resolved_ip
                if matched_inc.identity == "unknown" and resolved_identity != "unknown":
                    matched_inc.identity = resolved_identity

                for k in keys_set:
                    matched_inc._keys.add(k)
                    self._active_keys[k] = matched_inc.incident_id

                matched_inc.severity = _compute_incident_severity(matched_inc.timeline)
                matched_inc.title = _build_title(matched_inc.category, matched_inc.timeline)

                if SEVERITY_RANK[matched_inc.severity] > SEVERITY_RANK[prev_sev]:
                    notify_payload = self._prepare_notification_locked(
                        matched_inc, now_ts, reason="escalated"
                    )
                result_dict = matched_inc.to_dict()
            else:
                # 2. Match against staged low/medium events for the SAME tenant.
                pending_list = self._pending.get(tenant, [])
                matched_indices: list[int] = []
                for idx, staged in enumerate(pending_list):
                    if staged["keys"] & keys_set:
                        matched_indices.append(idx)

                staged_events = [pending_list[idx]["event"] for idx in matched_indices]
                all_keys = set(keys_set)
                for idx in matched_indices:
                    all_keys |= pending_list[idx]["keys"]

                is_immediate = (
                    event_type in IMMEDIATE_OPEN_EVENTS
                    or SEVERITY_RANK[severity] >= SEVERITY_RANK["high"]
                )
                combined = staged_events + [event_record]

                if is_immediate or len(combined) >= 2:
                    if matched_indices:
                        matched_set = set(matched_indices)
                        self._pending[tenant] = [
                            item for i, item in enumerate(pending_list) if i not in matched_set
                        ]
                        if not self._pending[tenant]:
                            self._pending.pop(tenant, None)

                    combined.sort(key=lambda e: e["ts"])
                    categories: list[str] = []
                    for ev in combined:
                        if ev["category"] not in categories:
                            categories.append(ev["category"])

                    inc_severity = _compute_incident_severity(combined)
                    first_ev = combined[0]
                    last_ev = combined[-1]
                    inc = SecurityIncident(
                        incident_id=f"sec-{uuid.uuid4().hex[:12]}",
                        title=_build_title(categories[0], combined),
                        category=categories[0],
                        categories=categories,
                        severity=inc_severity,
                        status="open",
                        owner_id=tenant,
                        correlation_key=primary_key,
                        identity=next(
                            (e["identity"] for e in combined if e["identity"] != "unknown"),
                            resolved_identity,
                        ),
                        run_id=next((e["run_id"] for e in combined if e["run_id"]), resolved_run_id),
                        ip_address=next((e["ip_address"] for e in combined if e["ip_address"]), resolved_ip),
                        event_count=len(combined),
                        timeline=combined,
                        created_at=first_ev["timestamp"],
                        updated_at=last_ev["timestamp"],
                        created_ts=first_ev["ts"],
                        updated_ts=last_ev["ts"],
                        _keys=all_keys,
                    )
                    self._store_incident_locked(inc)
                    notify_payload = self._prepare_notification_locked(inc, now_ts, reason="created")
                    result_dict = inc.to_dict()
                else:
                    self._pending.setdefault(tenant, []).append({
                        "event": event_record,
                        "keys": keys_set,
                    })
                    result_dict = None

        if notify_payload is not None:
            self._dispatch_notification(notify_payload)

        return result_dict

    def _prune_pending_locked(self, tenant: str, now_ts: float, window_s: float) -> None:
        pending_list = self._pending.get(tenant)
        if not pending_list:
            return
        cutoff = now_ts - window_s
        kept = [item for item in pending_list if item["event"]["ts"] >= cutoff]
        if kept:
            self._pending[tenant] = kept
        else:
            self._pending.pop(tenant, None)

    def _store_incident_locked(self, inc: SecurityIncident) -> None:
        while len(self._incidents) >= self.max_incidents:
            evict_id: Optional[str] = None
            for cand_id, cand in self._incidents.items():
                if cand.status in ("resolved", "false_positive"):
                    evict_id = cand_id
                    break
            if evict_id is None:
                evict_id, _ = self._incidents.popitem(last=False)
            else:
                self._incidents.pop(evict_id, None)
            self._drop_active_keys_for_locked(evict_id)

        self._incidents[inc.incident_id] = inc
        for k in inc._keys:
            self._active_keys[k] = inc.incident_id

    def _drop_active_keys_for_locked(self, incident_id: str) -> None:
        stale = [k for k, v in self._active_keys.items() if v == incident_id]
        for k in stale:
            self._active_keys.pop(k, None)

    def _prepare_notification_locked(
        self,
        inc: SecurityIncident,
        now_ts: float,
        *,
        reason: str,
    ) -> Optional[dict[str, Any]]:
        cooldown_s = self._notification_cooldown_s()
        cd_key = (inc.owner_id, inc.correlation_key)
        prev = self._notification_cooldowns.get(cd_key)
        if prev is not None and cooldown_s > 0:
            last_ts, last_sev = prev
            if (now_ts - last_ts) < cooldown_s:
                if SEVERITY_RANK[inc.severity] <= SEVERITY_RANK.get(last_sev, 0):
                    self._notifications_suppressed += 1
                    return None

        self._notification_cooldowns[cd_key] = (now_ts, inc.severity)
        self._notifications_sent += 1
        inc.notification_count += 1
        inc.last_notified_ts = now_ts
        inc.last_notified_severity = inc.severity
        return {
            "incident_id": inc.incident_id,
            "reason": reason,
            "title": inc.title,
            "category": inc.category,
            "categories": list(inc.categories),
            "severity": inc.severity,
            "status": inc.status,
            "owner_id": inc.owner_id,
            "correlation_key": inc.correlation_key,
            "identity": inc.identity,
            "event_count": inc.event_count,
            "created_at": inc.created_at,
            "updated_at": inc.updated_at,
        }

    def _dispatch_notification(self, payload: dict[str, Any]) -> None:
        alert_logger.warning(
            "SecOps incident %s (%s) [%s/%s] tenant=%s events=%d",
            payload["incident_id"],
            payload["reason"],
            payload["severity"],
            payload["category"],
            payload["owner_id"],
            payload["event_count"],
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        task = loop.create_task(_deliver_webhook(payload))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def list_incidents(
        self,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        category: Optional[str] = None,
        owner_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """List incidents matching optional filters, newest updated first."""
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))

        with self._lock:
            items = list(self._incidents.values())
            if status:
                items = [i for i in items if i.status == status]
            if severity:
                items = [i for i in items if i.severity == severity]
            if category:
                items = [
                    i for i in items
                    if i.category == category or category in i.categories
                ]
            if owner_id:
                items = [i for i in items if i.owner_id == owner_id]

            items.sort(key=lambda i: (i.updated_ts, i.created_ts), reverse=True)
            total = len(items)
            page = items[offset: offset + limit]
            return {
                "total": total,
                "limit": limit,
                "offset": offset,
                "incidents": [inc.to_dict() for inc in page],
            }

    def get_incident(self, incident_id: str) -> Optional[dict[str, Any]]:
        """Fetch a single incident by ID, or ``None`` if missing."""
        with self._lock:
            inc = self._incidents.get(incident_id)
            return inc.to_dict() if inc is not None else None

    def update_incident_status(
        self,
        incident_id: str,
        status: str,
        actor: str,
        note: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Update an incident's lifecycle status (`open|acknowledged|resolved|false_positive`)."""
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid status '{status}'; expected one of {VALID_STATUSES}")

        now = datetime.now(timezone.utc)
        now_ts = now.timestamp()
        now_iso = now.isoformat()

        with self._lock:
            inc = self._incidents.get(incident_id)
            if inc is None:
                return None

            inc.status = status
            inc.updated_at = now_iso
            inc.updated_ts = now_ts

            if status == "acknowledged":
                inc.acknowledged_by = actor
                inc.acknowledged_at = now_iso
                for k in inc._keys:
                    self._active_keys[k] = inc.incident_id
            elif status in ("resolved", "false_positive"):
                inc.resolved_by = actor
                inc.resolved_at = now_iso
                self._drop_active_keys_for_locked(inc.incident_id)
            elif status == "open":
                for k in inc._keys:
                    self._active_keys.setdefault(k, inc.incident_id)

            inc.notes.append({
                "timestamp": now_iso,
                "actor": actor,
                "status": status,
                "note": note[:2000] if note else None,
            })
            return inc.to_dict()

    def summary(self, hours: int = 24) -> dict[str, Any]:
        """Return aggregate SecOps counts over the trailing ``hours`` window."""
        hours = max(1, int(hours))
        now = datetime.now(timezone.utc)
        cutoff_ts = now.timestamp() - hours * 3600.0

        by_status = {s: 0 for s in VALID_STATUSES}
        by_severity = {s: 0 for s in VALID_SEVERITIES}
        by_category: dict[str, int] = {}

        with self._lock:
            window_incidents = [
                inc for inc in self._incidents.values()
                if inc.updated_ts >= cutoff_ts or inc.created_ts >= cutoff_ts
            ]
            for inc in window_incidents:
                by_status[inc.status] = by_status.get(inc.status, 0) + 1
                by_severity[inc.severity] = by_severity.get(inc.severity, 0) + 1
                by_category[inc.category] = by_category.get(inc.category, 0) + 1

            open_total = sum(1 for inc in self._incidents.values() if inc.status == "open")
            pending_staged = sum(len(v) for v in self._pending.values())
            notifications_sent = self._notifications_sent
            notifications_suppressed = self._notifications_suppressed

        return {
            "window_hours": hours,
            "generated_at": now.isoformat(),
            "total_incidents": len(window_incidents),
            "open_incidents": open_total,
            "pending_staged": pending_staged,
            "by_status": by_status,
            "by_severity": by_severity,
            "by_category": by_category,
            "notifications_sent": notifications_sent,
            "notifications_suppressed": notifications_suppressed,
        }


secops_engine = SecOpsEngine()


def get_secops_engine() -> SecOpsEngine:
    """Return the process-wide SecOpsEngine singleton."""
    return secops_engine


def ingest_audit_event(
    event_type: str,
    identity: str = "unknown",
    resource: str = "",
    decision: str = "",
    metadata: Optional[dict[str, Any]] = None,
    ip_address: Optional[str] = None,
    owner_id: Optional[str] = None,
    run_id: Optional[str] = None,
    timestamp: Optional[Any] = None,
) -> Optional[dict[str, Any]]:
    """Module-level convenience wrapper around ``get_secops_engine().ingest_audit_event``."""
    return get_secops_engine().ingest_audit_event(
        event_type=event_type,
        identity=identity,
        resource=resource,
        decision=decision,
        metadata=metadata,
        ip_address=ip_address,
        owner_id=owner_id,
        run_id=run_id,
        timestamp=timestamp,
    )
