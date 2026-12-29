"""Official HTTP client for LLM Secure Gateway (sync + async).

Requires ``httpx`` at runtime when instantiating :class:`Gateway` or
:class:`AsyncGateway` (``pip install 'llm-gateway-sdk[http]'``). Importing this
module without ``httpx`` installed does not fail so the zero-dependency
:mod:`llm_gateway_sdk.core` helpers remain universally importable.
"""
from __future__ import annotations

import asyncio
import email.utils
import json
import random
import time
from datetime import datetime, timezone
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Iterator,
    Mapping,
    Optional,
    Sequence,
    Union,
)
from urllib.parse import urlencode

from .core import _env, agent_run as _core_agent_run, context_headers, current_run, run_headers

if TYPE_CHECKING:
    import httpx

_RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 529})
_TIMEOUT_STATUS_CODES = frozenset({408, 504})
_MAX_BACKOFF_SECONDS = 8.0
_MAX_RETRY_AFTER_SECONDS = 60.0

_COMPACTION_HEADER_MAP = {
    "x-gateway-context-session": "session",
    "x-gateway-context-mode": "mode",
    "x-gateway-context-utilization": "utilization",
    "x-gateway-context-epoch": "epoch",
    "x-gateway-context-tokens-saved": "tokens_saved",
    "x-gateway-context-recovery": "recovery",
    "x-gateway-context-digests": "digests",
    "x-gateway-context-lossy": "lossy",
    "x-gateway-compaction": "compaction",
}


def _require_httpx() -> Any:
    """Import httpx on demand with a clear, actionable error if missing."""
    try:
        import httpx  # type: ignore
    except ImportError as exc:
        raise ImportError(
            "httpx is required to use Gateway and AsyncGateway. "
            "Install it with: pip install 'llm-gateway-sdk[http]' (or pip install httpx>=0.28)"
        ) from exc
    return httpx


class _CaseInsensitiveHeaders(dict):
    """Dictionary preserving original header keys while supporting case-insensitive lookup."""

    def __init__(self, headers: Optional[Mapping[str, str]] = None) -> None:
        super().__init__()
        self._lower_to_key: dict[str, str] = {}
        if headers:
            for k, v in headers.items():
                self[str(k)] = str(v)

    def __setitem__(self, key: str, value: str) -> None:
        lk = key.lower()
        existing = self._lower_to_key.get(lk)
        if existing is not None and existing != key:
            super().__delitem__(existing)
        self._lower_to_key[lk] = key
        super().__setitem__(key, value)

    def __getitem__(self, key: str) -> str:
        if super().__contains__(key):
            return super().__getitem__(key)
        actual = self._lower_to_key.get(key.lower())
        if actual is not None:
            return super().__getitem__(actual)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        return super().__contains__(key) or key.lower() in self._lower_to_key


def _coerce_scalar(value: str) -> Any:
    s = value.strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        if "." in s or "e" in low:
            return float(s)
        return int(s)
    except ValueError:
        return s


