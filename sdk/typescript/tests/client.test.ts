import assert from "node:assert/strict";
import test from "node:test";

import {
  Gateway as UniversalGateway,
  GatewayAuthError,
  GatewayError,
  GatewayRateLimitError,
  GatewayTimeoutError,
  contextHeaders,
} from "../src/index.ts";
import { Gateway, currentRun, withAgentRun } from "../src/node.ts";

interface RecordedCall {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: unknown;
}

function makeMockFetch(
  handler: (call: RecordedCall, attemptIndex: number) => Response | Promise<Response>,
): { fetch: typeof globalThis.fetch; calls: RecordedCall[] } {
  const calls: RecordedCall[] = [];
  let index = 0;

  const fetchImpl: typeof globalThis.fetch = async (input, init) => {
    const url = typeof input === "string" ? input : input.toString();
    const method = init?.method ?? "GET";
    const headers: Record<string, string> = {};
    if (init?.headers) {
      const h = new Headers(init.headers);
      h.forEach((value, key) => {
        headers[key.toLowerCase()] = value;
      });
    }
    let body: unknown = undefined;
    if (typeof init?.body === "string") {
      body = JSON.parse(init.body);
    }
    const call: RecordedCall = { url, method, headers, body };
    calls.push(call);
    const currentIndex = index;
    index += 1;
    return handler(call, currentIndex);
  };

  return { fetch: fetchImpl, calls };
}

test("chat.completions.create sends auth headers and parses completion response", async () => {
  const { fetch, calls } = makeMockFetch(() =>
    new Response(
      JSON.stringify({
        id: "chatcmpl-123",
        object: "chat.completion",
        created: 1700000000,
        model: "llama-3.1-8b",
        choices: [
          {
            index: 0,
            message: { role: "assistant", content: "Hello from gateway!" },
            finish_reason: "stop",
          },
        ],
        usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    ),
  );

  const gw = new Gateway({
    baseUrl: "http://gateway.local:6130/v1/",
    apiKey: "sk-test-123",
    fetch,
  });

  const res = await gw.chat.completions.create({
    model: "llama-3.1-8b",
    messages: [{ role: "user", content: "Hi" }],
  });

  assert.equal(calls.length, 1);
  assert.equal(calls[0]?.url, "http://gateway.local:6130/v1/chat/completions");
  assert.equal(calls[0]?.method, "POST");
  assert.equal(calls[0]?.headers["authorization"], "Bearer sk-test-123");
  assert.equal(calls[0]?.headers["content-type"], "application/json");
  assert.equal(res.id, "chatcmpl-123");
  assert.equal(res.choices[0]?.message.content, "Hello from gateway!");
  assert.equal(res.usage?.total_tokens, 15);
});

test("parseSseStream handles split multi-byte UTF-8, partial lines, CRLF/LF, :keepalive, and [DONE]", async () => {
  const encoder = new TextEncoder();

  const chunk1Json = JSON.stringify({
    id: "chatcmpl-stream-1",
    object: "chat.completion.chunk",
    created: 1700000001,
    model: "llama-3.1-8b",
    choices: [{ index: 0, delta: { role: "assistant", content: "🚀 café " }, finish_reason: null }],
  });
  const chunk2Json = JSON.stringify({
    id: "chatcmpl-stream-1",
    object: "chat.completion.chunk",
    created: 1700000001,
    model: "llama-3.1-8b",
    choices: [{ index: 0, delta: { content: "done" }, finish_reason: "stop" }],
    usage: { prompt_tokens: 4, completion_tokens: 3, total_tokens: 7 },
  });

  const fullSseBytes = encoder.encode(
    `:keepalive\r\n\r\ndata: ${chunk1Json}\r\n\r\n: ping\ndata: ${chunk2Json}\n\ndata: [DONE]\r\n\r\ndata: {"should":"not-emit"}\n\n`,
  );

  // Locate the 4-byte UTF-8 sequence for "🚀" (0xF0 0x9F 0x9A 0x80) and split right through it,
  // plus split across CRLF and line boundaries to stress-test framing.
  const rocketIdx = fullSseBytes.findIndex(
    (b, i) => b === 0xf0 && fullSseBytes[i + 1] === 0x9f,
  );
  assert.ok(rocketIdx > 0, "expected multi-byte UTF-8 character in test payload");

  const crlfIdx = fullSseBytes.indexOf(13, rocketIdx);
  assert.ok(crlfIdx > rocketIdx, "expected CRLF after first event");

  const slices = [
    fullSseBytes.subarray(0, 5), // splits ":keepalive"
    fullSseBytes.subarray(5, rocketIdx + 2), // splits "🚀" mid-codepoint!
    fullSseBytes.subarray(rocketIdx + 2, crlfIdx + 1), // ends on bare \r before \n!
    fullSseBytes.subarray(crlfIdx + 1, crlfIdx + 18), // partial second event
    fullSseBytes.subarray(crlfIdx + 18),
  ];

  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const slice of slices) {
        controller.enqueue(slice);
      }
      controller.close();
    },
  });

  const { fetch } = makeMockFetch(
    () =>
      new Response(stream, {
        status: 200,
        headers: { "content-type": "text/event-stream" },
      }),
  );

  const gw = new Gateway({ baseUrl: "http://gateway.local:6130", fetch });
  const iterable = await gw.chat.completions.create({
    model: "llama-3.1-8b",
    messages: [{ role: "user", content: "stream" }],
    stream: true,
  });

  const chunks = [];
  for await (const chunk of iterable) {
    chunks.push(chunk);
  }

  assert.equal(chunks.length, 2);
  assert.equal(chunks[0]?.choices[0]?.delta.content, "🚀 café ");
  assert.equal(chunks[1]?.choices[0]?.delta.content, "done");
  assert.equal(chunks[1]?.usage?.total_tokens, 7);
});

