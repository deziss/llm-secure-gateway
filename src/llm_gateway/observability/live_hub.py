"""Shared live payload cache, topic filtering, and SSE delta-patch stream hub.

Replaces per-client full payload rebuilds with one shared snapshot per poller
or ingest revision, topic-scoped filtering, a bounded 32-revision history ring
for ``Last-Event-ID`` recovery, and SSE delta patches + periodic snapshots +
heartbeats.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Optional

from .collect import poller

VALID_TOPICS: tuple[str, ...] = (
    "models",
    "groups",
    "servers",
    "gpus",
    "nodes",
    "deployments",
    "process",
    "sinks",
)
METADATA_KEYS: tuple[str, ...] = ("instance", "replicas", "scope", "generated_at", "rev")

FULL_SNAPSHOT_INTERVAL_S = 30.0
HEARTBEAT_INTERVAL_S = 15.0
DEFAULT_HISTORY_SIZE = 32
DEFAULT_CACHE_TTL_S = 5.0
DEFAULT_POLL_INTERVAL_S = 0.25

PayloadBuilder = Callable[[dict[str, list[str]]], Awaitable[dict[str, Any]]]


def parse_topics(topics: Iterable[str] | str | None) -> tuple[str, ...]:
    """Validate and canonicalize a topic list or comma-separated string.

    Returns all ``VALID_TOPICS`` when ``topics`` is ``None`` or empty.
    Raises ``ValueError`` if any unknown topic name is supplied.
    """
    if topics is None:
        return VALID_TOPICS
    if isinstance(topics, str):
        raw = [part.strip() for part in topics.split(",") if part.strip()]
    else:
        raw = [str(part).strip() for part in topics if str(part).strip()]
    if not raw:
        return VALID_TOPICS

    unknown = [t for t in raw if t not in VALID_TOPICS]
    if unknown:
        raise ValueError(f"Unknown topic(s): {', '.join(unknown)}")
    selected = set(raw)
    return tuple(t for t in VALID_TOPICS if t in selected)


#: Topics a live-only (Community) license may read. ``process`` is the gateway's own health
#: card, which the Infrastructure > Gateway tab shows; nodes, deployments and sinks are Pro.
LIVE_ONLY_TOPICS: tuple[str, ...] = ("models", "groups", "servers", "gpus", "process")


def narrow_topics(topics: tuple[str, ...]) -> tuple[str, ...]:
    """Drop the topics this license does not serve; unchanged on the full observability plan.

    Narrowing (rather than a 403) keeps one client working on both plans: it asks for
    what it wants and gets what the plan includes. May return an empty tuple, which
    ``_slice_payload`` renders as metadata only.
    """
    from ..licensing.gate import obs_mode

    if obs_mode() == "full":
        return topics
    return tuple(t for t in topics if t in LIVE_ONLY_TOPICS)


def _strip_engine_blobs(deployments: Any) -> dict[str, Any]:
    """Ensure ``deployments.engines`` omits large ``model_stats`` blobs."""
    if not isinstance(deployments, dict):
        return {"engines": [], "containers": [], "docker_errors": [], "clusters": []}
    engines = []
    for eng in deployments.get("engines") or []:
        if isinstance(eng, dict):
            engines.append({k: v for k, v in eng.items() if k != "model_stats"})
    return {
        "engines": engines,
        "containers": list(deployments.get("containers") or []),
        "docker_errors": list(deployments.get("docker_errors") or []),
        "clusters": list(deployments.get("clusters") or []),
    }


def _slice_payload(payload: dict[str, Any], topics: tuple[str, ...]) -> dict[str, Any]:
    out: dict[str, Any] = {k: payload.get(k) for k in METADATA_KEYS}
    for topic in topics:
        out[topic] = payload.get(topic)
    return out


def _diff_list(
    prev_rows: list[dict[str, Any]] | None,
    curr_rows: list[dict[str, Any]] | None,
    id_fn: Callable[[dict[str, Any]], str],
) -> Optional[dict[str, Any]]:
    prev_map = {id_fn(r): r for r in (prev_rows or [])}
    curr_map = {id_fn(r): r for r in (curr_rows or [])}
    upsert = [
        row for row_id, row in curr_map.items()
        if row_id not in prev_map or prev_map[row_id] != row
    ]
    remove = [row_id for row_id in prev_map if row_id not in curr_map]
    if not upsert and not remove:
        return None
    return {"upsert": upsert, "remove": remove}


_LIST_TOPIC_IDS: dict[str, Callable[[dict[str, Any]], str]] = {
    "models": lambda r: f"{r.get('server')}|{r.get('model')}",
    "groups": lambda r: str(r.get("group")),
    "servers": lambda r: str(r.get("name")),
    "gpus": lambda r: str(r.get("name")),
    "nodes": lambda r: str(r.get("name")),
    "sinks": lambda r: str(r.get("name")),
}

_DEPLOYMENT_SUBTOPIC_IDS: dict[str, Callable[[dict[str, Any]], str]] = {
    "engines": lambda r: str(r.get("server")),
    "containers": lambda r: f"{r.get('host')}|{r.get('id') or r.get('name')}",
    "clusters": lambda r: str(r.get("name")),
}


def compute_patch(
    prev_snapshot: dict[str, Any],
    curr_snapshot: dict[str, Any],
    topics: Iterable[str] | str | None = None,
) -> dict[str, Any]:
    """Compute per-topic upsert/remove patches between two full snapshots.

    Returns an empty dict when nothing in the requested ``topics`` changed.
    """
    # A tuple is an already-resolved topic set (the hub's): keep it as is, even when narrowing
    # left it empty, which parse_topics would read as "all topics".
    active = topics if isinstance(topics, tuple) else parse_topics(topics)
    patches: dict[str, Any] = {}

    for topic in active:
        if topic in _LIST_TOPIC_IDS:
            diff = _diff_list(
                prev_snapshot.get(topic),
                curr_snapshot.get(topic),
                _LIST_TOPIC_IDS[topic],
            )
            if diff is not None:
                patches[topic] = diff
        elif topic == "deployments":
            prev_dep = prev_snapshot.get("deployments") or {}
            curr_dep = curr_snapshot.get("deployments") or {}
            dep_patch: dict[str, Any] = {}
            for sub, id_fn in _DEPLOYMENT_SUBTOPIC_IDS.items():
                diff = _diff_list(prev_dep.get(sub), curr_dep.get(sub), id_fn)
                if diff is not None:
                    dep_patch[sub] = diff
            prev_err = prev_dep.get("docker_errors") or []
            curr_err = curr_dep.get("docker_errors") or []
            if curr_err != prev_err:
                dep_patch["docker_errors"] = list(curr_err)
            if dep_patch:
                patches["deployments"] = dep_patch
        elif topic == "process":
            prev_proc = prev_snapshot.get("process") or {}
            curr_proc = curr_snapshot.get("process") or {}
            if curr_proc != prev_proc:
                patches["process"] = curr_proc

    return patches


async def _default_payload_builder(overrides: dict[str, list[str]]) -> dict[str, Any]:
    from . import api as obs_api

    return await obs_api.build_payload(overrides)


def _overrides_sig(overrides: dict[str, list[str]] | None) -> str:
    return json.dumps(overrides or {}, sort_keys=True)


class LiveHub:
    """Coalescing snapshot cache + bounded history ring + SSE delta streamer."""

    def __init__(
        self,
        *,
        payload_builder: Optional[PayloadBuilder] = None,
        rev_fn: Optional[Callable[[], int]] = None,
        overrides_fn: Optional[Callable[[], Optional[dict[str, list[str]]]]] = None,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        history_size: int = DEFAULT_HISTORY_SIZE,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        full_snapshot_interval_s: float = FULL_SNAPSHOT_INTERVAL_S,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Revisions restart at 0 in every process and differ per replica, so
        # event ids carry this epoch: a Last-Event-ID minted by another
        # process (restart, or a reconnect routed to another replica) is not
        # mistaken for one of ours and gets a full snapshot instead of a
        # patch against the wrong base.
        self.epoch = uuid.uuid4().hex[:12]
        self._payload_builder = payload_builder or _default_payload_builder
        self._rev_fn = rev_fn or poller.revision
        self._overrides_fn = overrides_fn or poller.get_overrides
        self.cache_ttl_s = max(0.0, float(cache_ttl_s))
        self.history_size = max(1, int(history_size))
        self.poll_interval_s = max(0.01, float(poll_interval_s))
        self.full_snapshot_interval_s = max(0.1, float(full_snapshot_interval_s))
        self.heartbeat_interval_s = max(0.1, float(heartbeat_interval_s))
        self.clock = clock

        self._cache: Optional[dict[str, Any]] = None
        self._history: OrderedDict[int, dict[str, Any]] = OrderedDict()
        self._lock_guard = threading.Lock()
        self._loop_locks: dict[int, asyncio.Lock] = {}

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        key = id(loop)
        with self._lock_guard:
            lock = self._loop_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._loop_locks[key] = lock
            return lock

    def _cache_valid(self, rev: int, ov_sig: str, now: float) -> bool:
        c = self._cache
        if c is None:
            return False
        if c["rev"] != rev or c["overrides_sig"] != ov_sig:
            return False
        return (now - c["built_at"]) <= self.cache_ttl_s

    def _normalize_full(self, raw: dict[str, Any], rev: int) -> dict[str, Any]:
        payload = dict(raw)
        payload["rev"] = rev
        payload.setdefault("nodes", [])
        if "deployments" in payload:
            payload["deployments"] = _strip_engine_blobs(payload["deployments"])
        return payload

    def _record_history(self, rev: int, full_payload: dict[str, Any]) -> None:
        self._history[rev] = full_payload
        self._history.move_to_end(rev)
        while len(self._history) > self.history_size:
            self._history.popitem(last=False)

    def get_history_snapshot(self, rev: int) -> Optional[dict[str, Any]]:
        """Return a previously cached snapshot for ``rev`` if still in the history ring."""
        return self._history.get(rev)

    def clear_cache(self) -> None:
        """Clear cached snapshot and history ring (primarily for tests)."""
        self._cache = None
        self._history.clear()

    async def _get_full_and_slice(
        self,
        rev: int,
        overrides: dict[str, list[str]],
        topics_tuple: tuple[str, ...],
    ) -> tuple[dict[str, Any], dict[str, Any], str]:
        ov_sig = _overrides_sig(overrides)
        now = self.clock()
        if not self._cache_valid(rev, ov_sig, now):
            async with self._get_lock():
                now = self.clock()
                if not self._cache_valid(rev, ov_sig, now):
                    raw = await self._payload_builder(overrides)
                    full = self._normalize_full(raw, rev)
                    self._cache = {
                        "rev": rev,
                        "built_at": self.clock(),
                        "overrides_sig": ov_sig,
                        "payload": full,
                        "topic_slices": {},
                    }
                    self._record_history(rev, full)

        cache = self._cache
        assert cache is not None
        full_payload = cache["payload"]
        slices = cache["topic_slices"]
        entry = slices.get(topics_tuple)
        if entry is None:
            sliced = _slice_payload(full_payload, topics_tuple)
            entry = {
                "data": sliced,
                "json": json.dumps(sliced, default=str),
            }
            slices[topics_tuple] = entry
        return full_payload, dict(entry["data"]), entry["json"]

    async def get_payload(
        self,
        rev: int,
        overrides: dict[str, list[str]],
        topics: Iterable[str] | str | None = None,
    ) -> dict[str, Any]:
        """Return a topic-filtered snapshot for ``rev``, coalescing concurrent builds."""
        topics_tuple = narrow_topics(parse_topics(topics))
        _, sliced, _ = await self._get_full_and_slice(rev, overrides, topics_tuple)
        return sliced

    def _effective_overrides(self, initial: dict[str, list[str]]) -> dict[str, list[str]]:
        current = self._overrides_fn()
        return initial if current is None else current

    def event_id(self, rev: int) -> str:
        return f"{self.epoch}.{rev}"

    def _parse_last_event_id(self, request: Any, last_event_id: Optional[str]) -> Optional[int]:
        raw = last_event_id
        if raw is None and hasattr(request, "headers"):
            raw = request.headers.get("last-event-id")
        if raw is None:
            return None
        epoch, sep, rev = str(raw).strip().rpartition(".")
        if not sep or epoch != self.epoch:
            return None
        try:
            return int(rev)
        except (TypeError, ValueError):
            return None

    async def stream_events(
        self,
        request: Any,
        overrides: dict[str, list[str]],
        topics: Iterable[str] | str | None = None,
        last_event_id: Optional[str] = None,
    ) -> AsyncIterator[str]:
        """Yield SSE frames (``retry``, ``snapshot``, ``patch``, and ``: ping``)."""
        active_topics = narrow_topics(parse_topics(topics))
        yield "retry: 2000\n: connected\n\n"

        rev = self._rev_fn()
        eff_ov = self._effective_overrides(overrides)
        client_rev = self._parse_last_event_id(request, last_event_id)

        # Serve any cached snapshot immediately on fresh connect so the client
        # transitions out of "Connecting..." without waiting for a cold rebuild;
        # the loop below will push a delta patch if rev has moved ahead.
        cached = self._cache
        if (
            client_rev is None
            and cached is not None
            and cached.get("overrides_sig") == _overrides_sig(eff_ov)
        ):
            cached_full = cached["payload"]
            cached_rev = int(cached.get("rev", rev))
            slices = cached["topic_slices"]
            entry = slices.get(active_topics)
            if entry is None:
                sliced = _slice_payload(cached_full, active_topics)
                entry = {
                    "data": sliced,
                    "json": json.dumps(sliced, default=str),
                }
                slices[active_topics] = entry
            curr_full = cached_full
            curr_json = entry["json"]
            sent_rev = cached_rev
        else:
            curr_full, _, curr_json = await self._get_full_and_slice(rev, eff_ov, active_topics)
            sent_rev = rev

        if client_rev is not None and client_rev in self._history and client_rev <= rev:
            if client_rev < rev:
                prev_snap = self._history[client_rev]
                patches = compute_patch(prev_snap, curr_full, active_topics)
                if patches:
                    patch_obj = {
                        "rev": rev,
                        "generated_at": curr_full.get("generated_at"),
                        "patches": patches,
                    }
                    yield f"event: patch\nid: {self.event_id(rev)}\ndata: {json.dumps(patch_obj, default=str)}\n\n"
        else:
            yield f"event: snapshot\nid: {self.event_id(sent_rev)}\ndata: {curr_json}\n\n"

        last_sent_rev = sent_rev
        prev_full: dict[str, Any] = curr_full
        now = self.clock()
        next_snapshot_at = now + self.full_snapshot_interval_s
        next_ping_at = now + self.heartbeat_interval_s

        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(self.poll_interval_s)
            if await request.is_disconnected():
                break

            now = self.clock()
            rev = self._rev_fn()
            eff_ov = self._effective_overrides(overrides)

            if now >= next_snapshot_at:
                curr_full, _, curr_json = await self._get_full_and_slice(rev, eff_ov, active_topics)
                yield f"event: snapshot\nid: {self.event_id(rev)}\ndata: {curr_json}\n\n"
                last_sent_rev = rev
                prev_full = curr_full
                next_snapshot_at = now + self.full_snapshot_interval_s
                next_ping_at = now + self.heartbeat_interval_s
            elif rev != last_sent_rev:
                curr_full, _, curr_json = await self._get_full_and_slice(rev, eff_ov, active_topics)
                patches = compute_patch(prev_full, curr_full, active_topics)
                if patches:
                    patch_obj = {
                        "rev": rev,
                        "generated_at": curr_full.get("generated_at"),
                        "patches": patches,
                    }
                    yield f"event: patch\nid: {self.event_id(rev)}\ndata: {json.dumps(patch_obj, default=str)}\n\n"
                    next_ping_at = now + self.heartbeat_interval_s
                last_sent_rev = rev
                prev_full = curr_full
            elif now >= next_ping_at:
                yield ": ping\n\n"
                next_ping_at = now + self.heartbeat_interval_s


_HUB: Optional[LiveHub] = None
_HUB_LOCK = threading.Lock()


def get_live_hub() -> LiveHub:
    """Return the process-wide ``LiveHub`` singleton."""
    global _HUB
    if _HUB is None:
        with _HUB_LOCK:
            if _HUB is None:
                _HUB = LiveHub()
    return _HUB