def _parse_structured_header(value: Optional[str]) -> Any:
    """Parse JSON or semicolon-separated ``k=v`` gateway headers into Python types."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith("{") or text.startswith("["):
        try:
            return json.loads(text)
        except ValueError:
            return text
    if "=" in text:
        parsed: dict[str, Any] = {}
        for part in text.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            parsed[k.strip()] = _coerce_scalar(v)
        if parsed:
            return parsed
    return _coerce_scalar(text)


def _extract_reasoning_tokens(data: Any, headers: Mapping[str, str]) -> Optional[int]:
    if isinstance(data, Mapping):
        usage = data.get("usage")
        if isinstance(usage, Mapping):
            details = usage.get("completion_tokens_details")
            if isinstance(details, Mapping) and isinstance(details.get("reasoning_tokens"), int):
                return int(details["reasoning_tokens"])
            if isinstance(usage.get("reasoning_tokens"), int):
                return int(usage["reasoning_tokens"])
        if isinstance(data.get("reasoning_tokens"), int):
            return int(data["reasoning_tokens"])
        err = data.get("error")
        if isinstance(err, Mapping) and isinstance(err.get("reasoning_tokens"), int):
            return int(err["reasoning_tokens"])
    hdr = headers.get("x-gateway-reasoning-tokens")
    if hdr is not None:
        try:
            return int(hdr.strip())
        except ValueError:
            return None
    return None


def _extract_compaction(data: Any, headers: Mapping[str, str]) -> Any:
    if isinstance(data, Mapping) and data.get("compaction") is not None:
        return data.get("compaction")
    out: dict[str, Any] = {}
    for hdr_name, field_name in _COMPACTION_HEADER_MAP.items():
        val = headers.get(hdr_name)
        if val is not None:
            out[field_name] = _parse_structured_header(val) if field_name == "compaction" else _coerce_scalar(val)
    return out if out else None


class _DictModel:
    """Wrapper supporting both attribute access and dict-like indexing over JSON dicts."""

    _WRAP_FIELDS: dict[str, Any] = {}

    def __init__(self, raw: Optional[Mapping[str, Any]] = None) -> None:
        self._raw: dict[str, Any] = dict(raw) if raw is not None else {}

    @property
    def raw(self) -> dict[str, Any]:
        return self._raw

    def to_dict(self) -> dict[str, Any]:
        return dict(self._raw)

    def _wrap_value(self, key: str, value: Any) -> Any:
        if value is None:
            return None
        wrapper = self._WRAP_FIELDS.get(key)
        if wrapper is not None:
            if isinstance(value, list):
                return [wrapper(item) if isinstance(item, Mapping) else item for item in value]
            if isinstance(value, Mapping):
                return wrapper(value)
        if isinstance(value, Mapping):
            return _DictModel(value)
        if isinstance(value, list):
            return [_DictModel(item) if isinstance(item, Mapping) else item for item in value]
        return value

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._raw:
            return self._wrap_value(name, self._raw[name])
        raise AttributeError(f"{type(self).__name__!s} has no attribute {name!r}")

    def __getitem__(self, key: str) -> Any:
        if hasattr(type(self), key) and isinstance(getattr(type(self), key), property):
            return getattr(self, key)
        if key in self._raw:
            return self._wrap_value(key, self._raw[key])
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key in self._raw

    def keys(self):
        return self._raw.keys()

    def values(self):
        return [self[k] for k in self._raw.keys()]

    def items(self):
        return [(k, self[k]) for k in self._raw.keys()]

    def __iter__(self):
        return iter(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._raw!r})"


class UsageStats(_DictModel):
    """Token usage statistics with reasoning/cached token convenience properties."""

    @property
    def prompt_tokens(self) -> int:
        return int(self._raw.get("prompt_tokens") or 0)

    @property
    def completion_tokens(self) -> int:
        return int(self._raw.get("completion_tokens") or 0)

    @property
    def total_tokens(self) -> int:
        return int(self._raw.get("total_tokens") or 0)

    @property
    def reasoning_tokens(self) -> Optional[int]:
        details = self._raw.get("completion_tokens_details")
        if isinstance(details, Mapping) and details.get("reasoning_tokens") is not None:
            return int(details["reasoning_tokens"])
        if self._raw.get("reasoning_tokens") is not None:
            return int(self._raw["reasoning_tokens"])
        return None

    @property
    def cached_tokens(self) -> Optional[int]:
        details = self._raw.get("prompt_tokens_details")
        if isinstance(details, Mapping) and details.get("cached_tokens") is not None:
            return int(details["cached_tokens"])
        if self._raw.get("cached_tokens") is not None:
            return int(self._raw["cached_tokens"])
        return None


class ChatMessage(_DictModel):
    """Assistant/tool message inside a :class:`ChatChoice`."""

    @property
    def role(self) -> Optional[str]:
        return self._raw.get("role")

    @property
    def content(self) -> Optional[str]:
        return self._raw.get("content")


class ChatChoice(_DictModel):
    """Single choice in a :class:`ChatResponse`."""

    _WRAP_FIELDS = {"message": ChatMessage}

    @property
    def index(self) -> int:
        return int(self._raw.get("index") or 0)

    @property
    def message(self) -> Optional[ChatMessage]:
        msg = self._raw.get("message")
        return ChatMessage(msg) if isinstance(msg, Mapping) else None

    @property
    def finish_reason(self) -> Optional[str]:
        return self._raw.get("finish_reason")


class DeltaMessage(_DictModel):
    """Incremental delta payload in a :class:`ChunkChoice`."""

    @property
    def role(self) -> Optional[str]:
        return self._raw.get("role")

    @property
    def content(self) -> Optional[str]:
        return self._raw.get("content")


class ChunkChoice(_DictModel):
    """Single choice in a streaming :class:`ChatCompletionChunk`."""

    _WRAP_FIELDS = {"delta": DeltaMessage}

    @property
    def index(self) -> int:
        return int(self._raw.get("index") or 0)

    @property
    def delta(self) -> DeltaMessage:
        d = self._raw.get("delta")
        return DeltaMessage(d) if isinstance(d, Mapping) else DeltaMessage({})

    @property
    def finish_reason(self) -> Optional[str]:
        return self._raw.get("finish_reason")


class ChatCompletionChunk(_DictModel):
    """Single SSE chunk yielded by streaming chat completions."""

    _WRAP_FIELDS = {"choices": ChunkChoice, "usage": UsageStats}

    def __init__(
        self,
        raw: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        super().__init__(raw)
        self.headers = _CaseInsensitiveHeaders(headers)

    @property
    def choices(self) -> list[ChunkChoice]:
        raw_choices = self._raw.get("choices") or []
        return [ChunkChoice(c) if isinstance(c, Mapping) else c for c in raw_choices]

    @property
    def usage(self) -> Optional[UsageStats]:
        u = self._raw.get("usage")
        return UsageStats(u) if isinstance(u, Mapping) else None


class ChatResponse(_DictModel):
    """Non-streaming chat completion response with gateway metadata properties."""

    _WRAP_FIELDS = {"choices": ChatChoice, "usage": UsageStats}

    def __init__(
        self,
        raw: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        request_headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        super().__init__(raw)
        self.headers = _CaseInsensitiveHeaders(headers)
        self._request_headers = _CaseInsensitiveHeaders(request_headers)

    @property
    def choices(self) -> list[ChatChoice]:
        raw_choices = self._raw.get("choices") or []
        return [ChatChoice(c) if isinstance(c, Mapping) else c for c in raw_choices]

    @property
    def usage(self) -> Optional[UsageStats]:
        u = self._raw.get("usage")
        return UsageStats(u) if isinstance(u, Mapping) else None

    @property
    def spend_basis(self) -> Any:
        hdr = self.headers.get("x-gateway-spend-basis")
        if hdr is not None:
            return _parse_structured_header(hdr)
        return self._raw.get("spend_basis")

    @property
    def optimizer(self) -> Any:
        hdr = self.headers.get("x-gateway-optimizer")
        if hdr is not None:
            return _parse_structured_header(hdr)
        return self._raw.get("optimizer")

    @property
    def run_id(self) -> Optional[str]:
        return (
            self.headers.get("x-llm-gateway-run-id")
            or self.headers.get("x-gateway-run-id")
            or self._raw.get("run_id")
            or self._request_headers.get("x-llm-gateway-run-id")
        )

    @property
    def compaction(self) -> Any:
        return _extract_compaction(self._raw, self.headers)


class EmbeddingData(_DictModel):
    """Single embedding vector record."""


class EmbeddingResponse(_DictModel):
    """Embeddings endpoint response wrapper."""

    _WRAP_FIELDS = {"data": EmbeddingData, "usage": UsageStats}

    def __init__(
        self,
        raw: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        super().__init__(raw)
        self.headers = _CaseInsensitiveHeaders(headers)

    @property
    def data(self) -> list[EmbeddingData]:
        items = self._raw.get("data") or []
        return [EmbeddingData(d) if isinstance(d, Mapping) else d for d in items]

    @property
    def usage(self) -> Optional[UsageStats]:
        u = self._raw.get("usage")
        return UsageStats(u) if isinstance(u, Mapping) else None


class ModelObject(_DictModel):
    """Single model descriptor from ``/v1/models``."""


class ModelsListResponse(_DictModel):
    """Models list response wrapper."""

    _WRAP_FIELDS = {"data": ModelObject}

    def __init__(
        self,
        raw: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        super().__init__(raw)
        self.headers = _CaseInsensitiveHeaders(headers)

    @property
    def data(self) -> list[ModelObject]:
        items = self._raw.get("data") or []
        return [ModelObject(m) if isinstance(m, Mapping) else m for m in items]


class GatewayError(Exception):
    """Base exception raised for LLM Secure Gateway HTTP or transport failures."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        code: Optional[str] = None,
        request_id: Optional[str] = None,
        spend_basis: Any = None,
        optimizer: Any = None,
        reasoning_tokens: Optional[int] = None,
        body: Any = None,
        headers: Optional[Mapping[str, str]] = None,
        retry_after: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.request_id = request_id
        self.spend_basis = spend_basis
        self.optimizer = optimizer
        self.reasoning_tokens = reasoning_tokens
        self.body = body
        self.headers = _CaseInsensitiveHeaders(headers)
        self.retry_after = retry_after


