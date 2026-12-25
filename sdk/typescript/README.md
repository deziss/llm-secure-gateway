# `@deziss/gateway`

Official zero-dependency TypeScript SDK for **LLM Secure Gateway**. Works in Node.js (20+), Deno, Bun, Cloudflare Workers, and browsers, with dedicated Node `AsyncLocalStorage` helpers for automatic agent run attribution.

## Install

```bash
npm install @deziss/gateway
```

> Zero runtime dependencies. Uses native `fetch`, `ReadableStream`, `TextDecoder`, and `AbortSignal.timeout`.

## Quick start

```ts
import { Gateway } from "@deziss/gateway";

const gw = new Gateway({
  baseUrl: "http://localhost:6130",
  apiKey: process.env.GATEWAY_API_KEY,
});

const completion = await gw.chat.completions.create({
  model: "llama-3.1-8b",
  messages: [{ role: "user", content: "Summarize Q3 latency metrics." }],
});

console.log(completion.choices[0]?.message.content);
```

## Streaming (SSE)

Pass `stream: true` to receive an `AsyncIterable<ChatCompletionChunk>`:

```ts
const stream = await gw.chat.completions.create({
  model: "llama-3.1-8b",
  messages: [{ role: "user", content: "Stream a haiku about gateways." }],
  stream: true,
});

for await (const chunk of stream) {
  process.stdout.write(chunk.choices[0]?.delta.content ?? "");
}
```

## Embeddings & models

```ts
const embeddings = await gw.embeddings.create({
  model: "text-embedding-3-small",
  input: ["semantic cache key", "prefix routing"],
});

const models = await gw.models.list();
console.log(models.data.map((m) => m.id));
```

## Node.js agent run attribution (`AsyncLocalStorage`)

Import from `@deziss/gateway/node` to propagate `x-llm-gateway-run-id`, `x-llm-gateway-agent`, `x-llm-gateway-parent-agent`, and `x-llm-gateway-session-id` across nested async calls without threading headers manually:

```ts
import { Gateway, withAgentRun, currentRun } from "@deziss/gateway/node";

const gw = new Gateway({
  baseUrl: "http://localhost:6130",
  apiKey: process.env.GATEWAY_API_KEY,
});

await withAgentRun({ agent: "researcher", sessionId: "chat-42" }, async (run) => {
  const draft = await gw.chat.completions.create({
    model: "llama-3.1-8b",
    messages: [{ role: "user", content: "Find key risks." }],
  });

  // Nested sub-agent inherits sessionId and sets parentAgent="researcher"
  await withAgentRun("writer", async () => {
    console.log(currentRun()); // { runId, agent: "writer", parentAgent: "researcher", sessionId: "chat-42" }
    await gw.chat.completions.create({
      model: "llama-3.1-8b",
      messages: [
        { role: "user", content: `Polish: ${draft.choices[0]?.message.content}` },
      ],
    });
  });

  // Explicitly report a non-LLM tool or MCP step
  await gw.reportStep({
    kind: "tool",
    tool: "web_search",
    status: "ok",
    dur_ms: 42.5,
  }, run);
});
```

Browser and edge bundles importing from `@deziss/gateway` never pull in `node:async_hooks`.

## Retries & typed errors

The client automatically retries `429`, `502`, `503`, `529`, and transient network errors with jittered exponential backoff, honoring the `Retry-After` response header and `AbortSignal.timeout`.

```ts
import {
  Gateway,
  GatewayAuthError,
  GatewayError,
  GatewayRateLimitError,
  GatewayTimeoutError,
} from "@deziss/gateway";

const gw = new Gateway({
  baseUrl: "http://localhost:6130",
  apiKey: "sk-...",
  timeoutMs: 30_000,
  maxRetries: 3,
});

try {
  await gw.chat.completions.create({ model: "gpt-4o", messages: [{ role: "user", content: "hi" }] });
} catch (err) {
  if (err instanceof GatewayRateLimitError) {
    console.error("Rate limited, retry after:", err.retryAfterSeconds, "requestId:", err.requestId);
  } else if (err instanceof GatewayAuthError) {
    console.error("Auth failed:", err.status, err.code);
  } else if (err instanceof GatewayTimeoutError) {
    console.error("Timed out:", err.message);
  } else if (err instanceof GatewayError) {
    console.error("Gateway error:", err.status, err.spendBasis, err.optimizer, err.reasoningTokens);
  }
}
```

## Drop-in compatibility: OpenAI & Anthropic JS/TS SDKs

LLM Secure Gateway is wire-compatible with both the official OpenAI and Anthropic TypeScript SDKs. You can use `gw.runHeaders(...)` to pass agent attribution headers through either client:

### OpenAI JS/TS SDK

```ts
import OpenAI from "openai";
import { withAgentRun } from "@deziss/gateway/node";
import { Gateway } from "@deziss/gateway";

const gw = new Gateway();
const openai = new OpenAI({
  baseURL: "http://localhost:6130/v1",
  apiKey: process.env.GATEWAY_API_KEY,
});

await withAgentRun({ agent: "planner", sessionId: "sess-1" }, async (run) => {
  const res = await openai.chat.completions.create(
    {
      model: "gpt-4o-mini",
      messages: [{ role: "user", content: "Plan the deployment." }],
    },
    { headers: gw.runHeaders(run) },
  );
  console.log(res.choices[0]?.message.content);
});
```

### Anthropic JS/TS SDK

```ts
import Anthropic from "@anthropic-ai/sdk";
import { withAgentRun } from "@deziss/gateway/node";
import { Gateway } from "@deziss/gateway";

const gw = new Gateway();
const anthropic = new Anthropic({
  baseURL: "http://localhost:6130",
  apiKey: process.env.GATEWAY_API_KEY,
});

await withAgentRun({ agent: "reviewer", sessionId: "sess-1" }, async (run) => {
  const msg = await anthropic.messages.create(
    {
      model: "claude-3-5-sonnet-latest",
      max_tokens: 1024,
      messages: [{ role: "user", content: "Review this diff." }],
    },
    { headers: gw.runHeaders(run) },
  );
  console.log(msg.content);
});
```
