"""In-process KV-cache block-event tracker for serving engines.

Tracks HTTP push events from vLLM / SGLang workers (``stored``, ``evicted``,
``cleared``) without requiring Kubernetes or external dependencies, so the
router can prefer the backend with the highest exact KV prefix overlap.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Literal, Optional, Sequence

KvEventType = Literal["stored", "evicted", "cleared"]
VALID_KV_EVENTS: frozenset[str] = frozenset({"stored", "evicted", "cleared"})

DEFAULT_MAX_BLOCKS_PER_BACKEND = 50_000


@dataclass(frozen=True)
class KvBlockEvent:
    """Single KV-cache block lifecycle event pushed by a serving backend."""

    backend: str
    model: str
    block_hash: str
    event: KvEventType
    timestamp: float = field(default_factory=time.time)


@dataclass
class _BackendKvState:
    blocks: OrderedDict[str, str] = field(default_factory=OrderedDict)
    stored_events: int = 0
    evicted_events: int = 0
    cleared_events: int = 0
    last_event_ts: Optional[float] = None


class KvEventStore:
    """Thread-safe bounded per-backend LRU store of active KV block hashes."""

    def __init__(self, max_blocks_per_backend: int = DEFAULT_MAX_BLOCKS_PER_BACKEND):
        if max_blocks_per_backend <= 0:
            raise ValueError("max_blocks_per_backend must be positive")
        self.max_blocks_per_backend = max_blocks_per_backend
        self._lock = threading.RLock()
        self._backends: dict[str, _BackendKvState] = {}

    def ingest_event(self, event: KvBlockEvent) -> bool:
        """Apply a single KV block event. Returns ``True`` if applied."""
        if not event.backend or event.event not in VALID_KV_EVENTS:
            return False

        with self._lock:
            state = self._backends.setdefault(event.backend, _BackendKvState())
            state.last_event_ts = event.timestamp

            if event.event == "cleared":
                if event.model:
                    to_remove = [h for h, m in state.blocks.items() if m == event.model]
                    for h in to_remove:
                        state.blocks.pop(h, None)
                else:
                    state.blocks.clear()
                state.cleared_events += 1
                return True

            if not event.block_hash:
                return False

            if event.event == "stored":
                if event.block_hash in state.blocks:
                    state.blocks.move_to_end(event.block_hash)
                    state.blocks[event.block_hash] = event.model
                else:
                    state.blocks[event.block_hash] = event.model
                    while len(state.blocks) > self.max_blocks_per_backend:
                        state.blocks.popitem(last=False)
                state.stored_events += 1
                return True

            # evicted
            state.blocks.pop(event.block_hash, None)
            state.evicted_events += 1
            return True

    def ingest_batch(self, events: Sequence[KvBlockEvent]) -> int:
        """Apply a batch of KV block events. Returns the number of applied events."""
        applied = 0
        with self._lock:
            for event in events:
                if self.ingest_event(event):
                    applied += 1
        return applied

    def best_backend_for_hashes(
        self,
        candidates: Sequence[str],
        prefix_hashes: Sequence[str],
    ) -> tuple[Optional[str], float]:
        """Return ``(backend, overlap_ratio)`` with highest exact prefix overlap.

        Matches consecutive block hashes starting from index 0 (mirroring
        prefix-cache reuse where the first missing block stops KV reuse).
        Returns ``(None, 0.0)`` when inputs are empty or no candidate matches.
        """
        if not candidates or not prefix_hashes:
            return None, 0.0

        total = len(prefix_hashes)
        best_backend: Optional[str] = None
        best_ratio = 0.0

        with self._lock:
            for backend in candidates:
                state = self._backends.get(backend)
                if not state or not state.blocks:
                    continue
                matched = 0
                for block_hash in prefix_hashes:
                    if block_hash in state.blocks:
                        matched += 1
                    else:
                        break
                ratio = matched / total
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_backend = backend

        return best_backend, best_ratio

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of tracked backends and counts."""
        with self._lock:
            return {
                "max_blocks_per_backend": self.max_blocks_per_backend,
                "backends": {
                    name: {
                        "block_count": len(state.blocks),
                        "stored_events": state.stored_events,
                        "evicted_events": state.evicted_events,
                        "cleared_events": state.cleared_events,
                        "last_event_ts": state.last_event_ts,
                    }
                    for name, state in self._backends.items()
                },
            }


_singleton_lock = threading.Lock()
_kv_event_store: Optional[KvEventStore] = None


def get_kv_event_store() -> KvEventStore:
    """Return the process-global :class:`KvEventStore` singleton."""
    global _kv_event_store
    if _kv_event_store is None:
        with _singleton_lock:
            if _kv_event_store is None:
                _kv_event_store = KvEventStore()
    return _kv_event_store