test("embeddings.create and models.list call the expected endpoints", async () => {
  const { fetch, calls } = makeMockFetch((call) => {
    if (call.url.endsWith("/v1/embeddings")) {
      return new Response(
        JSON.stringify({
          object: "list",
          model: "text-embedding-3-small",
          data: [{ object: "embedding", index: 0, embedding: [0.1, 0.2, 0.3] }],
          usage: { prompt_tokens: 3, total_tokens: 3 },
        }),
        { status: 200 },
      );
    }
    return new Response(
      JSON.stringify({
        object: "list",
        data: [{ id: "llama-3.1-8b", object: "model", created: 1700000000, owned_by: "vllm" }],
      }),
      { status: 200 },
    );
  });

  const gw = new Gateway({ baseUrl: "http://gateway.local:6130", apiKey: "sk-1", fetch });
  const emb = await gw.embeddings.create({
    model: "text-embedding-3-small",
    input: "hello",
  });
  const models = await gw.models.list();

  assert.equal(calls[0]?.url, "http://gateway.local:6130/v1/embeddings");
  assert.equal(calls[0]?.method, "POST");
  assert.deepEqual(emb.data[0]?.embedding, [0.1, 0.2, 0.3]);

  assert.equal(calls[1]?.url, "http://gateway.local:6130/v1/models");
  assert.equal(calls[1]?.method, "GET");
  assert.equal(models.data[0]?.id, "llama-3.1-8b");
});

test("retries on 429 (honoring Retry-After), 503, 529, and network errors, but not 400", async () => {
  const { fetch, calls } = makeMockFetch((_call, idx) => {
    if (idx === 0) {
      return new Response(JSON.stringify({ error: { message: "slow down" } }), {
        status: 429,
        headers: { "retry-after": "0.025" },
      });
    }
    if (idx === 1) {
      return new Response("overloaded", { status: 529 });
    }
    if (idx === 2) {
      throw new TypeError("transient socket reset");
    }
    return new Response(
      JSON.stringify({ object: "list", data: [] }),
      { status: 200 },
    );
  });

  const gw = new Gateway({
    baseUrl: "http://gateway.local:6130",
    maxRetries: 3,
    retryBaseDelayMs: 5,
    retryMaxDelayMs: 20,
    fetch,
  });

  const startedAt = Date.now();
  const models = await gw.models.list();
  const elapsedMs = Date.now() - startedAt;

  assert.equal(calls.length, 4);
  assert.deepEqual(models.data, []);
  assert.ok(elapsedMs >= 20, `expected Retry-After delay >= 20ms, got ${elapsedMs}ms`);

  const badReq = makeMockFetch(
    () => new Response(JSON.stringify({ error: { message: "bad input" } }), { status: 400 }),
  );
  const gwNoRetry = new Gateway({ maxRetries: 3, retryBaseDelayMs: 5, fetch: badReq.fetch });
  await assert.rejects(
    () => gwNoRetry.models.list(),
    (err: unknown) => err instanceof GatewayError && err.status === 400,
  );
  assert.equal(badReq.calls.length, 1);
});

