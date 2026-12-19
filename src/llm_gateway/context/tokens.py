"""Token budgeting for the Redis Context Manager.

Uses fast local estimation (``body_budget.approx_tokens``) by default so the
gateway needs no heavy tokenizer dependency. Optionally queries an upstream
vLLM ``POST /tokenize`` endpoint with a short TTL cache when
``CONTEXT_TOKENIZE_ENABLED=true``.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional

import httpx

from ..cache import TTLCache
from ..services.body_budget import approx_tokens, content_to_text

logger = logging.getLogger(__name__)

_PER_MESSAGE_OVERHEAD = 4
_tokenize_cache = TTLCache(ttl_seconds=120.0, max_size=512)


def estimate_message_tokens(msg: Any) -> int:
    """Estimate token count for a single OpenAI or Anthropic message dict."""
    if not isinstance(msg, dict):
        return _PER_MESSAGE_OVERHEAD + approx_tokens(str(msg))
    total = _PER_MESSAGE_OVERHEAD
    total += approx_tokens(content_to_text(msg.get("content")))
    tc = msg.get("tool_calls")
    if tc:
        try:
            total += approx_tokens(json.dumps(tc, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            total += approx_tokens(str(tc))
    if msg.get("name"):
        total += approx_tokens(str(msg["name"]))
    return total


def estimate_messages_tokens(
    messages: list[Any],
    *,
    tools: Any = None,
    system: Any = None,
) -> int:
    """Fast token estimate over messages + optional tool definitions and Anthropic system."""
    total = 0
    if system is not None:
        total += approx_tokens(content_to_text(system))
    for msg in messages or []:
        total += estimate_message_tokens(msg)
    if tools:
        try:
            total += approx_tokens(json.dumps(tools, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            total += approx_tokens(str(tools))
    return total


def _cache_key(base_url: str, model: str, messages: list[Any]) -> str:
    payload = json.dumps(messages, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    digest = hashlib.blake2b(payload, digest_size=16).hexdigest()
    return f"{base_url}|{model}|{digest}"


async def count_tokens(
    messages: list[Any],
    *,
    tools: Any = None,
    system: Any = None,
    backend: Any = None,
    model: str = "",
    headers: Optional[dict[str, str]] = None,
    use_upstream: bool = False,
    timeout_s: float = 1.5,
    client: Optional[httpx.AsyncClient] = None,
) -> int:
    """Return upstream vLLM /tokenize count when enabled and available, else local estimate."""
    if not use_upstream or backend is None:
        return estimate_messages_tokens(messages, tools=tools, system=system)

    bt = getattr(backend, "backend_type", "")
    bt_val = str(getattr(bt, "value", bt) or "").lower()
    if bt_val != "vllm":
        return estimate_messages_tokens(messages, tools=tools, system=system)

    base = str(getattr(backend, "base_url", "") or "").rstrip("/")
    if not base:
        return estimate_messages_tokens(messages, tools=tools, system=system)
    if base.endswith("/v1"):
        base = base[:-3]

    key = _cache_key(base, model, messages)
    hit, cached = _tokenize_cache.get(key)
    if hit and isinstance(cached, int):
        return cached

    url = f"{base}/tokenize"
    req_body: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        req_body["tools"] = tools
    own = client is None
    http = client or httpx.AsyncClient(timeout=timeout_s)
    try:
        resp = await http.post(url, json=req_body, headers={k: v for k, v in (headers or {}).items() if k.lower() == "authorization"})
        if resp.status_code == 200:
            data = resp.json()
            count = data.get("count")
            if isinstance(count, int) and count >= 0:
                _tokenize_cache.set(key, count)
                return count
    except Exception as exc:
        logger.debug("upstream /tokenize unavailable (%s); using local estimate", exc)
    finally:
        if own:
            await http.aclose()

    return estimate_messages_tokens(messages, tools=tools, system=system)
