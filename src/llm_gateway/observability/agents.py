"""Agent intelligence: correlate gateway requests into agent runs.

The gateway sees individual LLM calls; agents see runs. We stitch the two
together from (in priority order):

1. Explicit headers: ``x-llm-gateway-run-id``, ``x-llm-gateway-agent``,
   ``x-llm-gateway-parent-agent``, ``x-llm-gateway-session-id`` (sent by
   llm-gateway-sdk or by any client that wants first-class run attribution).
   The pre-rename ``x-deziss-*`` spellings of all four are still accepted.
2. Session signals inside the request body: OpenAI-style ``user``,
   ``metadata.session_id``/``metadata.user_id``, or Anthropic/Gemini-style
   ``metadata.user_id``. Combined with owner + detected agent this yields a
   deterministic pseudo-run id (stable for a session, no client changes).
3. Per-API-key fallback (opt-in, ``AGENT_RUN_FALLBACK_KEYS=true``): traffic
   from a known API key with no session signal is folded into a rolling
   per-(key, agent) run so coding tools that never send identifiers still
   show up. Rolling window: ``AGENT_RUN_FALLBACK_WINDOW_MIN`` (default 60).
4. Otherwise nothing: anonymous unattributed requests are not grouped
   (no noise).

Steps accumulate in memory (bounded) and are flushed to Postgres by the
observability poller tick, so the request path never blocks on the DB and
monitoring never depends on the model servers (and vice versa).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger("llm_gateway.agents")

_MAX_QUEUE = 2000
RUN_IDLE_COMPLETE_S = 300  # no steps for 5 min -> run considered completed
MAX_HANDOFFS = 50
MAX_CHILD_RUNS = 50

VALID_SPAN_KINDS = frozenset({
    "llm",
    "mcp",
    "tool",
    "db",
    "compact",
    "handoff",
    "error",
    "cache",
})
_SPAN_KIND_ALIASES = {
    "compaction": "compact",
    "database": "db",
    "sql": "db",
    "redis": "db",
    "tool_call": "tool",
    "mcp_tool": "mcp",
    "chat": "llm",
    "completion": "llm",
    "llm_call": "llm",
    "err": "error",
    "caching": "cache",
}


def normalize_span_kind(kind: Optional[str], *, default: str = "tool") -> str:
    """Normalize any span kind to <= 8 chars matching AgentStep.kind."""
    if not isinstance(kind, str):
        return default
    cleaned = kind.strip().lower()
    if not cleaned:
        return default
    mapped = _SPAN_KIND_ALIASES.get(cleaned, cleaned)
    if mapped in VALID_SPAN_KINDS:
        return mapped
    return mapped[:8]


def _fallback_keys_enabled() -> bool:
    return os.getenv("AGENT_RUN_FALLBACK_KEYS", "").strip().lower() in ("1", "true", "yes", "on")


def _fallback_window_s() -> int:
    try:
        minutes = int(os.getenv("AGENT_RUN_FALLBACK_WINDOW_MIN", "60"))
    except ValueError:
        minutes = 60
    return max(1, minutes) * 60

# Canonical run-attribution headers. The ``x-deziss-*`` spellings are the
# pre-rename names and are still read so already-deployed clients keep
# attributing; remove them only after no client sends them.
_RUN_HEADER_ALIASES = {
    "run_id": ("x-llm-gateway-run-id", "x-deziss-run-id"),
    "agent": ("x-llm-gateway-agent", "x-deziss-agent"),
    "parent_agent": ("x-llm-gateway-parent-agent", "x-deziss-parent-agent"),
    "session": ("x-llm-gateway-session-id", "x-deziss-session-id"),
}


def _header(headers, key: str) -> Optional[str]:
    """First non-empty value among a header's accepted names."""
    for name in _RUN_HEADER_ALIASES[key]:
        value = _clean(headers.get(name))
        if value:
            return value
    return None


def _clean(value: Any, maxlen: int = 128) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:maxlen] if value else None


def extract_run_context(headers, body: Any, agent_name: Optional[str] = None,
                        owner_id: Optional[str] = None) -> Optional[dict]:
    """Derive {run_id, agent, parent_agent, session_key} or None. Never raises."""
    try:
        run_id = _clean(_header(headers, "run_id"), 64)
        agent = _clean(_header(headers, "agent"), 64) or (agent_name if agent_name and agent_name != "unknown" else None)
        parent = _clean(_header(headers, "parent_agent"), 64)
        session = _clean(_header(headers, "session"), 128)

        meta: dict = {}
        if isinstance(body, dict):
            user = body.get("user")
            if isinstance(user, str):
                meta["user"] = user
            m = body.get("metadata")
            if isinstance(m, dict):
                meta.update(m)
        session = session or _clean(meta.get("session_id"), 128) or _clean(meta.get("user_id"), 128) or _clean(meta.get("user"), 128)

        if not run_id:
            if not session and owner_id and _fallback_keys_enabled():
                # Client sent no identifiers at all: fold the key's traffic into
                # a rolling per-(owner, agent) run so it is still visible.
                agent = agent or "unknown"
                bucket = int(time.time()) // _fallback_window_s()
                session = f"key:{owner_id}:{bucket}"
            if not session or not agent:
                return None
            seed = f"{owner_id or 'anon'}|{agent}|{session}"
            run_id = "ses-" + hashlib.sha1(seed.encode("utf-8", "ignore")).hexdigest()[:16]
        if not agent:
            agent = "unknown"
        return {"run_id": run_id, "agent": agent, "parent_agent": parent, "session_key": session}
    except Exception:
        return None