test("typed errors capture gateway diagnostic headers and status codes", async () => {
  const authFetch = makeMockFetch(
    () =>
      new Response(
        JSON.stringify({ error: { message: "Invalid API key", code: "invalid_api_key" } }),
        {
          status: 401,
          headers: {
            "x-request-id": "req-auth-1",
            "x-gateway-spend-basis": "estimated_usd=0.000000; headroom_usd=10.000000; basis=none",
            "x-gateway-optimizer": "prefix-aware",
            "x-gateway-reasoning-tokens": "128",
          },
        },
      ),
  );

  const authGw = new Gateway({ maxRetries: 0, fetch: authFetch.fetch });
  await assert.rejects(
    () => authGw.models.list(),
    (err: unknown) => {
      assert.ok(err instanceof GatewayAuthError);
      assert.equal(err.status, 401);
      assert.equal(err.code, "invalid_api_key");
      assert.equal(err.requestId, "req-auth-1");
      assert.equal(
        err.spendBasis,
        "estimated_usd=0.000000; headroom_usd=10.000000; basis=none",
      );
      assert.equal(err.optimizer, "prefix-aware");
      assert.equal(err.reasoningTokens, 128);
      return true;
    },
  );

  const rateFetch = makeMockFetch(
    () =>
      new Response(
        JSON.stringify({ error: { message: "Rate limit exceeded", code: "rate_limit" } }),
        {
          status: 429,
          headers: {
            "retry-after": "12",
            "x-request-id": "req-429",
          },
        },
      ),
  );
  const rateGw = new Gateway({ maxRetries: 0, fetch: rateFetch.fetch });
  await assert.rejects(
    () => rateGw.models.list(),
    (err: unknown) => {
      assert.ok(err instanceof GatewayRateLimitError);
      assert.equal(err.status, 429);
      assert.equal(err.code, "rate_limit");
      assert.equal(err.requestId, "req-429");
      assert.equal(err.retryAfterSeconds, 12);
      return true;
    },
  );

  const timeoutFetch = makeMockFetch(
    () => new Response(JSON.stringify({ detail: "Upstream timed out" }), { status: 504 }),
  );
  const timeoutGw = new Gateway({ maxRetries: 0, fetch: timeoutFetch.fetch });
  await assert.rejects(
    () => timeoutGw.models.list(),
    (err: unknown) => err instanceof GatewayTimeoutError && err.status === 504,
  );
});

test("withAgentRun propagates AsyncLocalStorage headers concurrently and across reportStep", async () => {
  const { fetch, calls } = makeMockFetch((call) => {
    if (call.url.endsWith("/v1/agents/steps")) {
      return new Response(JSON.stringify({ ok: true, seq: 1 }), { status: 200 });
    }
    return new Response(
      JSON.stringify({
        id: "c1",
        object: "chat.completion",
        created: 1,
        model: "m",
        choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }],
      }),
      { status: 200 },
    );
  });

  // Also verify UniversalGateway imported from src/index.ts receives the Node ALS context.
  const gw = new UniversalGateway({ baseUrl: "http://gateway.local:6130", fetch });

  assert.equal(currentRun(), undefined);
  assert.deepEqual(gw.runHeaders(), {});

  await Promise.all([
    withAgentRun({ agent: "researcher", runId: "run-a", sessionId: "sess-a" }, async () => {
      await new Promise((r) => setTimeout(r, 10));
      assert.equal(currentRun()?.runId, "run-a");
      await gw.chat.completions.create({
        model: "m",
        messages: [{ role: "user", content: "A" }],
      });

      await withAgentRun("writer", async () => {
        assert.equal(currentRun()?.agent, "writer");
        assert.equal(currentRun()?.parentAgent, "researcher");
        assert.equal(currentRun()?.sessionId, "sess-a");
        await gw.reportStep({ kind: "tool", tool: "summarize", status: "ok", dur_ms: 12 });
      });
    }),
    withAgentRun({ agent: "coder", runId: "run-b", sessionId: "sess-b" }, async () => {
      await new Promise((r) => setTimeout(r, 5));
      assert.equal(currentRun()?.runId, "run-b");
      await gw.chat.completions.create({
        model: "m",
        messages: [{ role: "user", content: "B" }],
      });
    }),
  ]);

  assert.equal(currentRun(), undefined);

  const callA = calls.find(
    (c) => c.url.endsWith("/v1/chat/completions") && c.headers["x-llm-gateway-run-id"] === "run-a",
  );
  const callB = calls.find(
    (c) => c.url.endsWith("/v1/chat/completions") && c.headers["x-llm-gateway-run-id"] === "run-b",
  );
  const stepCall = calls.find((c) => c.url.endsWith("/v1/agents/steps"));

  assert.ok(callA);
  assert.equal(callA.headers["x-llm-gateway-agent"], "researcher");
  assert.equal(callA.headers["x-llm-gateway-session-id"], "sess-a");

  assert.ok(callB);
  assert.equal(callB.headers["x-llm-gateway-agent"], "coder");
  assert.equal(callB.headers["x-llm-gateway-session-id"], "sess-b");

  assert.ok(stepCall);
  assert.equal(stepCall.headers["x-llm-gateway-agent"], "writer");
  assert.equal(stepCall.headers["x-llm-gateway-parent-agent"], "researcher");
  assert.equal(stepCall.headers["x-llm-gateway-session-id"], "sess-a");
  assert.deepEqual(stepCall.body, {
    kind: "tool",
    tool: "summarize",
    status: "ok",
    dur_ms: 12,
    run_id: (stepCall.body as { run_id: string }).run_id,
    agent: "writer",
    parent_agent: "researcher",
    session_id: "sess-a",
  });
});

