"""LLM Secure Gateway official Python SDK.

Provides both:
1. Full sync/async HTTP clients (:class:`Gateway`, :class:`AsyncGateway`) with
   automatic ``agent_run`` header injection, retries, streaming SSE, and typed
   gateway exceptions (requires ``httpx``, installable via ``llm-gateway-sdk[http]``).
2. Zero-dependency agent-intelligence helpers (:class:`GatewayRun`,
   :func:`agent_run`, :func:`run_headers`, :func:`current_run`, etc.) for
   OpenAI, Anthropic, LangChain, or raw HTTP clients.

"""
from .core import (
    GatewayRun,
    agent_run,
    context_headers,
    current_run,
    new_run_id,
    run_headers,
    set_default_base_url,
)

__all__ = [
    "GatewayRun",
    "agent_run",
    "context_headers",
    "current_run",
    "new_run_id",
    "run_headers",
    "set_default_base_url",
]

try:
    from .client import (
        AsyncGateway,
        ChatCompletionChunk,
        ChatResponse,
        EmbeddingResponse,
        Gateway,
        GatewayAuthError,
        GatewayError,
        GatewayRateLimitError,
        GatewayTimeoutError,
        ModelsListResponse,
        UsageStats,
    )

    __all__.extend(
        [
            "Gateway",
            "AsyncGateway",
            "GatewayError",
            "GatewayAuthError",
            "GatewayRateLimitError",
            "GatewayTimeoutError",
            "ChatCompletionChunk",
            "ChatResponse",
            "EmbeddingResponse",
            "ModelsListResponse",
            "UsageStats",
        ]
    )
except ImportError:  # pragma: no cover - client.py only imports stdlib at top level
    pass

__version__ = "0.2.0"