class GatewayAuthError(GatewayError):
    """Raised on authentication/authorization failures (HTTP 401/403)."""


class GatewayRateLimitError(GatewayError):
    """Raised when rate limited or quota exhausted (HTTP 429)."""


class GatewayTimeoutError(GatewayError):
    """Raised when a request times out (transport timeout or HTTP 408/504)."""


def _parse_retry_after(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    text = value.strip()
    try:
        secs = float(text)
        return max(0.0, min(secs, _MAX_RETRY_AFTER_SECONDS))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(delta, _MAX_RETRY_AFTER_SECONDS))
    except (TypeError, ValueError):
        return None


def _compute_backoff(attempt: int, retry_after: Optional[float] = None) -> float:
    if retry_after is not None:
        return retry_after
    base = min(_MAX_BACKOFF_SECONDS, 0.5 * (2**attempt))
    return base * (0.75 + 0.25 * random.random())


def _build_url(base_url: str, path: str) -> str:
    clean_base = base_url.rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    if clean_base.endswith("/v1") and path.startswith("/admin/"):
        clean_base = clean_base[:-3]
    elif clean_base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    elif clean_base.endswith("/v1") and path == "/v1":
        path = ""
    return f"{clean_base}{path}"


def _merge_context_headers(
    extra_headers: Optional[Mapping[str, str]],
    *,
    agent: Optional[str] = None,
    context_profile: Optional[str] = None,
) -> Optional[dict[str, str]]:
    ctx_hdrs = context_headers(agent=agent, context_profile=context_profile)
    if not ctx_hdrs:
        return dict(extra_headers) if extra_headers is not None else None
    merged = dict(extra_headers) if extra_headers else {}
    merged.update(ctx_hdrs)
    return merged


