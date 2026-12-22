"""Lightweight in-process pub/sub event hub for MCP SSE streaming.

Supports ``notifications/tools/list_changed`` and SSE keep-alives with:
- bounded concurrent subscribers (``MCP_MAX_SSE_STREAMS``, default 100)
- bounded per-subscriber queues (slow clients drop oldest events, never block)
- clean unsubscribe cleanup on disconnect or cancellation
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_SSE_STREAMS = 100
DEFAULT_KEEPALIVE_SECONDS = 15.0
DEFAULT_RETRY_MS = 5000
DEFAULT_QUEUE_SIZE = 64

TOOLS_LIST_CHANGED = "notifications/tools/list_changed"


def max_sse_streams() -> int:
    try:
        return max(1, int(os.getenv("MCP_MAX_SSE_STREAMS", str(DEFAULT_MAX_SSE_STREAMS))))
    except ValueError:
        return DEFAULT_MAX_SSE_STREAMS


def sse_keepalive_seconds() -> float:
    try:
        val = float(os.getenv("MCP_SSE_KEEPALIVE_SECONDS", str(DEFAULT_KEEPALIVE_SECONDS)))
        return val if val > 0 else DEFAULT_KEEPALIVE_SECONDS
    except ValueError:
        return DEFAULT_KEEPALIVE_SECONDS


def sse_retry_ms() -> int:
    try:
        return max(0, int(os.getenv("MCP_SSE_RETRY_MS", str(DEFAULT_RETRY_MS))))
    except ValueError:
        return DEFAULT_RETRY_MS


class SubscriptionLimitError(RuntimeError):
    """Raised when active SSE streams reach ``MCP_MAX_SSE_STREAMS``."""


@dataclass
class Subscriber:
    """One active client SSE subscription."""

    id: str
    owner_id: Optional[str] = None
    slug: Optional[str] = None
    channels: frozenset[str] = field(default_factory=lambda: frozenset({TOOLS_LIST_CHANGED}))
    last_event_id: Optional[str] = None
    queue: asyncio.Queue[tuple[int, dict[str, Any]]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=DEFAULT_QUEUE_SIZE)
    )
    closed: bool = False
    dropped: int = 0

    def matches(self, method: str, *, slug: Optional[str] = None, owner_id: Optional[str] = None) -> bool:
        if self.closed:
            return False
        if self.channels and method not in self.channels:
            return False
        if owner_id is not None and self.owner_id is not None and self.owner_id != owner_id:
            return False
        if slug is not None and self.slug is not None and self.slug != slug:
            return False
        return True

    def enqueue(self, seq: int, payload: dict[str, Any]) -> None:
        if self.closed:
            return
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self.queue.put_nowait((seq, payload))
        except asyncio.QueueFull:
            self.dropped += 1


class SubscriptionHub:
    """In-process fan-out hub for MCP server-to-client SSE notifications."""

    def __init__(self) -> None:
        self._subscribers: dict[str, Subscriber] = {}
        self._seq: int = 0

    @property
    def active_count(self) -> int:
        return len(self._subscribers)

    @property
    def seq(self) -> int:
        return self._seq

    def subscribe(
        self,
        *,
        owner_id: Optional[str] = None,
        slug: Optional[str] = None,
        channels: Optional[Iterable[str]] = None,
        last_event_id: Optional[str] = None,
        max_streams: Optional[int] = None,
    ) -> Subscriber:
        limit = max_sse_streams() if max_streams is None else max(1, max_streams)
        if len(self._subscribers) >= limit:
            raise SubscriptionLimitError(f"Maximum concurrent SSE streams ({limit}) reached")
        sub_channels = (
            frozenset(c for c in channels if isinstance(c, str) and c.strip())
            if channels is not None
            else frozenset({TOOLS_LIST_CHANGED})
        )
        sub = Subscriber(
            id=secrets.token_urlsafe(12),
            owner_id=owner_id,
            slug=slug,
            channels=sub_channels,
            last_event_id=last_event_id,
        )
        self._subscribers[sub.id] = sub
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        sub.closed = True
        self._subscribers.pop(sub.id, None)

    def publish(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        *,
        slug: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> int:
        """Broadcast a JSON-RPC 2.0 notification to matching subscribers."""
        self._seq += 1
        seq = self._seq
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params

        delivered = 0
        for sub in list(self._subscribers.values()):
            if sub.matches(method, slug=slug, owner_id=owner_id):
                sub.enqueue(seq, payload)
                delivered += 1
        return delivered

    def notify_tools_list_changed(
        self,
        slug: Optional[str] = None,
        *,
        owner_id: Optional[str] = None,
    ) -> int:
        """Notify subscribers that the available tool list changed."""
        params = {"server": slug} if slug else None
        return self.publish(TOOLS_LIST_CHANGED, params=params, slug=slug, owner_id=owner_id)

    def clear(self) -> None:
        for sub in list(self._subscribers.values()):
            sub.closed = True
        self._subscribers.clear()


_hub: Optional[SubscriptionHub] = None


def get_subscription_hub() -> SubscriptionHub:
    global _hub
    if _hub is None:
        _hub = SubscriptionHub()
    return _hub


def format_sse_retry(ms: int) -> str:
    return f"retry: {int(ms)}\n\n"


def format_sse_keepalive() -> str:
    return ": keepalive\n\n"


def format_sse_event(
    payload: dict[str, Any],
    *,
    event_id: Optional[int | str] = None,
    event: Optional[str] = "message",
) -> str:
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    if event:
        lines.append(f"event: {event}")
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    lines.append(f"data: {data}")
    return "\n".join(lines) + "\n\n"


async def iter_sse_events(
    sub: Subscriber,
    *,
    hub: Optional[SubscriptionHub] = None,
    keepalive_seconds: Optional[float] = None,
    retry_ms: Optional[int] = None,
    is_disconnected: Optional[Callable[[], Awaitable[bool]]] = None,
    max_frames: Optional[int] = None,
) -> AsyncIterator[str]:
    """Yield formatted SSE frames for ``sub`` until disconnected or closed.

    Always unsubscribes ``sub`` in ``finally``.
    """
    active_hub = hub if hub is not None else get_subscription_hub()
    interval = sse_keepalive_seconds() if keepalive_seconds is None else keepalive_seconds
    retry = sse_retry_ms() if retry_ms is None else retry_ms
    frames = 0
    try:
        yield format_sse_retry(retry)
        frames += 1
        while not sub.closed:
            if max_frames is not None and frames >= max_frames:
                break
            if is_disconnected is not None and await is_disconnected():
                break
            try:
                seq, payload = await asyncio.wait_for(sub.queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield format_sse_keepalive()
                frames += 1
                continue
            yield format_sse_event(payload, event_id=seq)
            frames += 1
    except asyncio.CancelledError:
        raise
    finally:
        active_hub.unsubscribe(sub)
