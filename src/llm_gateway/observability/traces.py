import threading
from collections import deque
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field


class RequestTrace(BaseModel):
    request_id: str
    timestamp: str
    owner_id: Optional[str] = "anonymous"
    model: str
    provider: Optional[str] = "unknown"
    status_code: int = 200
    duration_ms: float = 0.0
    ttft_ms: Optional[float] = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    cache_hit: bool = False
    error_type: Optional[str] = None
    phases: Dict[str, float] = Field(default_factory=dict)
    #: "model" for proxied client traffic; "internal" for LLM calls the gateway
    #: makes itself (vision bridge, audio, recovery retries, report narration).
    kind: str = "model"


class TraceRingBuffer:
    def __init__(self, capacity: int = 200):
        self.capacity = capacity
        self._deque: deque = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self.version = 0  # bumped on every record; lets publishers skip unchanged buffers

    def record(self, trace: RequestTrace) -> None:
        with self._lock:
            self._deque.appendleft(trace)
            self.version += 1

    def get_all(self, limit: int = 200) -> List[RequestTrace]:
        with self._lock:
            return list(self._deque)[:limit]


_global_trace_buffer = TraceRingBuffer(capacity=200)


def get_trace_buffer() -> TraceRingBuffer:
    return _global_trace_buffer


def merge_traces(groups: List[List[Dict[str, Any]]], limit: int) -> List[Dict[str, Any]]:
    """Merge trace dicts from several replicas: dedupe by request_id, newest first."""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for group in groups:
        for t in group:
            if not isinstance(t, dict):
                continue
            rid = t.get("request_id")
            if rid in seen:
                continue
            seen.add(rid)
            out.append(t)
    out.sort(key=lambda t: str(t.get("timestamp") or ""), reverse=True)
    return out[:limit]