def _build_effective_context_path(
    *,
    owner_id: Optional[str] = None,
    key_hash: Optional[str] = None,
    key_prefix: Optional[str] = None,
    user_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> str:
    params: dict[str, str] = {}
    if owner_id is not None:
        params["owner_id"] = owner_id
    if key_hash is not None:
        params["key_hash"] = key_hash
    if key_prefix is not None:
        params["key_prefix"] = key_prefix
    if user_id is not None:
        params["user_id"] = user_id
    if agent_id is not None:
        params["agent_id"] = agent_id
    if not params:
        return "/admin/context/effective"
    return f"/admin/context/effective?{urlencode(params)}"


def _parse_error_response(response: Any, body_bytes: bytes) -> GatewayError:
    headers = _CaseInsensitiveHeaders(response.headers)
    status = response.status_code
    body: Any = None
    text = body_bytes.decode("utf-8", errors="replace") if body_bytes else ""
    if text:
        try:
            body = json.loads(text)
        except ValueError:
            body = text

    code: Optional[str] = None
    message: Optional[str] = None
    request_id: Optional[str] = headers.get("x-request-id")

    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping):
            message = err.get("message") or message
            code = err.get("code") or err.get("type") or code
            request_id = request_id or err.get("request_id")
        elif isinstance(err, str):
            message = err
        if message is None:
            detail = body.get("detail")
            if isinstance(detail, str):
                message = detail
            elif isinstance(detail, Mapping):
                message = detail.get("message") or str(detail)
                code = code or detail.get("code")
            elif isinstance(body.get("message"), str):
                message = body["message"]
        code = code or body.get("code")
        request_id = request_id or body.get("request_id")
    elif isinstance(body, str) and body.strip():
        message = body.strip()

    if not message:
        message = f"Gateway request failed with HTTP {status}"

    retry_after = _parse_retry_after(headers.get("retry-after"))
    spend_basis = _parse_structured_header(headers.get("x-gateway-spend-basis"))
    if spend_basis is None and isinstance(body, Mapping):
        spend_basis = body.get("spend_basis")

    optimizer = _parse_structured_header(headers.get("x-gateway-optimizer"))
    if optimizer is None and isinstance(body, Mapping):
        optimizer = body.get("optimizer")

    reasoning_tokens = _extract_reasoning_tokens(body, headers)

    cls = GatewayError
    if status in (401, 403):
        cls = GatewayAuthError
    elif status == 429:
        cls = GatewayRateLimitError
    elif status in _TIMEOUT_STATUS_CODES:
        cls = GatewayTimeoutError

    return cls(
        message,
        status_code=status,
        code=str(code) if code is not None else None,
        request_id=request_id,
        spend_basis=spend_basis,
        optimizer=optimizer,
        reasoning_tokens=reasoning_tokens,
        body=body,
        headers=headers,
        retry_after=retry_after,
    )


class _SSELineAccumulator:
    """Incremental SSE parser converting text lines into decoded JSON payloads."""

    def __init__(self) -> None:
        self._data_lines: list[str] = []
        self.done: bool = False

    def feed_line(self, raw_line: str) -> list[dict[str, Any]]:
        if self.done:
            return []
        line = raw_line.rstrip("\r\n")
        if line == "":
            return self._flush()
        if line.startswith(":"):
            return []
        if line.startswith("data:"):
            payload = line[5:]
            if payload.startswith(" "):
                payload = payload[1:]
            if payload == "[DONE]":
                flushed = self._flush()
                self.done = True
                return flushed
            emitted: list[dict[str, Any]] = []
            # Handle streams that omit blank separator lines between JSON objects.
            if self._data_lines and payload.lstrip().startswith("{"):
                try:
                    json.loads("\n".join(self._data_lines))
                    emitted.extend(self._flush())
                except ValueError:
                    pass
            self._data_lines.append(payload)
            return emitted
        return []

    def finish(self) -> list[dict[str, Any]]:
        if self.done:
            return []
        return self._flush()

    def _flush(self) -> list[dict[str, Any]]:
        if not self._data_lines:
            return []
        joined = "\n".join(self._data_lines).strip()
        self._data_lines.clear()
        if not joined or joined == "[DONE]":
            if joined == "[DONE]":
                self.done = True
            return []
        try:
            obj = json.loads(joined)
        except ValueError:
            return []
        if isinstance(obj, dict):
            return [obj]
        return []


