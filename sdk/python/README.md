# llm-gateway-sdk

Official Python SDK for **LLM Secure Gateway** — providing both:

1. **Full sync & async gateway clients** (`Gateway` / `AsyncGateway`, also
   importable from the `deziss_gateway` compatibility namespace) with
   automatic `agent_run` header injection, SSE streaming, capped exponential
   backoff retries with `Retry-After` support, gateway response metadata
   (`spend_basis`, `optimizer`, `compaction`, `run_id`), and typed exceptions.
2. **Zero-dependency agent-intelligence helpers** (`agent_run`, `GatewayRun`,
   `run_headers`, `current_run`) that work with the **OpenAI SDK**, **Anthropic
   SDK**, `requests`, `httpx`, or LangChain.

## Install

```bash
pip install "./sdk/python[http]"     # includes httpx for Gateway / AsyncGateway
pip install ./sdk/python            # zero-dependency helpers only (agent_run / run_headers)
pip install "./sdk/python[openai]"  # optional OpenAI SDK extra
```

## Official SDK (`Gateway` / `AsyncGateway`)

`Gateway` and `AsyncGateway` read `LLM_GATEWAY_BASE_URL` and
`LLM_GATEWAY_API_KEY` automatically when `base_url` / `api_key` are omitted.
You can import from either `llm_gateway_sdk` or `deziss_gateway`:

```python
from deziss_gateway import Gateway  # or: from llm_gateway_sdk import Gateway

client = Gateway(
    base_url="http://gateway:6130",
    api_key="sk-...",
    max_retries=2,
)

with client.agent_run("researcher", session_id="chat-42") as run:
    resp = client.chat.completions.create(
        model="llama-3.1-8b",
        messages=[{"role": "user", "content": "Summarise ACME's Q3"}],
    )
    print(resp.choices[0].message.content)
    print(resp.usage.prompt_tokens, resp.spend_basis, resp.run_id)

    # Record a tool step in Agent Intelligence (/v1/agents/steps)
    client.report_step("search_kb", kind="tool", duration_ms=42.5, status="ok")

    run.handoff("writer")
    stream = client.chat.completions.create(
        model="llama-3.1-8b",
        messages=[{"role": "user", "content": "Write the summary email"}],
        stream=True,
    )
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            print(chunk.choices[0].delta.content, end="")
```

### Embeddings & Models

```python
emb = client.embeddings.create(model="text-embedding-3-small", input=["hello"])
models = client.models.list()
```

### Async client (`AsyncGateway`)

```python
import asyncio
from llm_gateway_sdk import AsyncGateway

async def main():
    async with AsyncGateway(base_url="http://gateway:6130", api_key="sk-...") as client:
        with client.agent_run("planner", session_id="chat-42"):
            resp = await client.chat.completions.create(
                model="llama-3.1-8b",
                messages=[{"role": "user", "content": "Plan the rollout"}],
            )
            print(resp["choices"][0]["message"]["content"])

            async for chunk in await client.chat.completions.create(
                model="llama-3.1-8b",
                messages=[{"role": "user", "content": "Stream steps"}],
                stream=True,
            ):
                if chunk.choices and chunk.choices[0].delta.content:
                    print(chunk.choices[0].delta.content, end="")

            # Or use the convenience stream() helper directly:
            async for chunk in client.chat.completions.stream(
                model="llama-3.1-8b",
                messages=[{"role": "user", "content": "Stream again"}],
            ):
                ...

asyncio.run(main())
```

### Typed exceptions & retries

Requests automatically retry on `429`, `502`, `503`, `529`, and `httpx.TransportError`
(before streaming begins) using capped exponential backoff with jitter and
`Retry-After` header support. Failures raise typed exceptions:

- `GatewayAuthError` (`401`, `403`)
- `GatewayRateLimitError` (`429`)
- `GatewayTimeoutError` (`408`, `504`, or transport timeouts)
- `GatewayError` (base class exposing `status_code`, `code`, `request_id`,
  `spend_basis`, `optimizer`, `reasoning_tokens`, and `body`)

## Drop-in OpenAI SDK parity

Point the official `openai` client at `<gateway>/v1` and pass `run.headers`:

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

## Drop-in Anthropic SDK parity

LLM Secure Gateway natively exposes `/v1/messages`, so the official `anthropic`
client works out of the box (note Anthropic appends `/v1/messages` to `base_url`,
so omit `/v1`):

```python
from anthropic import Anthropic
from llm_gateway_sdk import agent_run

client = Anthropic(base_url="http://gateway:6130", api_key="sk-...")

with agent_run("coder", session_id="chat-42") as run:
    msg = client.messages.create(
        model="claude-sonnet-4-20250514",
        max_tokens=1024,
        messages=[{"role": "user", "content": "Review this diff"}],
        extra_headers=run.headers,
    )
```

## Agent Intelligence Headers

| Header | Meaning |
| --- | --- |
| `x-llm-gateway-run-id` | stable id for one agent workflow |
| `x-llm-gateway-agent` | which agent is making this call |
| `x-llm-gateway-parent-agent` | previous agent, when a handoff happened |
| `x-llm-gateway-session-id` | end-user session tying multiple runs together |

Both `Gateway`/`AsyncGateway` (automatically) and `agent_run`/`run_headers`
(for OpenAI, Anthropic, `requests`, `httpx`) inject these headers so individual
requests stitch into runs with per-step latency, tokens, cost, and handoffs in
*Observability → Agent Intelligence*.

## Plain requests / httpx

```python
import requests
from llm_gateway_sdk import agent_run, run_headers

with agent_run("coder"):
    requests.post(
        "http://gateway:6130/v1/chat/completions",
        headers=run_headers({"Authorization": "Bearer sk-..."}),
        json={"model": "llama-3.1-8b", "messages": [{"role": "user", "content": "hi"}]},
    )
```

## Sub-agents and nested code

```python
from llm_gateway_sdk import current_run

def call_llm(client):
    return client.chat.completions.create(extra_headers=current_run().headers, ...)
```

`run.child("agent-name")` spawns a *separate* run linked by session and parent
agent — use it when a sub-agent has its own independent lifecycle.

## Process boundaries

Orchestrators can propagate a run across processes via environment variables:
`LLM_GATEWAY_RUN_ID`, `LLM_GATEWAY_SESSION_ID`, `LLM_GATEWAY_BASE_URL`, and
`LLM_GATEWAY_API_KEY` are picked up automatically (legacy `DEZISS_RUN_ID`,
`DEZISS_SESSION_ID`, and `DEZISS_BASE_URL` remain supported as fallbacks).

## Compatibility (`deziss_gateway` / `deziss-sdk`)

Both `llm_gateway_sdk` and `deziss_gateway` export the exact same API (`Gateway`,
`AsyncGateway`, `GatewayRun`, `DezissRun`, `agent_run`, `run_headers`,
`current_run`, `new_run_id`, `set_default_base_url`, and typed exceptions).