class _RunAgg:
    __slots__ = ("run_id", "agent", "parent_agent", "session_key", "owner_id",
                 "requests", "errors", "tokens_in", "tokens_out", "cost_usd",
                 "first_ts", "last_ts", "handoffs")

    def __init__(self, ctx: dict, owner_id: Optional[str]):
        self.run_id = ctx["run_id"]
        self.agent = ctx.get("agent") or "unknown"
        self.parent_agent = ctx.get("parent_agent")
        self.session_key = ctx.get("session_key")
        self.owner_id = owner_id
        self.requests = 0
        self.errors = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost_usd = 0.0
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        self.first_ts = now
        self.last_ts = now
        self.handoffs: list[dict] = []


class AgentRecorder:
    """Batches run/step writes in memory; flushed by the poller tick."""

    def __init__(self):
        self._lock = threading.Lock()
        self._runs: dict[str, _RunAgg] = {}
        self._steps: deque[dict] = deque(maxlen=_MAX_QUEUE)
        self._steps_dropped = 0
        self._steps_flushed_total = 0
        self._flush_errors = 0
        self._last_flush_at: Optional[str] = None
        self._last_flush_count = 0
        self._seq: dict[str, int] = {}

    def record_flush_ok(self, count: int) -> None:
        with self._lock:
            self._steps_flushed_total += int(count)
            self._last_flush_count = int(count)
            self._last_flush_at = datetime.now(timezone.utc).isoformat()

    def record_flush_error(self) -> None:
        with self._lock:
            self._flush_errors += 1

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "queue_depth": len(self._steps),
                "max_queue": int(self._steps.maxlen or _MAX_QUEUE),
                "active_runs": len(self._runs),
                "steps_dropped": self._steps_dropped,
                "steps_flushed_total": self._steps_flushed_total,
                "flush_errors": self._flush_errors,
                "last_flush_at": self._last_flush_at,
                "last_flush_count": self._last_flush_count,
                "fallback_keys_enabled": _fallback_keys_enabled(),
                "fallback_window_min": max(1, int(_fallback_window_s() // 60)),
            }

    def record_llm_step(self, *, run_ctx: dict, model: str, server: Optional[str],
                        owner_id: Optional[str], ok: bool, cancelled: bool,
                        dur_ms: float, ttft_ms: Optional[float], tokens_in: int,
                        tokens_out: int, cost_usd: float, error: Optional[str] = None,
                        input_text: Optional[str] = None,
                        output_text: Optional[str] = None,
                        capture_level: Optional[str] = None) -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with self._lock:
            agg = self._runs.get(run_ctx["run_id"])
            if agg is None:
                agg = _RunAgg(run_ctx, owner_id)
                self._runs[agg.run_id] = agg
            elif run_ctx.get("agent") and run_ctx["agent"] != agg.agent:
                # Agent identity evolved mid-run (handoff): record the edge now
                # so handoffs within one flush window are not lost.
                if agg.agent and agg.agent != "unknown":
                    if len(agg.handoffs) < MAX_HANDOFFS:
                        agg.handoffs.append({"from": agg.agent, "to": run_ctx["agent"],
                                             "ts": now.isoformat()})
                agg.parent_agent = agg.parent_agent or run_ctx.get("parent_agent")
                agg.agent = run_ctx["agent"]
            agg.parent_agent = agg.parent_agent or run_ctx.get("parent_agent")
            agg.session_key = agg.session_key or run_ctx.get("session_key")
            agg.owner_id = agg.owner_id or owner_id
            agg.requests += 1
            agg.tokens_in += int(tokens_in or 0)
            agg.tokens_out += int(tokens_out or 0)
            agg.cost_usd += float(cost_usd or 0.0)
            agg.last_ts = now
            if not ok:
                agg.errors += 1
            seq = self._seq.get(agg.run_id, 0) + 1
            self._seq[agg.run_id] = seq
            if len(self._steps) >= self._steps.maxlen - 1:
                self._steps_dropped += 1
            self._steps.append({
                "run_id": agg.run_id, "seq": seq, "ts": now,
                "kind": normalize_span_kind(run_ctx.get("kind"), default="llm"),
                "agent": agg.agent,
                "model": (model or "unknown")[:128], "server": (server or None),
                "owner_id": owner_id, "status": "ok" if ok else ("cancelled" if cancelled else "error"),
                "dur_ms": round(float(dur_ms or 0.0), 2),
                "ttft_ms": round(float(ttft_ms), 2) if ttft_ms is not None else None,
                "tokens_in": int(tokens_in or 0), "tokens_out": int(tokens_out or 0),
                "tool": run_ctx.get("tool"),
                "error": (error or None) and str(error)[:256],
                "input_text": input_text,
                "output_text": output_text,
                "capture_level": (capture_level or None) if (input_text or output_text) else None,
            })

    def record_tool_step(self, *, run_ctx: dict, tool: str, ok: bool, dur_ms: float,
                         owner_id: Optional[str] = None, model: str = "tool",
                         error: Optional[str] = None) -> None:
        ctx = {**run_ctx, "kind": "tool", "tool": tool[:128]}
        self.record_llm_step(run_ctx=ctx, model=model, server=None, owner_id=owner_id,
                             ok=ok, cancelled=False, dur_ms=dur_ms, ttft_ms=None,
                             tokens_in=0, tokens_out=0, cost_usd=0.0, error=error)

    def take(self) -> tuple[list[_RunAgg], list[dict]]:
        """Atomically take buffered runs/steps for flush; call release() if commit fails."""
        with self._lock:
            runs = list(self._runs.values())
            self._runs.clear()
            steps = list(self._steps)
            self._steps.clear()
            return runs, steps

    def release(self, runs: list[_RunAgg], steps: list[dict]) -> None:
        """Restore un-committed runs/steps after a failed flush."""
        with self._lock:
            for agg in runs:
                cur = self._runs.get(agg.run_id)
                if cur is None:
                    self._runs[agg.run_id] = agg
                else:
                    cur.requests += agg.requests
                    cur.errors += agg.errors
                    cur.tokens_in += agg.tokens_in
                    cur.tokens_out += agg.tokens_out
                    cur.cost_usd += agg.cost_usd
                    cur.first_ts = min(cur.first_ts, agg.first_ts)
                    cur.last_ts = max(cur.last_ts, agg.last_ts)
                    cur.handoffs = (agg.handoffs + cur.handoffs)[:MAX_HANDOFFS]
            if steps:
                combined = list(steps) + list(self._steps)
                self._steps = deque(combined[-_MAX_QUEUE:], maxlen=_MAX_QUEUE)

    def drain(self) -> tuple[list[_RunAgg], list[dict]]:
        """Legacy helper; prefer take()/release() for at-least-once flush."""
        with self._lock:
            runs = list(self._runs.values())
            self._runs.clear()
            steps = list(self._steps)
            self._steps.clear()
            self._seq.clear()
            return runs, steps

    def peek_run(self, run_id: str) -> Optional[dict]:
        """Return buffered un-flushed run and step data for ``run_id``, or None."""
        with self._lock:
            agg = self._runs.get(run_id)
            steps = [self._step_to_dict(s) for s in self._steps if s.get("run_id") == run_id]
            if agg is None and not steps:
                return None
            run_dict = self._agg_to_dict(agg) if agg is not None else None
        return {"run": run_dict, "steps": steps}

    def peek_child_runs(
        self,
        *,
        parent_agent: str,
        session_key: str,
        exclude_run_id: Optional[str] = None,
    ) -> list[dict]:
        """Return buffered child runs sharing ``session_key`` with ``parent_agent``."""
        if not parent_agent or not session_key:
            return []
        with self._lock:
            return [
                self._agg_to_dict(agg)
                for agg in self._runs.values()
                if agg.session_key == session_key
                and agg.parent_agent == parent_agent
                and agg.run_id != exclude_run_id
            ]

    @staticmethod
    def _agg_to_dict(agg: _RunAgg) -> dict:
        return {
            "run_id": agg.run_id,
            "agent": agg.agent,
            "parent_agent": agg.parent_agent,
            "session_key": agg.session_key,
            "owner_id": agg.owner_id,
            "status": run_status(agg),
            "requests": agg.requests,
            "errors": agg.errors,
            "tokens_in": agg.tokens_in,
            "tokens_out": agg.tokens_out,
            "cost_usd": float(agg.cost_usd),
            "first_ts": agg.first_ts.isoformat() if agg.first_ts else None,
            "last_ts": agg.last_ts.isoformat() if agg.last_ts else None,
            "handoffs": list(agg.handoffs or []),
        }

    @staticmethod
    def _step_to_dict(s: dict) -> dict:
        ts = s.get("ts")
        return {
            "seq": int(s.get("seq") or 0),
            "ts": ts.isoformat() if isinstance(ts, datetime) else ts,
            "kind": normalize_span_kind(s.get("kind"), default="tool"),
            "agent": s.get("agent") or "unknown",
            "model": s.get("model") or "unknown",
            "server": s.get("server"),
            "status": s.get("status") or "ok",
            "dur_ms": round(float(s.get("dur_ms") or 0.0), 2),
            "ttft_ms": s.get("ttft_ms"),
            "tokens_in": int(s.get("tokens_in") or 0),
            "tokens_out": int(s.get("tokens_out") or 0),
            "tool": s.get("tool"),
            "error": s.get("error"),
        }



_recorder = AgentRecorder()


def get_recorder() -> AgentRecorder:
    return _recorder


def record_llm_step(**kwargs) -> None:
    """Fire-and-forget entry point used from RequestTracker.finish()."""
    try:
        _recorder.record_llm_step(**kwargs)
    except Exception:  # pragma: no cover - must never break the request path
        logger.debug("agents: record_llm_step failed", exc_info=True)


def record_mcp_step(*, run_ctx: dict, server: str, tool: str, ok: bool, dur_ms: float,
                    owner_id: Optional[str] = None, error: Optional[str] = None) -> None:
    """An MCP tools/call through the gateway, recorded as a ``kind="mcp"`` step.

    ``tool`` is stored as ``<server>__<tool>`` (the aggregated name clients
    see); ``server`` is the MCP server slug. Never raises.
    """
    try:
        ctx = {**run_ctx, "kind": "mcp", "tool": f"{server}__{tool}"[:128]}
        _recorder.record_llm_step(run_ctx=ctx, model="mcp", server=(server or None) and server[:64],
                                  owner_id=owner_id, ok=ok, cancelled=False, dur_ms=dur_ms,
                                  ttft_ms=None, tokens_in=0, tokens_out=0, cost_usd=0.0, error=error)
    except Exception:  # pragma: no cover - must never break the request path
        logger.debug("agents: record_mcp_step failed", exc_info=True)


def record_client_step(
    *,
    run_id: str,
    agent: str,
    name: str,
    kind: str = "tool",
    duration_ms: float = 0.0,
    status: str = "ok",
    model: Optional[str] = None,
    owner_id: Optional[str] = None,
    parent_agent: Optional[str] = None,
    session_id: Optional[str] = None,
    error: Optional[str] = None,
) -> dict:
    """Record a client-reported step (SDK ``report_step`` / ``POST /v1/agents/steps``)."""
    norm_kind = normalize_span_kind(kind, default="tool")
    norm_status = status.strip().lower() if isinstance(status, str) else "ok"
    if norm_status not in ("ok", "error", "cancelled"):
        norm_status = "ok"
    if norm_kind == "error" and norm_status == "ok":
        norm_status = "error"

    clean_run_id = _clean(run_id, 64) or "unknown"
    clean_agent = _clean(agent, 64) or "unknown"
    clean_parent = _clean(parent_agent, 64)
    clean_session = _clean(session_id, 128)
    clean_name = _clean(name, 128) or norm_kind
    dur = max(0.0, float(duration_ms or 0.0))

    ctx = {
        "run_id": clean_run_id,
        "agent": clean_agent,
        "parent_agent": clean_parent,
        "session_key": clean_session,
        "kind": norm_kind,
        "tool": clean_name,
    }
    ok = norm_status == "ok"
    cancelled = norm_status == "cancelled"
    eff_model = _clean(model, 128) or norm_kind
    _recorder.record_llm_step(
        run_ctx=ctx,
        model=eff_model,
        server=None,
        owner_id=owner_id,
        ok=ok,
        cancelled=cancelled,
        dur_ms=dur,
        ttft_ms=None,
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        error=error,
    )
    return {
        "accepted": True,
        "run_id": clean_run_id,
        "agent": clean_agent,
        "kind": norm_kind,
        "tool": clean_name,
        "status": norm_status,
        "dur_ms": round(dur, 2),
    }


def run_status(agg: _RunAgg) -> str:
    if agg.errors and agg.errors >= max(1, agg.requests // 2):
        return "failed"
    idle = (datetime.now(timezone.utc).replace(tzinfo=None) - agg.last_ts).total_seconds()
    return "active" if idle < RUN_IDLE_COMPLETE_S else "completed"


async def flush_agent_records() -> int:
    """Persist queued runs/steps with at-least-once durability. Returns rows written."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from sqlmodel import select

    from ..database import get_session_context
    from ..licensing.gate import obs_mode
    from ..models import AgentRun, AgentStep

    if obs_mode() != "full":
        # Agent runs are a full-plan page. On a live-only plan (and when observability is off)
        # the queued runs/steps are dropped instead of written, so memory stays bounded.
        _recorder.drain()
        return 0

    runs, steps = _recorder.take()
    if not runs and not steps:
        return 0

    written = 0
    try:
        async with get_session_context() as session:
            bind = session.get_bind()
            sqlite = "sqlite" in getattr(getattr(bind, "dialect", None), "name", "")
            ins = (sqlite_insert if sqlite else pg_insert)

            if runs:
                run_ids = [agg.run_id for agg in runs]
                existing_rows = (await session.execute(
                    select(AgentRun).where(AgentRun.run_id.in_(run_ids))
                )).scalars().all()
                existing_map = {r.run_id: r for r in existing_rows}

                needed_sessions = {
                    agg.session_key
                    for agg in runs
                    if agg.run_id not in existing_map and agg.parent_agent is None and agg.session_key
                }
                latest_sibling: dict[str, str] = {}
                if needed_sessions:
                    sib_rows = (await session.execute(
                        select(AgentRun.session_key, AgentRun.agent, AgentRun.last_ts)
                        .where(AgentRun.session_key.in_(needed_sessions))
                        .order_by(AgentRun.last_ts.desc())
                    )).all()
                    for sk, ag, _lts in sib_rows:
                        if sk and sk not in latest_sibling:
                            latest_sibling[sk] = ag

                run_values = []
                for agg in runs:
                    existing = existing_map.get(agg.run_id)
                    parent = agg.parent_agent
                    handoffs = list(agg.handoffs)
                    first_ts = agg.first_ts
                    requests = agg.requests
                    errors = agg.errors
                    tokens_in = agg.tokens_in
                    tokens_out = agg.tokens_out
                    cost_usd = agg.cost_usd
                    if existing is not None:
                        already = bool(handoffs) and handoffs[-1].get("to") == agg.agent
                        if (
                            not already
                            and agg.agent
                            and existing.agent
                            and agg.agent != existing.agent
                            and len(existing.handoffs or []) + len(handoffs) < MAX_HANDOFFS
                        ):
                            handoffs.insert(
                                0, {"from": existing.agent, "to": agg.agent, "ts": first_ts.isoformat()}
                            )
                        handoffs = (list(existing.handoffs or []) + handoffs)[:MAX_HANDOFFS]
                        first_ts = min(existing.first_ts, first_ts)
                        requests += existing.requests
                        errors += existing.errors
                        tokens_in += existing.tokens_in
                        tokens_out += existing.tokens_out
                        cost_usd += existing.cost_usd
                    elif parent is None and agg.session_key:
                        sib = latest_sibling.get(agg.session_key)
                        parent = sib if sib and sib != agg.agent else None

                    run_agg_view = type(agg).__new__(type(agg))
                    run_agg_view.errors = errors
                    run_agg_view.requests = requests
                    run_agg_view.last_ts = agg.last_ts
                    run_values.append({
                        "run_id": agg.run_id,
                        "agent": agg.agent,
                        "parent_agent": parent,
                        "session_key": agg.session_key,
                        "owner_id": agg.owner_id,
                        "status": run_status(run_agg_view),
                        "requests": requests,
                        "errors": errors,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                        "cost_usd": cost_usd,
                        "first_ts": first_ts,
                        "last_ts": agg.last_ts,
                        "handoffs": handoffs,
                    })

                chunk = 50 if sqlite else 500
                for i in range(0, len(run_values), chunk):
                    batch = run_values[i:i + chunk]
                    stmt = ins(AgentRun).values(batch)
                    upd = {
                        col: getattr(stmt.excluded, col)
                        for col in batch[0]
                        if col not in ("run_id", "first_ts")
                    }
                    await session.execute(
                        stmt.on_conflict_do_update(index_elements=["run_id"], set_=upd)
                    )
                written += len(run_values)

            if steps:
                max_seq: dict[str, int] = {}
                step_run_ids = {s["run_id"] for s in steps}
                rows = (await session.execute(
                    select(AgentStep.run_id, AgentStep.seq).where(AgentStep.run_id.in_(step_run_ids))
                )).all()
                for rid, sq in rows:
                    max_seq[rid] = max(max_seq.get(rid, 0), sq)
                next_seq: dict[str, int] = dict(max_seq)
                step_vals = []
                for s in steps:
                    rid = s["run_id"]
                    next_seq[rid] = next_seq.get(rid, 0) + 1
                    s_copy = dict(s)
                    s_copy["seq"] = next_seq[rid]
                    step_vals.append(s_copy)
                step_chunk = 40 if sqlite else 500
                for i in range(0, len(step_vals), step_chunk):
                    await session.execute(ins(AgentStep).values(step_vals[i:i + step_chunk]))
                written += len(step_vals)

            await session.commit()
    except BaseException:
        _recorder.record_flush_error()
        _recorder.release(runs, steps)
        raise

    _recorder.record_flush_ok(written)
    return written


def get_agent_trace_health() -> dict[str, Any]:
    """Return runtime health counters for the in-memory AgentRecorder pipeline."""
    from ..licensing.gate import obs_mode

    info = _recorder.health()
    info["obs_mode"] = obs_mode()
    return info


async def agent_run_queries(limit: int = 50, agent: Optional[str] = None,
                            status: Optional[str] = None) -> list[dict]:
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun

    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=RUN_IDLE_COMPLETE_S)
    async with get_session_context() as session:
        stmt = select(AgentRun)
        if agent:
            stmt = stmt.where(col(AgentRun.agent).ilike(f"%{agent}%"))
        if status == "active":
            stmt = stmt.where(AgentRun.status == "active", col(AgentRun.last_ts) >= cutoff)
        elif status == "completed":
            stmt = stmt.where((AgentRun.status == "completed") |
                              ((AgentRun.status == "active") & (col(AgentRun.last_ts) < cutoff)))
        elif status:
            stmt = stmt.where(AgentRun.status == status)
        stmt = stmt.order_by(col(AgentRun.last_ts).desc()).limit(limit)
        rows = (await session.execute(stmt)).scalars().all()
    return [_run_dict(r) for r in rows]


def _parse_ts(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, str) and value:
        try:
            dt = datetime.fromisoformat(value)
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            return None
    return None


def _step_fingerprint(step: dict) -> tuple:
    return (
        step.get("ts"),
        step.get("kind"),
        step.get("agent"),
        step.get("model"),
        step.get("server"),
        step.get("tool"),
        step.get("status"),
        round(float(step.get("dur_ms") or 0.0), 2),
        int(step.get("tokens_in") or 0),
        int(step.get("tokens_out") or 0),
        step.get("error"),
    )


def _merge_run_dicts(db_run: Optional[dict], buf_run: Optional[dict]) -> Optional[dict]:
    if db_run is None:
        return dict(buf_run) if buf_run is not None else None
    if buf_run is None:
        return dict(db_run)

    requests = int(db_run.get("requests") or 0) + int(buf_run.get("requests") or 0)
    errors = int(db_run.get("errors") or 0) + int(buf_run.get("errors") or 0)
    tokens_in = int(db_run.get("tokens_in") or 0) + int(buf_run.get("tokens_in") or 0)
    tokens_out = int(db_run.get("tokens_out") or 0) + int(buf_run.get("tokens_out") or 0)
    cost_usd = float(db_run.get("cost_usd") or 0.0) + float(buf_run.get("cost_usd") or 0.0)

    db_first = _parse_ts(db_run.get("first_ts"))
    buf_first = _parse_ts(buf_run.get("first_ts"))
    first_dt = min([d for d in (db_first, buf_first) if d is not None], default=None)

    db_last = _parse_ts(db_run.get("last_ts"))
    buf_last = _parse_ts(buf_run.get("last_ts"))
    last_dt = max([d for d in (db_last, buf_last) if d is not None], default=None)

    handoffs = []
    seen_handoffs = set()
    for h in list(db_run.get("handoffs") or []) + list(buf_run.get("handoffs") or []):
        key = (h.get("from"), h.get("to"), h.get("ts"))
        if key not in seen_handoffs:
            seen_handoffs.add(key)
            handoffs.append(h)

    buf_agent = buf_run.get("agent")
    agent = buf_agent if (buf_agent and buf_agent != "unknown") else (db_run.get("agent") or "unknown")
    if errors and errors >= max(1, requests // 2):
        status = "failed"
    else:
        status = _effective_status("active", last_dt)

    return {
        "run_id": db_run["run_id"],
        "agent": agent,
        "parent_agent": db_run.get("parent_agent") or buf_run.get("parent_agent"),
        "session_key": db_run.get("session_key") or buf_run.get("session_key"),
        "owner_id": db_run.get("owner_id") or buf_run.get("owner_id"),
        "status": status,
        "requests": requests,
        "errors": errors,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": cost_usd,
        "first_ts": first_dt.isoformat() if first_dt else None,
        "last_ts": last_dt.isoformat() if last_dt else None,
        "handoffs": handoffs[:MAX_HANDOFFS],
    }


def _merge_steps(db_steps: list[dict], buf_steps: list[dict]) -> list[dict]:
    """Combine DB and buffered steps, dropping duplicates and ordering chronologically."""
    db_counts = Counter(_step_fingerprint(s) for s in db_steps)
    combined = [dict(s) for s in db_steps]
    for bs in buf_steps:
        fp = _step_fingerprint(bs)
        if db_counts[fp] > 0:
            db_counts[fp] -= 1
            continue
        combined.append(dict(bs))

    combined.sort(key=lambda s: (_parse_ts(s.get("ts")) or datetime.min, int(s.get("seq") or 0)))

    seen_seqs: set[int] = set()
    max_seq = 0
    for s in combined:
        seq = int(s.get("seq") or 0)
        if seq <= 0 or seq in seen_seqs:
            seq = max_seq + 1
        s["seq"] = seq
        seen_seqs.add(seq)
        if seq > max_seq:
            max_seq = seq
    return combined


def _db_step_to_dict(s) -> dict:
    return {
        "seq": int(s.seq),
        "ts": s.ts.isoformat() if s.ts else None,
        "kind": normalize_span_kind(s.kind, default="tool"),
        "agent": s.agent,
        "model": s.model,
        "server": s.server,
        "status": s.status,
        "dur_ms": round(float(s.dur_ms or 0.0), 2),
        "ttft_ms": s.ttft_ms,
        "tokens_in": int(s.tokens_in or 0),
        "tokens_out": int(s.tokens_out or 0),
        "tool": s.tool,
        "error": s.error,
    }


async def _load_run_and_steps(run_id: str) -> Optional[tuple[dict, list[dict], list[dict]]]:
    """Load run, merged steps, and child runs from DB + live ``_recorder`` buffer."""
    from sqlalchemy.exc import OperationalError
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun, AgentStep

    db_run_dict: Optional[dict] = None
    db_step_dicts: list[dict] = []
    db_children_map: dict[str, dict] = {}

    buf = _recorder.peek_run(run_id)
    try:
        async with get_session_context() as session:
            run = await session.get(AgentRun, run_id)
            if run is not None:
                db_run_dict = _run_dict(run)
            steps = (await session.execute(
                select(AgentStep).where(AgentStep.run_id == run_id)
                .order_by(col(AgentStep.ts), col(AgentStep.seq))
            )).scalars().all()
            db_step_dicts = [_db_step_to_dict(s) for s in steps]

            merged_preview = _merge_run_dicts(db_run_dict, buf["run"] if buf else None)
            sess_key = merged_preview.get("session_key") if merged_preview else None
            ag_name = merged_preview.get("agent") if merged_preview else None
            if sess_key and ag_name:
                child_rows = (await session.execute(
                    select(AgentRun).where(
                        AgentRun.session_key == sess_key,
                        AgentRun.parent_agent == ag_name,
                        AgentRun.run_id != run_id,
                    ).order_by(col(AgentRun.first_ts).asc()).limit(MAX_CHILD_RUNS)
                )).scalars().all()
                for cr in child_rows:
                    db_children_map[cr.run_id] = _run_dict(cr)
    except OperationalError:
        # In-memory / unmigrated test contexts may query buffered runs without tables.
        if buf is None:
            raise

    buf_run_dict = buf["run"] if buf else None
    buf_step_dicts = buf["steps"] if buf else []
    merged_run = _merge_run_dicts(db_run_dict, buf_run_dict)
    merged_steps = _merge_steps(db_step_dicts, buf_step_dicts)

    if merged_run is None and not merged_steps:
        return None
    if merged_run is None:
        first_ts = merged_steps[0].get("ts")
        last_ts = merged_steps[-1].get("ts")
        merged_run = {
            "run_id": run_id,
            "agent": merged_steps[-1].get("agent") or "unknown",
            "parent_agent": None,
            "session_key": None,
            "owner_id": None,
            "status": "active",
            "requests": len(merged_steps),
            "errors": sum(1 for s in merged_steps if s.get("status") == "error"),
            "tokens_in": sum(int(s.get("tokens_in") or 0) for s in merged_steps),
            "tokens_out": sum(int(s.get("tokens_out") or 0) for s in merged_steps),
            "cost_usd": 0.0,
            "first_ts": first_ts,
            "last_ts": last_ts,
            "handoffs": [],
        }

    # Merge buffered child runs matching session_key + parent_agent == run.agent.
    sess_key = merged_run.get("session_key")
    ag_name = merged_run.get("agent")
    if sess_key and ag_name:
        for bchild in _recorder.peek_child_runs(
            parent_agent=ag_name, session_key=sess_key, exclude_run_id=run_id
        ):
            cid = bchild["run_id"]
            db_children_map[cid] = _merge_run_dicts(db_children_map.get(cid), bchild)

    children = sorted(
        db_children_map.values(),
        key=lambda c: _parse_ts(c.get("first_ts")) or datetime.min,
    )[:MAX_CHILD_RUNS]

    return merged_run, merged_steps, children


async def agent_run_detail(run_id: str) -> Optional[dict]:
    loaded = await _load_run_and_steps(run_id)
    if loaded is None:
        return None
    run_dict, steps, _children = loaded
    return {"run": run_dict, "steps": steps}


async def agent_run_timeline(run_id: str) -> Optional[dict]:
    """Build execution waterfall, milestone events, child runs, and summary."""
    loaded = await _load_run_and_steps(run_id)
    if loaded is None:
        return None
    run_dict, steps, children = loaded

    run_first = _parse_ts(run_dict.get("first_ts"))
    run_last = _parse_ts(run_dict.get("last_ts"))
    step_dts = [_parse_ts(s.get("ts")) for s in steps if _parse_ts(s.get("ts")) is not None]

    if step_dts and run_first is not None:
        base_ts: Optional[datetime] = min(run_first, step_dts[0])
    elif step_dts:
        base_ts = step_dts[0]
    else:
        base_ts = run_first

    sum_step_dur = sum(max(0.0, float(s.get("dur_ms") or 0.0)) for s in steps)
    wall_ms = (
        max(0.0, (run_last - base_ts).total_seconds() * 1000.0)
        if (run_last is not None and base_ts is not None)
        else 0.0
    )
    total_duration_ms = round(sum_step_dur, 2) if sum_step_dur > 0 else round(wall_ms, 2)

    timeline: list[dict] = []
    events: list[dict] = []
    models_used: list[str] = []
    seen_models: set[str] = set()

    llm_ms = mcp_ms = tool_ms = db_ms = other_ms = 0.0
    llm_calls = mcp_calls = tool_calls = 0
    model_switches = 0
    step_errors = 0
    step_tokens_in = 0
    step_tokens_out = 0
    last_llm_model: Optional[str] = None

    for s in steps:
        ts_dt = _parse_ts(s.get("ts"))
        offset_ms = (
            round(max(0.0, (ts_dt - base_ts).total_seconds() * 1000.0), 2)
            if (ts_dt is not None and base_ts is not None)
            else 0.0
        )
        dur_ms = round(max(0.0, float(s.get("dur_ms") or 0.0)), 2)
        pct_of_total = (
            round((dur_ms / total_duration_ms) * 100.0, 2)
            if total_duration_ms > 0
            else 0.0
        )
        kind = normalize_span_kind(s.get("kind"), default="tool")
        model = s.get("model") or "unknown"
        status = s.get("status") or "ok"
        t_in = int(s.get("tokens_in") or 0)
        t_out = int(s.get("tokens_out") or 0)
        step_tokens_in += t_in
        step_tokens_out += t_out

        if kind == "llm":
            llm_ms += dur_ms
            llm_calls += 1
        elif kind == "mcp":
            mcp_ms += dur_ms
            mcp_calls += 1
        elif kind == "tool":
            tool_ms += dur_ms
            tool_calls += 1
        elif kind == "db":
            db_ms += dur_ms
        else:
            other_ms += dur_ms

        model_switched_from: Optional[str] = None
        if kind == "llm":
            clean_model = model.strip()
            if clean_model and clean_model != "unknown":
                if clean_model not in seen_models:
                    seen_models.add(clean_model)
                    models_used.append(clean_model)
                if last_llm_model is not None and clean_model != last_llm_model:
                    model_switched_from = last_llm_model
                    model_switches += 1
                    events.append({
                        "type": "model_switch",
                        "ts": s.get("ts"),
                        "seq": s.get("seq"),
                        "offset_ms": offset_ms,
                        "agent": s.get("agent"),
                        "from_model": last_llm_model,
                        "to_model": clean_model,
                        "detail": f"{last_llm_model} -> {clean_model}",
                    })
                last_llm_model = clean_model

        if kind == "compact":
            events.append({
                "type": "compaction",
                "ts": s.get("ts"),
                "seq": s.get("seq"),
                "offset_ms": offset_ms,
                "agent": s.get("agent"),
                "tool": s.get("tool"),
                "dur_ms": dur_ms,
                "status": status,
                "detail": s.get("tool") or "compaction",
            })
        elif kind == "handoff":
            events.append({
                "type": "handoff",
                "ts": s.get("ts"),
                "seq": s.get("seq"),
                "offset_ms": offset_ms,
                "agent": s.get("agent"),
                "tool": s.get("tool"),
                "detail": s.get("tool") or s.get("agent"),
            })

        if status == "error" or kind == "error":
            step_errors += 1
            events.append({
                "type": "error",
                "ts": s.get("ts"),
                "seq": s.get("seq"),
                "offset_ms": offset_ms,
                "agent": s.get("agent"),
                "kind": kind,
                "model": model,
                "tool": s.get("tool"),
                "error": s.get("error"),
                "detail": s.get("error") or s.get("tool") or kind,
            })

        timeline.append({
            "seq": s.get("seq"),
            "ts": s.get("ts"),
            "offset_ms": offset_ms,
            "dur_ms": dur_ms,
            "pct_of_total": pct_of_total,
            "kind": kind,
            "agent": s.get("agent"),
            "model": model,
            "server": s.get("server"),
            "tool": s.get("tool"),
            "status": status,
            "ttft_ms": s.get("ttft_ms"),
            "tokens_in": t_in,
            "tokens_out": t_out,
            "error": s.get("error"),
            "model_switched_from": model_switched_from,
        })

    for h in run_dict.get("handoffs") or []:
        hts = _parse_ts(h.get("ts"))
        hoff = (
            round(max(0.0, (hts - base_ts).total_seconds() * 1000.0), 2)
            if (hts is not None and base_ts is not None)
            else 0.0
        )
        events.append({
            "type": "handoff",
            "ts": h.get("ts"),
            "offset_ms": hoff,
            "from_agent": h.get("from"),
            "to_agent": h.get("to"),
            "detail": f"{h.get('from')} -> {h.get('to')}",
        })

    events.sort(key=lambda e: (float(e.get("offset_ms") or 0.0), e.get("ts") or ""))

    child_summaries = []
    for c in children:
        c_first = _parse_ts(c.get("first_ts"))
        c_last = _parse_ts(c.get("last_ts"))
        c_dur = (
            round(max(0.0, (c_last - c_first).total_seconds() * 1000.0), 2)
            if (c_first is not None and c_last is not None)
            else 0.0
        )
        child_summaries.append({**c, "duration_ms": c_dur})

    summary = {
        "total_steps": len(timeline),
        "total_duration_ms": total_duration_ms,
        "llm_ms": round(llm_ms, 2),
        "mcp_ms": round(mcp_ms, 2),
        "tool_ms": round(tool_ms, 2),
        "db_ms": round(db_ms, 2),
        "other_ms": round(other_ms, 2),
        "llm_calls": llm_calls,
        "mcp_calls": mcp_calls,
        "tool_calls": tool_calls,
        "model_switches": model_switches,
        "errors": step_errors if timeline else int(run_dict.get("errors") or 0),
        "tokens_in": max(step_tokens_in, int(run_dict.get("tokens_in") or 0)),
        "tokens_out": max(step_tokens_out, int(run_dict.get("tokens_out") or 0)),
        "cost_usd": round(float(run_dict.get("cost_usd") or 0.0), 6),
        "models_used": models_used,
    }

    return {
        "run": run_dict,
        "children": child_summaries,
        "timeline": timeline,
        "events": events,
        "summary": summary,
    }


async def agents_summary(hours: int = 1) -> dict:
    from sqlalchemy import func
    from sqlmodel import col, select

    from ..database import get_session_context
    from ..models import AgentRun

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    active_cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=RUN_IDLE_COMPLETE_S)
    async with get_session_context() as session:
        active = (await session.execute(
            select(func.count()).select_from(AgentRun)
            .where(AgentRun.status == "active", col(AgentRun.last_ts) >= active_cutoff)
        )).scalar() or 0
        rows = (await session.execute(
            select(func.count(), func.coalesce(func.sum(AgentRun.errors), 0),
                   func.coalesce(func.sum(AgentRun.tokens_in + AgentRun.tokens_out), 0),
                   func.coalesce(func.sum(AgentRun.cost_usd), 0.0), AgentRun.agent)
            .where(AgentRun.last_ts >= since).group_by(AgentRun.agent)
        )).all()
        total = (await session.execute(
            select(func.count()).select_from(AgentRun).where(AgentRun.last_ts >= since)
        )).scalar() or 0
    return {
        "active_runs": int(active),
        "runs_1h": int(total),
        "agents": [{"agent": r[4], "runs_1h": int(r[0]), "errors_1h": int(r[1]),
                    "tokens_1h": int(r[2]), "cost_1h_usd": float(r[3])} for r in rows],
    }


def _effective_status(status: Optional[str], last_ts: Optional[datetime]) -> str:
    """Stored status goes stale for runs that never flush again; derive at read."""
    if status == "active" and last_ts is not None:
        idle = (datetime.now(timezone.utc).replace(tzinfo=None) - last_ts).total_seconds()
        if idle >= RUN_IDLE_COMPLETE_S:
            return "completed"
    return status or "completed"


def _run_dict(r) -> dict:
    return {
        "run_id": r.run_id, "agent": r.agent, "parent_agent": r.parent_agent,
        "session_key": r.session_key, "owner_id": r.owner_id,
        "status": _effective_status(r.status, r.last_ts),
        "requests": r.requests, "errors": r.errors, "tokens_in": r.tokens_in,
        "tokens_out": r.tokens_out, "cost_usd": float(r.cost_usd),
        "first_ts": r.first_ts.isoformat() if r.first_ts else None,
        "last_ts": r.last_ts.isoformat() if r.last_ts else None,
        "handoffs": list(r.handoffs or []),
    }
