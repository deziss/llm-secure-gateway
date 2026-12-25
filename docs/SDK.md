# Official AI Gateway SDKs (Python & TypeScript)

LLM Secure Gateway ships first-party **Python** and **TypeScript** SDKs while
keeping standard **OpenAI SDK** and **Anthropic SDK** drop-in compatibility
first-class. You never have to rewrite your codebase to use the gateway.

---

## Option A — Drop-In OpenAI / Anthropic SDKs (Zero Rewrite)

Change only `base_url` and `api_key`:

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://gateway.example.com/v1",
    api_key="sk-gateway-...",
)
resp = client.chat.completions.create(
    model="qwen3.8-flash-next",  # or "auto" with Model Optimizer enabled
    messages=[{"role": "user", "content": "Hello"}],
)
```

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="https://gateway.example.com",
    api_key="sk-gateway-...",
)
```

---

## Option B — Official Python SDK (`llm-gateway-sdk` `0.2.0` / `deziss_gateway`)

Source: [`sdk/python/`](../sdk/python/README.md) (`pyproject.toml`: `name = "llm-gateway-sdk"`,
`version = "0.2.0"`, exposing both `llm_gateway_sdk` and `deziss_gateway` namespaces)

```bash
pip install -e "./sdk/python[http]"
```

```python
from llm_gateway_sdk import Gateway  # or: from deziss_gateway import Gateway

client = Gateway(
    base_url="https://gateway.example.com",
    api_key="YOUR_GATEWAY_KEY",
    timeout=60.0,
    max_retries=2,
)

with client.agent_run("planner", session_id="ticket-42") as run:
    response = client.chat.completions.create(
        model="local-qwen",
        messages=[{"role": "user", "content": "Summarize recent deploys"}],
    )
    print(response.choices[0].message.content)
    print("Optimizer:", response.optimizer)
    print("Spend basis:", response.spend_basis)

    # Stream responses (SSE)
    for chunk in client.chat.completions.create(
        model="local-qwen",
        messages=[{"role": "user", "content": "Stream a haiku"}],
        stream=True,
    ):
        delta = chunk.choices[0].delta.content if chunk.choices else None
        if delta:
            print(delta, end="", flush=True)

    # Optional child span reported into the Agent Execution Waterfall (uses active agent_run)
    client.report_step("vector_db_lookup", kind="db", duration_ms=14.2)
```

Supports `AsyncGateway`, `client.embeddings.create(...)`, `client.models.list()`,
automatic exponential-backoff retries (`Retry-After` aware on `429`/`502`/`503`/`529`),
and typed exceptions (`GatewayAuthError`, `GatewayRateLimitError`,
`GatewayTimeoutError`, `GatewayError`).

---

## Option C — Official TypeScript SDK (`@deziss/gateway` `0.1.0`)

Source: [`sdk/typescript/`](../sdk/typescript/README.md) (`package.json`: `"name": "@deziss/gateway"`,
`"version": "0.1.0"`, zero runtime dependencies, Node `>=20.0.0`, Edge, and browser compatible)

```ts
import { Gateway } from "@deziss/gateway";
import { withAgentRun } from "@deziss/gateway/node";

const client = new Gateway({
  baseUrl: "https://gateway.example.com",
  apiKey: process.env.GATEWAY_API_KEY!,
  timeoutMs: 60_000,
  maxRetries: 2,
});

await withAgentRun({ agent: "coder", sessionId: "ticket-42" }, async () => {
  const res = await client.chat.completions.create({
    model: "auto",
    messages: [{ role: "user", content: "Hello" }],
  });
  console.log(res.choices[0]?.message?.content);

  await client.reportStep({
    tool: "postgres_query",
    kind: "db",
    dur_ms: 8.5,
    status: "ok",
  });
});
```

---

## Running SDK Tests Locally

```bash
# Python SDK (15 tests)
docker run --rm --entrypoint python -v "$PWD:/work:ro" -w /work \
  -e PYTHONPATH=/work/sdk/python \
  llm-secure-gateway-gateway:latest -m pytest sdk/python/tests/test_gateway_client.py -v

# TypeScript SDK (6 tests on Node 24)
docker run --rm -v "$PWD/sdk/typescript:/sdk:ro" -w /sdk node:24-alpine \
  node --test tests/client.test.ts
```
