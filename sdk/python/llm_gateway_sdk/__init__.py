"""LLM Secure Gateway official Python SDK.

Provides both:
1. Full sync/async HTTP clients (:class:`Gateway`, :class:`AsyncGateway`) with
   automatic ``agent_run`` header injection, retries, streaming SSE, and typed
   gateway exceptions (requires ``httpx``, installable via ``llm-gateway-sdk[http]``).
2. Zero-dependency agent-intelligence helpers (:class:`GatewayRun`,
   :func:`agent_run`, :func:`run_headers`, :func:`current_run`, etc.) for
   OpenAI, Anthropic, LangChain, or raw HTTP clients.

Renamed from ``deziss-sdk``: ``DezissRun`` and the ``deziss_gateway``
compatibility namespace remain available.
"""
from .core import (
    DezissRun,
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
    "DezissRun",  # deprecated alias for GatewayRun, scheduled for removal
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
