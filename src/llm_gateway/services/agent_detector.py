"""Developer and Coding Agent Detection.

Identifies caller tools (Claude Code, Codex, Gemini CLI, Antigravity, Copilot,
ChatGPT, OpenCode, OpenClaw, Cursor, Cline, Aider, Continue, OpenAI SDKs) from
request headers, for telemetry and per-client output profiles
(``services/client_profiles``). ``x-llm-gateway-client`` names the client
explicitly and wins over detection.
"""

import re
from typing import Optional, Tuple

_AGENT_PATTERNS = [
    ("claude-code", re.compile(r"(?:claude-code|claude-cli|@anthropic-ai/claude-code)(?:/v?([0-9.]+))?", re.I)),
    ("codex", re.compile(r"(?:codex_cli_rs|codex[-_ ]?cli|codex_exec|openai[-_]codex|\bcodex)(?:/v?([0-9.]+))?", re.I)),
    ("antigravity", re.compile(r"antigravity(?:/v?([0-9.]+))?", re.I)),
    ("gemini-cli", re.compile(r"(?:gemini[-_ ]?cli|GeminiCLI)(?:/v?([0-9.]+))?", re.I)),
    ("openclaw", re.compile(r"open-?claw(?:/v?([0-9.]+))?", re.I)),
    ("cursor", re.compile(r"cursor(?:/v?([0-9.]+))?", re.I)),
    ("cline", re.compile(r"(?:roo-)?cline(?:/v?([0-9.]+))?", re.I)),
    ("aider", re.compile(r"aider(?:/v?([0-9.]+))?", re.I)),
    ("copilot", re.compile(r"(?:github-?copilot|copilot)(?:/v?([0-9.]+))?", re.I)),
    ("continue", re.compile(r"continue(?:/v?([0-9.]+))?", re.I)),
    ("opencode", re.compile(r"(?:opencode|open-code)(?:/v?([0-9.]+))?", re.I)),
    ("chatgpt", re.compile(r"chatgpt(?:/v?([0-9.]+))?", re.I)),
    ("langchain", re.compile(r"langchain(?:/v?([0-9.]+))?", re.I)),
    ("llamaindex", re.compile(r"llama-?index(?:/v?([0-9.]+))?", re.I)),
    # Generic OpenAI SDKs last: other tools embed them in their own User-Agent.
    ("openai-sdk", re.compile(r"OpenAI/(?:Python|JS|Node|Go|Java|\.NET)(?:[ /]v?([0-9.]+))?", re.I)),
]

EXPLICIT_HEADER = "x-llm-gateway-client"


def detect_client(headers) -> Tuple[str, str]:
    """Client agent for a request: the explicit header, else detection."""
    explicit = (headers.get(EXPLICIT_HEADER) or "").strip().lower()
    if explicit:
        name, _, version = explicit.partition("/")
        return name[:40], (version or "unknown")[:40]
    return detect_coding_agent(
        headers.get("user-agent"),
        headers.get("x-client-name") or headers.get("x-source"),
    )


def detect_coding_agent(user_agent: Optional[str] = None, client_header: Optional[str] = None) -> Tuple[str, str]:
    """Detect client agent name and version from headers.

    Returns:
        (agent_name: str, agent_version: str)
    """
    candidates = [client_header, user_agent]
    for text in candidates:
        if not text:
            continue
        for name, pattern in _AGENT_PATTERNS:
            match = pattern.search(text)
            if match:
                version = match.group(1) if match.lastindex and match.group(1) else "unknown"
                return name, version

    return "generic", "unknown"
