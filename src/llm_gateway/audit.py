"""Audit logger with optional persistent DB trail.

Always writes structured JSON to stdout. When ENABLE_AUDIT_DB is true
(via env var or SystemSetting), also writes to the audit_log DB table.

DB writes are batched: ``log()`` only appends to an in-memory queue and a
background writer flushes it every ``AUDIT_BATCH_INTERVAL_S`` (1 s) or as soon
as ``AUDIT_BATCH_MAX_ROWS`` (200) rows are waiting, one session and one commit
per batch. Inline per-event writes cost a DB round trip per request (MCP tool
calls audit every call); batching keeps that off the request path. The queue is
bounded (oldest dropped, counted) and ``flush()`` drains it on shutdown.
"""

import asyncio
import json
import logging
import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

AUDIT_BATCH_MAX_ROWS = 200
AUDIT_BATCH_INTERVAL_S = 1.0
AUDIT_QUEUE_MAX = 10_000


class AuditLogger:
    def __init__(self) -> None:
        self._log = logging.getLogger("audit")
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        self._log.addHandler(handler)
        self._log.setLevel(logging.INFO)
        self._queue: deque[tuple[dict, Optional[str]]] = deque()
        self._qlock = threading.Lock()
        self._dropped = 0
        self._task: Optional[asyncio.Task] = None
        self._task_loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake: Optional[asyncio.Event] = None

    def log(
        self,
        event_type: str,
        user: Any,
        resource: str,
        decision: str,
        metadata: dict | None = None,
        ip_address: str | None = None,
    ) -> None:
        identity = "unknown"
        if getattr(user, "mcp_auth_method", None) == "oauth":
            # MCP OAuth principal (mcp/auth.OAuthPrincipal): the user and the grant, not a key.
            identity = f"mcp-oauth:{user.user_id}:{user.grant_id}"
        elif hasattr(user, "owner_id"):
            identity = f"apikey:{user.owner_id}"
        elif isinstance(user, dict) and user.get("type") == "workload":
            identity = f"spiffe:{user.get('spiffe_id')}"

        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event_type,
            "identity": identity,
            "resource": resource,
            "decision": decision,
            "metadata": metadata or {},
        }

        # Always write to stdout
        self._log.info(json.dumps(entry))

        # Non-blocking SecOps correlation feed (skip security_incident to prevent recursion)
        if event_type != "security_incident":
            try:
                from .services.secops_service import ingest_audit_event

                meta = metadata if isinstance(metadata, dict) else None
                owner_id = getattr(user, "owner_id", None)
                if not owner_id and meta is not None:
                    owner_id = meta.get("owner_id") or meta.get("owner") or meta.get("tenant_id")
                if not owner_id and isinstance(user, str) and user.strip():
                    owner_id = user.strip()
                ingest_audit_event(
                    event_type=event_type,
                    identity=identity,
                    resource=resource,
                    decision=decision,
                    metadata=meta,
                    ip_address=ip_address,
                    owner_id=owner_id,
                    timestamp=entry["timestamp"],
                )
            except Exception:
                logger.debug("SecOps ingestion failed (non-fatal)", exc_info=True)

        # Batched DB persistence (if enabled): enqueue, the writer task flushes.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # No event loop (e.g., during tests or sync context)
        self._enqueue(entry, ip_address)
        self._ensure_writer(loop)

    # ── batched writer ────────────────────────────────────────────────────
    def _enqueue(self, entry: dict, ip_address: Optional[str]) -> None:
        with self._qlock:
            if len(self._queue) >= AUDIT_QUEUE_MAX:
                self._queue.popleft()
                self._dropped += 1
                if self._dropped in (1, 100) or self._dropped % 10_000 == 0:
                    logger.warning("Audit queue full: %d entries dropped so far", self._dropped)
            self._queue.append((entry, ip_address))
            full = len(self._queue) >= AUDIT_BATCH_MAX_ROWS
        if full and self._wake is not None:
            self._wake.set()

    def _ensure_writer(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._task is not None and not self._task.done() and self._task_loop is loop:
            return
        self._wake = asyncio.Event()
        self._task_loop = loop
        self._task = loop.create_task(self._writer())

    def _take(self) -> list[tuple[dict, Optional[str]]]:
        with self._qlock:
            n = min(len(self._queue), AUDIT_BATCH_MAX_ROWS)
            return [self._queue.popleft() for _ in range(n)]

    def pending(self) -> int:
        with self._qlock:
            return len(self._queue)

    async def _writer(self) -> None:
        """Flush every AUDIT_BATCH_INTERVAL_S or at AUDIT_BATCH_MAX_ROWS; exit when idle."""
        wake = self._wake
        while True:
            try:
                await asyncio.wait_for(wake.wait(), AUDIT_BATCH_INTERVAL_S)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            while True:
                batch = self._take()
                if not batch:
                    break
                await self._persist_batch(batch)
            if not self.pending():
                return  # the next log() starts a new writer

    async def flush(self) -> int:
        """Write everything queued now (shutdown). Returns rows handed to the DB."""
        written = 0
        while True:
            batch = self._take()
            if not batch:
                break
            await self._persist_batch(batch)
            written += len(batch)
        return written

    async def _persist_to_db(self, entry: dict, ip_address: Optional[str]) -> None:
        """Write one audit entry now (unbatched path, kept for callers/tests). Never raises."""
        await self._persist_batch([(entry, ip_address)])

    async def _persist_batch(self, items: list[tuple[dict, Optional[str]]]) -> None:
        """Write a batch in one session/commit if ENABLE_AUDIT_DB is true. Never raises."""
        try:
            # Lazy imports to avoid circular dependencies
            from .database import _async_session
            from .services import get_config_service
            from .models import AuditLog

            async with _async_session() as session:
                config = get_config_service()
                enabled = await config.get_setting(session, "ENABLE_AUDIT_DB",
                                                   os.getenv("ENABLE_AUDIT_DB", "false"))
                if str(enabled).lower() != "true":
                    return

                for entry, ip_address in items:
                    session.add(self._record(AuditLog, entry, ip_address))
                await session.commit()
        except Exception as exc:
            logger.warning("Audit DB write failed (non-fatal, %d rows): %s", len(items), exc)

    @staticmethod
    def _record(AuditLog, entry: dict, ip_address: Optional[str]):
        return AuditLog(
            # The column is TIMESTAMP WITHOUT TIME ZONE (naive UTC, like
            # every other table). Passing the tz-aware value failed every
            # insert with "can't subtract offset-naive and offset-aware
            # datetimes", so the audit trail was never actually saved.
            timestamp=datetime.fromisoformat(entry["timestamp"]).astimezone(timezone.utc).replace(tzinfo=None),
            event_type=entry["event"],
            identity=entry["identity"],
            resource=entry["resource"],
            decision=entry["decision"],
            ip_address=ip_address,
            metadata_json=entry.get("metadata", {}),
        )


audit_logger = AuditLogger()


def get_audit_logger() -> AuditLogger:
    return audit_logger