class ChatCompletionStream:
    """Synchronous SSE stream iterator and context manager."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self._headers = _CaseInsensitiveHeaders(response.headers)
        self._acc = _SSELineAccumulator()
        self._iter: Optional[Iterator[ChatCompletionChunk]] = None
        self._closed = False

    def _generate(self) -> Iterator[ChatCompletionChunk]:
        try:
            for line in self._response.iter_lines():
                for obj in self._acc.feed_line(line):
                    yield ChatCompletionChunk(obj, headers=self._headers)
                if self._acc.done:
                    return
            for obj in self._acc.finish():
                yield ChatCompletionChunk(obj, headers=self._headers)
        finally:
            self.close()

    def __iter__(self) -> Iterator[ChatCompletionChunk]:
        if self._iter is None:
            self._iter = self._generate()
        return self._iter

    def __next__(self) -> ChatCompletionChunk:
        return next(iter(self))

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._response.close()

    def __enter__(self) -> "ChatCompletionStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class AsyncChatCompletionStream:
    """Asynchronous SSE stream iterator and async context manager."""

    def __init__(self, response: Any) -> None:
        self._response = response
        self._headers = _CaseInsensitiveHeaders(response.headers)
        self._acc = _SSELineAccumulator()
        self._aiter: Optional[AsyncIterator[ChatCompletionChunk]] = None
        self._closed = False

    async def _generate(self) -> AsyncIterator[ChatCompletionChunk]:
        try:
            async for line in self._response.aiter_lines():
                for obj in self._acc.feed_line(line):
                    yield ChatCompletionChunk(obj, headers=self._headers)
                if self._acc.done:
                    return
            for obj in self._acc.finish():
                yield ChatCompletionChunk(obj, headers=self._headers)
        finally:
            await self.aclose()

    def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
        if self._aiter is None:
            self._aiter = self._generate()
        return self._aiter

    async def __anext__(self) -> ChatCompletionChunk:
        return await self.__aiter__().__anext__()

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            await self._response.aclose()

    async def __aenter__(self) -> "AsyncChatCompletionStream":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()


class _DeferredAsyncStream:
    """Returned by ``AsyncGateway.chat.completions.stream(...)`` for ``async for`` or ``async with``."""

    def __init__(self, opener: Any) -> None:
        self._opener = opener
        self._stream: Optional[AsyncChatCompletionStream] = None

    async def _ensure_open(self) -> AsyncChatCompletionStream:
        if self._stream is None:
            self._stream = await self._opener()
        return self._stream

    def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
        async def _gen() -> AsyncIterator[ChatCompletionChunk]:
            stream = await self._ensure_open()
            async with stream:
                async for chunk in stream:
                    yield chunk

        return _gen()

    async def __aenter__(self) -> AsyncChatCompletionStream:
        return await self._ensure_open()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._stream is not None:
            await self._stream.aclose()


class _BaseGateway:
    """Shared configuration and header/payload logic for sync and async clients."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        timeout: Union[float, Any] = 60.0,
        max_retries: int = 2,
        default_headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        resolved_base = base_url or _env("LLM_GATEWAY_BASE_URL", "DEZISS_BASE_URL")
        if not resolved_base:
            raise ValueError(
                "Gateway base_url is required; pass base_url=... or set LLM_GATEWAY_BASE_URL"
            )
        self.base_url = resolved_base.rstrip("/")
        self.api_key = api_key if api_key is not None else _env("LLM_GATEWAY_API_KEY", "DEZISS_API_KEY")
        self.timeout = timeout
        self.max_retries = max_retries
        self.default_headers = dict(default_headers) if default_headers else {}

    def _build_headers(self, extra_headers: Optional[Mapping[str, str]] = None) -> dict[str, str]:
        merged = _CaseInsensitiveHeaders()
        for k, v in self.default_headers.items():
            merged[k] = v
        # Active agent_run headers override defaults on every request inside an agent_run block.
        for k, v in run_headers().items():
            merged[k] = v
        if extra_headers:
            for k, v in extra_headers.items():
                merged[k] = v
        if self.api_key and "authorization" not in merged:
            merged["Authorization"] = f"Bearer {self.api_key}"
        return dict(merged)

    def _build_step_payload(
        self,
        name: str,
        *,
        kind: str = "tool",
        duration_ms: float = 0.0,
        status: str = "ok",
        run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        run = current_run()
        effective_run_id = run_id or (run.run_id if run else None)
        payload: dict[str, Any] = {
            "name": name,
            "kind": kind,
            "duration_ms": float(duration_ms),
            "status": status,
        }
        if effective_run_id is not None:
            payload["run_id"] = effective_run_id
        if run is not None:
            payload["agent"] = run.agent
            if run.parent_agent is not None:
                payload["parent_agent"] = run.parent_agent
            if run.session_id is not None:
                payload["session_id"] = run.session_id
        if metadata is not None:
            payload["metadata"] = metadata
        return payload

    def agent_run(
        self,
        agent: str,
        run_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ):
        """Forward to :func:`llm_gateway_sdk.core.agent_run`."""
        return _core_agent_run(agent, run_id=run_id, session_id=session_id)


class _CompletionsResource:
    def __init__(self, client: "Gateway") -> None:
        self._client = client

    def create(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        stream: bool = False,
        agent: Optional[str] = None,
        context_profile: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> Union[ChatResponse, ChatCompletionStream]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "stream": stream,
            **kwargs,
        }
        merged_headers = _merge_context_headers(
            extra_headers, agent=agent, context_profile=context_profile
        )
        if stream:
            return self._client._request_stream(
                "POST", "/v1/chat/completions", json_body=payload, extra_headers=merged_headers
            )
        data, resp_headers, req_headers = self._client._request_json(
            "POST", "/v1/chat/completions", json_body=payload, extra_headers=merged_headers
        )
        return ChatResponse(data, headers=resp_headers, request_headers=req_headers)

    def stream(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        agent: Optional[str] = None,
        context_profile: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> ChatCompletionStream:
        kwargs.pop("stream", None)
        result = self.create(
            model=model,
            messages=messages,
            stream=True,
            agent=agent,
            context_profile=context_profile,
            extra_headers=extra_headers,
            **kwargs,
        )
        assert isinstance(result, ChatCompletionStream)
        return result


class _ChatResource:
    def __init__(self, client: "Gateway") -> None:
        self.completions = _CompletionsResource(client)


class _EmbeddingsResource:
    def __init__(self, client: "Gateway") -> None:
        self._client = client

    def create(
        self,
        *,
        model: str,
        input: Union[str, Sequence[str], Sequence[int], Sequence[Sequence[int]]],
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> EmbeddingResponse:
        payload: dict[str, Any] = {"model": model, "input": input, **kwargs}
        data, resp_headers, _ = self._client._request_json(
            "POST", "/v1/embeddings", json_body=payload, extra_headers=extra_headers
        )
        return EmbeddingResponse(data, headers=resp_headers)


class _ModelsResource:
    def __init__(self, client: "Gateway") -> None:
        self._client = client

    def list(self, *, extra_headers: Optional[Mapping[str, str]] = None) -> ModelsListResponse:
        data, resp_headers, _ = self._client._request_json(
            "GET", "/v1/models", extra_headers=extra_headers
        )
        return ModelsListResponse(data, headers=resp_headers)


class _ContextResource:
    def __init__(self, client: "Gateway") -> None:
        self._client = client

    def effective(
        self,
        *,
        owner_id: Optional[str] = None,
        key_hash: Optional[str] = None,
        key_prefix: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        """Fetch resolved 5-tier context policy from ``GET /admin/context/effective``."""
        path = _build_effective_context_path(
            owner_id=owner_id,
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=user_id,
            agent_id=agent_id,
        )
        data, _, _ = self._client._request_json("GET", path, extra_headers=extra_headers)
        return data


class Gateway(_BaseGateway):
    """Synchronous HTTP client for LLM Secure Gateway."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        timeout: Union[float, Any] = 60.0,
        max_retries: int = 2,
        default_headers: Optional[Mapping[str, str]] = None,
        transport: Optional[Any] = None,
    ) -> None:
        httpx = _require_httpx()
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=max_retries,
            default_headers=default_headers,
        )
        self._httpx = httpx
        self._http = httpx.Client(timeout=timeout, transport=transport)
        self.chat = _ChatResource(self)
        self.embeddings = _EmbeddingsResource(self)
        self.models = _ModelsResource(self)
        self.context = _ContextResource(self)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "Gateway":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _send_with_retries(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        stream: bool = False,
    ) -> tuple[Any, dict[str, str]]:
        httpx = self._httpx
        url = _build_url(self.base_url, path)
        req_headers = self._build_headers(extra_headers)
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            try:
                request = self._http.build_request(
                    method, url, headers=req_headers, json=json_body
                )
                response = self._http.send(request, stream=stream)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(_compute_backoff(attempt))
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise GatewayTimeoutError(str(exc), body=None) from exc
                raise GatewayError(str(exc), body=None) from exc

            if response.status_code in _RETRYABLE_STATUS_CODES:
                body_bytes = response.read()
                response.close()
                err = _parse_error_response(response, body_bytes)
                if attempt < self.max_retries:
                    time.sleep(_compute_backoff(attempt, err.retry_after))
                    continue
                raise err

            if response.status_code >= 400:
                body_bytes = response.read()
                response.close()
                raise _parse_error_response(response, body_bytes)

            return response, req_headers

        assert last_exc is not None
        raise GatewayError(str(last_exc)) from last_exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> tuple[dict[str, Any], _CaseInsensitiveHeaders, dict[str, str]]:
        response, req_headers = self._send_with_retries(
            method, path, json_body=json_body, extra_headers=extra_headers, stream=False
        )
        try:
            body_bytes = response.read()
            resp_headers = _CaseInsensitiveHeaders(response.headers)
        finally:
            response.close()
        if not body_bytes:
            return {}, resp_headers, req_headers
        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except ValueError as exc:
            raise GatewayError(
                "Invalid JSON response from gateway",
                status_code=response.status_code,
                headers=resp_headers,
                body=body_bytes.decode("utf-8", errors="replace"),
            ) from exc
        if not isinstance(data, dict):
            data = {"data": data}
        return data, resp_headers, req_headers

    def _request_stream(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> ChatCompletionStream:
        response, _ = self._send_with_retries(
            method, path, json_body=json_body, extra_headers=extra_headers, stream=True
        )
        return ChatCompletionStream(response)

    def report_step(
        self,
        name: str,
        *,
        kind: str = "tool",
        duration_ms: float = 0.0,
        status: str = "ok",
        run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        raise_on_error: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Record an agent tool/workflow step at ``/v1/agents/steps``."""
        payload = self._build_step_payload(
            name,
            kind=kind,
            duration_ms=duration_ms,
            status=status,
            run_id=run_id,
            metadata=metadata,
        )
        try:
            data, _, _ = self._request_json(
                "POST", "/v1/agents/steps", json_body=payload, extra_headers=extra_headers
            )
            return data
        except (GatewayError, self._httpx.HTTPError):
            if raise_on_error:
                raise
            return None


class _AsyncCompletionsResource:
    def __init__(self, client: "AsyncGateway") -> None:
        self._client = client

    async def create(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        stream: bool = False,
        agent: Optional[str] = None,
        context_profile: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> Union[ChatResponse, AsyncChatCompletionStream]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "stream": stream,
            **kwargs,
        }
        merged_headers = _merge_context_headers(
            extra_headers, agent=agent, context_profile=context_profile
        )
        if stream:
            return await self._client._request_stream(
                "POST", "/v1/chat/completions", json_body=payload, extra_headers=merged_headers
            )
        data, resp_headers, req_headers = await self._client._request_json(
            "POST", "/v1/chat/completions", json_body=payload, extra_headers=merged_headers
        )
        return ChatResponse(data, headers=resp_headers, request_headers=req_headers)

    def stream(
        self,
        *,
        model: str,
        messages: Sequence[Mapping[str, Any]],
        agent: Optional[str] = None,
        context_profile: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> _DeferredAsyncStream:
        kwargs.pop("stream", None)

        async def _open() -> AsyncChatCompletionStream:
            res = await self.create(
                model=model,
                messages=messages,
                stream=True,
                agent=agent,
                context_profile=context_profile,
                extra_headers=extra_headers,
                **kwargs,
            )
            assert isinstance(res, AsyncChatCompletionStream)
            return res

        return _DeferredAsyncStream(_open)


class _AsyncChatResource:
    def __init__(self, client: "AsyncGateway") -> None:
        self.completions = _AsyncCompletionsResource(client)


class _AsyncEmbeddingsResource:
    def __init__(self, client: "AsyncGateway") -> None:
        self._client = client

    async def create(
        self,
        *,
        model: str,
        input: Union[str, Sequence[str], Sequence[int], Sequence[Sequence[int]]],
        extra_headers: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> EmbeddingResponse:
        payload: dict[str, Any] = {"model": model, "input": input, **kwargs}
        data, resp_headers, _ = await self._client._request_json(
            "POST", "/v1/embeddings", json_body=payload, extra_headers=extra_headers
        )
        return EmbeddingResponse(data, headers=resp_headers)


class _AsyncModelsResource:
    def __init__(self, client: "AsyncGateway") -> None:
        self._client = client

    async def list(self, *, extra_headers: Optional[Mapping[str, str]] = None) -> ModelsListResponse:
        data, resp_headers, _ = await self._client._request_json(
            "GET", "/v1/models", extra_headers=extra_headers
        )
        return ModelsListResponse(data, headers=resp_headers)


class _AsyncContextResource:
    def __init__(self, client: "AsyncGateway") -> None:
        self._client = client

    async def effective(
        self,
        *,
        owner_id: Optional[str] = None,
        key_hash: Optional[str] = None,
        key_prefix: Optional[str] = None,
        user_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        """Fetch resolved 5-tier context policy from ``GET /admin/context/effective``."""
        path = _build_effective_context_path(
            owner_id=owner_id,
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=user_id,
            agent_id=agent_id,
        )
        data, _, _ = await self._client._request_json("GET", path, extra_headers=extra_headers)
        return data


class AsyncGateway(_BaseGateway):
    """Asynchronous HTTP client for LLM Secure Gateway."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        timeout: Union[float, Any] = 60.0,
        max_retries: int = 2,
        default_headers: Optional[Mapping[str, str]] = None,
        transport: Optional[Any] = None,
    ) -> None:
        httpx = _require_httpx()
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=max_retries,
            default_headers=default_headers,
        )
        self._httpx = httpx
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)
        self.chat = _AsyncChatResource(self)
        self.embeddings = _AsyncEmbeddingsResource(self)
        self.models = _AsyncModelsResource(self)
        self.context = _AsyncContextResource(self)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncGateway":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def _send_with_retries(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        stream: bool = False,
    ) -> tuple[Any, dict[str, str]]:
        httpx = self._httpx
        url = _build_url(self.base_url, path)
        req_headers = self._build_headers(extra_headers)
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            try:
                request = self._http.build_request(
                    method, url, headers=req_headers, json=json_body
                )
                response = await self._http.send(request, stream=stream)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    await asyncio.sleep(_compute_backoff(attempt))
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise GatewayTimeoutError(str(exc), body=None) from exc
                raise GatewayError(str(exc), body=None) from exc

            if response.status_code in _RETRYABLE_STATUS_CODES:
                body_bytes = await response.aread()
                await response.aclose()
                err = _parse_error_response(response, body_bytes)
                if attempt < self.max_retries:
                    await asyncio.sleep(_compute_backoff(attempt, err.retry_after))
                    continue
                raise err

            if response.status_code >= 400:
                body_bytes = await response.aread()
                await response.aclose()
                raise _parse_error_response(response, body_bytes)

            return response, req_headers

        assert last_exc is not None
        raise GatewayError(str(last_exc)) from last_exc

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> tuple[dict[str, Any], _CaseInsensitiveHeaders, dict[str, str]]:
        response, req_headers = await self._send_with_retries(
            method, path, json_body=json_body, extra_headers=extra_headers, stream=False
        )
        try:
            body_bytes = await response.aread()
            resp_headers = _CaseInsensitiveHeaders(response.headers)
        finally:
            await response.aclose()
        if not body_bytes:
            return {}, resp_headers, req_headers
        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except ValueError as exc:
            raise GatewayError(
                "Invalid JSON response from gateway",
                status_code=response.status_code,
                headers=resp_headers,
                body=body_bytes.decode("utf-8", errors="replace"),
            ) from exc
        if not isinstance(data, dict):
            data = {"data": data}
        return data, resp_headers, req_headers

    async def _request_stream(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> AsyncChatCompletionStream:
        response, _ = await self._send_with_retries(
            method, path, json_body=json_body, extra_headers=extra_headers, stream=True
        )
        return AsyncChatCompletionStream(response)

    async def report_step(
        self,
        name: str,
        *,
        kind: str = "tool",
        duration_ms: float = 0.0,
        status: str = "ok",
        run_id: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
        extra_headers: Optional[Mapping[str, str]] = None,
        raise_on_error: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Record an agent tool/workflow step at ``/v1/agents/steps``."""
        payload = self._build_step_payload(
            name,
            kind=kind,
            duration_ms=duration_ms,
            status=status,
            run_id=run_id,
            metadata=metadata,
        )
        try:
            data, _, _ = await self._request_json(
                "POST", "/v1/agents/steps", json_body=payload, extra_headers=extra_headers
            )
            return data
        except (GatewayError, self._httpx.HTTPError):
            if raise_on_error:
                raise
            return None


__all__ = [
    "AsyncChatCompletionStream",
    "AsyncGateway",
    "ChatChoice",
    "ChatCompletionChunk",
    "ChatCompletionStream",
    "ChatMessage",
    "ChatResponse",
    "ChunkChoice",
    "DeltaMessage",
    "EmbeddingData",
    "EmbeddingResponse",
    "Gateway",
    "GatewayAuthError",
    "GatewayError",
    "GatewayRateLimitError",
    "GatewayTimeoutError",
    "ModelObject",
    "ModelsListResponse",
    "UsageStats",
]
