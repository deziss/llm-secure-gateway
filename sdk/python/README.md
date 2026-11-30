# llm-gateway-sdk

Thin Python SDK for **LLM Secure Gateway agent intelligence**. It adds four
headers to your LLM calls; the gateway uses them to stitch individual requests
into **runs** — with per-step latency, tokens, cost, and agent handoffs —
visible in *Observability → Agent Intelligence*.

| Header | Meaning |
| --- | --- |
| `x-llm-gateway-run-id` | stable id for one agent workflow |
| `x-llm-gateway-agent` | which agent is making this call |
| `x-llm-gateway-parent-agent` | previous agent, when a handoff happened |
| `x-llm-gateway-session-id` | end-user session tying multiple runs together |

No dependencies. Works with any HTTP client.

## Quick start (OpenAI SDK against an LLM Secure Gateway)

```python
from openai import OpenAI
from llm_gateway_sdk import agent_run

client = OpenAI(base_url="http://gateway:6130/v1", api_key="sk-...")

with agent_run("researcher", session_id="chat-42") as run:
    r1 = client.chat.completions.create(
        model="llama-3.1-8b",
        messages=[{"role": "user", "content": "summarise ACME's Q3"}],
        extra_headers=run.headers,
    )

    run.handoff("writer")           # recorded as a handoff edge on the same run
    r2 = client.chat.completions.create(
        model="llama-3.1-8b",
        messages=[{"role": "user", "content": "write the email"}],
        extra_headers=run.headers,
    )
```

Both calls appear as steps 1-2 of one run, with the `researcher → writer`
handoff, in the Agent Intelligence tab.

## Plain requests / httpx

```python
import requests
from llm_gateway_sdk import agent_run, run_headers

with agent_run("coder"):
    requests.post("http://gateway:6130/v1/chat/completions",
                  headers=run_headers({"Authorization": "Bearer sk-..."}),
                  json={...})
```

## Sub-agents and nested code

```python
from llm_gateway_sdk import current_run

def call_llm(payload):
    # Deep inside any helper, the active run is available:
    return client.chat.completions.create(extra_headers=current_run().headers, ...)
```

`run.child("agent-name")` spawns a *separate* run linked by session and parent
agent — use it when a sub-agent has its own independent lifecycle.

## Process boundaries

Orchestrators can propagate a run across processes via environment variables:
`LLM_GATEWAY_RUN_ID` and `LLM_GATEWAY_SESSION_ID` are picked up automatically
by `agent_run()` (the legacy `DEZISS_RUN_ID` / `DEZISS_SESSION_ID` names still
work as a fallback; the new names win).

## Install

```bash
pip install ./sdk/python         # from the LLM Secure Gateway repo
```

## Renamed from `deziss-sdk`

The package, its headers and its environment variables were renamed to match
the project's `X-Gateway-*` / `llm_gateway` convention. Nothing was published
to PyPI under the old name, so install from this repo.

```python
# before
from deziss import DezissRun, agent_run
# after
from llm_gateway_sdk import GatewayRun, agent_run   # DezissRun still importable (deprecated)
```

| Before | After |
| --- | --- |
| `DEZISS_RUN_ID` | `LLM_GATEWAY_RUN_ID` (legacy name still read) |
| `DEZISS_SESSION_ID` | `LLM_GATEWAY_SESSION_ID` (legacy name still read) |
| `DEZISS_BASE_URL` | `LLM_GATEWAY_BASE_URL` |
| `x-deziss-run-id` | `x-llm-gateway-run-id` |
| `x-deziss-agent` | `x-llm-gateway-agent` |
| `x-deziss-parent-agent` | `x-llm-gateway-parent-agent` |
| `x-deziss-session-id` | `x-llm-gateway-session-id` |

The gateway reads the new headers; upgrade your SDK and any hand-rolled header
code together.
