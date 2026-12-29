"""Compatibility namespace for ``llm_gateway_sdk`` (``deziss_gateway``).

Allows callers to import the official gateway client and agent-intelligence
helpers from either ``llm_gateway_sdk`` or ``deziss_gateway``.
"""
from llm_gateway_sdk import (
    DezissRun,
    GatewayRun,
    __version__,
    agent_run,
    context_headers,
    current_run,
    new_run_id,
    run_headers,
    set_default_base_url,
)

__all__ = [
    "GatewayRun",
    "DezissRun",
    "agent_run",
    "context_headers",
    "current_run",
    "new_run_id",
    "run_headers",
    "set_default_base_url",
]

try:
    from llm_gateway_sdk import (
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
except ImportError:  # pragma: no cover
    pass