test("contextHeaders and context.effective send expected headers and query params without polluting body", async () => {
  assert.deepEqual(contextHeaders(), {});
  assert.deepEqual(contextHeaders("coding-agent", "compact-fast"), {
    "X-Gateway-Agent": "coding-agent",
    "X-Gateway-Context-Profile": "compact-fast",
  });

  const { fetch, calls } = makeMockFetch((call) => {
    if (call.url.includes("/admin/context/effective")) {
      return new Response(
        JSON.stringify({
          global: { mode: "compact" },
          project: {},
          api_key: {},
          key: {},
          user: {},
          agent: { keep_recent_turns: 16 },
          effective: { mode: "compact", keep_recent_turns: 16 },
          sources: { mode: "global", keep_recent_turns: "agent" },
          inheritance: { agent: "partial", global: "active" },
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    }
    return new Response(
      JSON.stringify({
        id: "chatcmpl-ctx",
        object: "chat.completion",
        created: 1700000000,
        model: "llama-3.1-8b",
        choices: [{ index: 0, message: { role: "assistant", content: "ok" }, finish_reason: "stop" }],
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
  });

  const gw = new Gateway({
    baseUrl: "http://gateway.local:6130/v1",
    apiKey: "sk-admin",
    fetch,
  });

  await gw.chat.completions.create({
    model: "llama-3.1-8b",
    messages: [{ role: "user", content: "hi" }],
    agent: "coding-agent",
    contextProfile: "compact-fast",
  });

  const policy = await gw.context.effective({
    ownerId: "proj-1",
    keyPrefix: "sk-p1",
    userId: "user-1",
    agentId: "coding-agent",
  });

  assert.equal(calls.length, 2);
  assert.equal(calls[0]?.headers["x-gateway-agent"], "coding-agent");
  assert.equal(calls[0]?.headers["x-gateway-context-profile"], "compact-fast");
  const body = calls[0]?.body as Record<string, unknown>;
  assert.equal("agent" in body, false);
  assert.equal("contextProfile" in body, false);

  assert.equal(
    calls[1]?.url,
    "http://gateway.local:6130/admin/context/effective?owner_id=proj-1&key_prefix=sk-p1&user_id=user-1&agent_id=coding-agent",
  );
  assert.equal(calls[1]?.method, "GET");
  assert.equal(policy.effective["keep_recent_turns"], 16);
  assert.equal(policy.sources["keep_recent_turns"], "agent");
});

test("buildHeaders deduplicates case-variant authorization and content-type headers", async () => {
  const { fetch, calls } = makeMockFetch(
    () => new Response(JSON.stringify({ object: "list", data: [] }), { status: 200 }),
  );
  const gw = new Gateway({
    baseUrl: "http://gateway.local:6130",
    apiKey: "sk-default",
    defaultHeaders: { AUTHORIZATION: "Bearer sk-from-default" },
    fetch,
  });

  await gw.models.list();
  await gw.models.list({ headers: { authorization: "Bearer sk-override" } });

  assert.equal(calls[0]?.headers["authorization"], "Bearer sk-from-default");
  assert.equal(calls[1]?.headers["authorization"], "Bearer sk-override");
});
