"""LLM Secure Gateway agent-intelligence SDK.

Adds run/agent attribution headers (``x-llm-gateway-run-id``,
``x-llm-gateway-agent``, ``x-llm-gateway-parent-agent``,
``x-llm-gateway-session-id``) to any HTTP call, so the gateway stitches
individual LLM calls into agent runs with steps, handoffs, latency and cost
(Agent Intelligence in the UI).

Works with plain ``requests``/``httpx``, the OpenAI SDK, LangChain, or anything
else that lets you pass extra headers. Zero required dependencies.

    from llm_gateway_sdk import agent_run

    with agent_run("research", session_id="chat-42") as run:
        client.chat.completions.create(..., extra_headers=run.headers)
        run.handoff("writer")
        client.chat.completions.create(..., extra_headers=run.headers)

Renamed from ``deziss-sdk``: ``DezissRun`` remains as a deprecated alias and the
legacy ``DEZISS_RUN_ID`` / ``DEZISS_SESSION_ID`` environment variables are still
read as fallbacks.
"""
from .core import (
    DezissRun,
    GatewayRun,
    agent_run,
    current_run,
    new_run_id,
    run_headers,
    set_default_base_url,
)

# Deprecated alias (pre-rename name), re-exported for existing user code.
__all__ = [
    "GatewayRun",
    "DezissRun",  # deprecated alias for GatewayRun, scheduled for removal
    "agent_run",
    "current_run",
    "new_run_id",
    "run_headers",
    "set_default_base_url",
]
__version__ = "0.1.0"
