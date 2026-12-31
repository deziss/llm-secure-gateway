import {
  buildBody,
  buildPath,
  curlSnippet,
  extractDelta,
  jsonTokens,
  loadHistory,
} from "@/features/playground/api-tester/request";
import {
  buildChatRequest,
  newAccumulator,
  streamError,
  takeChunk,
} from "@/features/playground/chat/chat-logic";
import { arenaHint, arenaReply, groupByBackend } from "@/features/playground/compare/compare-logic";
import { renderMarkdownHtml } from "@/features/playground/markdown";

test("curl snippet uses the key placeholder, never a pasted key", () => {
  const snippet = curlSnippet({
    method: "POST",
    url: "https://gw.example/v1/chat/completions",
    endpoint: "v1/chat/completions",
    body: { model: "m" },
  });
  expect(snippet).toContain("$LLM_GATEWAY_KEY");
  expect(snippet).toContain("https://gw.example/v1/chat/completions");
});

test("direct routing encodes the backend name and keeps the endpoint path", () => {
  const path = buildPath({
    mode: "direct",
    provider: "openai",
    backend: "my backend",
    endpoint: "v1/models",
    method: "GET",
    model: "",
    message: "",
    stream: false,
    customBody: null,
  });
  expect(path).toBe("/direct/my%20backend/v1/models");
});

test("extractDelta reads OpenAI-style streamed content", () => {
  expect(extractDelta({ choices: [{ delta: { content: "Hi" } }] })).toBe("Hi");
});

test("jsonTokens marks keys, strings, numbers and literals", () => {
  const kinds = jsonTokens('{"a": 1, "b": "x", "c": true}')
    .filter((t) => t.kind)
    .map((t) => t.kind);
  expect(kinds).toEqual(["key", "num", "key", "str", "key", "lit"]);
});

test("markdown output is sanitized: scripts and inline handlers are removed", () => {
  const html = renderMarkdownHtml('hello<script>alert(1)</script> <img src=x onerror="alert(1)">');
  expect(html).not.toContain("<script");
  expect(html).not.toContain("onerror");
  expect(html).toContain("hello");
});

test("chat stream chunks accumulate answer text and mark the first answer time", () => {
  let acc = newAccumulator();
  acc = takeChunk(acc, { choices: [{ delta: { content: "Hel" } }] }, 100);
  acc = takeChunk(acc, { choices: [{ delta: { content: "lo" } }] }, 150);
  expect(acc.content).toBe("Hello");
  expect(acc.firstContentAt).toBe(100);
});

test("history loads as empty when storage holds nothing", () => {
  expect(loadHistory({ getItem: () => null })).toEqual([]);
});

test("compare groups models by server in first-seen order", () => {
  const groups = groupByBackend([
    { model: "a", backend: "vllm-1", backend_type: "vllm" },
    { model: "b", backend: "ollama-1", backend_type: "ollama" },
    { model: "c", backend: "vllm-1", backend_type: "vllm" },
  ]);
  expect(groups.map((g) => g.backend)).toEqual(["vllm-1", "ollama-1"]);
  expect(groups[0]?.items.map((m) => m.model)).toEqual(["a", "c"]);
});

test("compare hints explain 401 and missing backend permission", () => {
  expect(arenaHint(401, "", false)).toContain("Paste a project key");
  expect(arenaHint(401, "", true)).toContain("rejected");
  expect(arenaHint(403, "no permissions for backend x", true)).toContain("no permissions");
  expect(arenaHint(500, "boom", true)).toBe("");
});

test("compare reply falls back to reasoning, then to a placeholder", () => {
  expect(arenaReply({ choices: [{ message: { content: " Answer " } }] })).toBe("Answer");
  expect(
    arenaReply({ choices: [{ message: { content: null, reasoning: "Thinking out loud" } }] }),
  ).toBe("Thinking out loud");
  expect(arenaReply({})).toBe("(empty response)");
});

test("the API tester sends the body each endpoint expects", () => {
  const form = {
    mode: "standard" as const,
    provider: "openai",
    backend: "",
    method: "POST",
    model: "m",
    message: "hi",
    stream: true,
    customBody: null,
  };
  expect(buildBody({ ...form, endpoint: "v1/embeddings" })).toEqual({ model: "m", input: "hi" });
  expect(buildBody({ ...form, endpoint: "api/generate" })).toEqual({
    model: "m",
    prompt: "hi",
    stream: true,
  });
  const completions = buildBody({ ...form, endpoint: "v1/completions" });
  expect(completions).toMatchObject({ prompt: "hi", stream_options: { include_usage: true } });
  expect(completions).not.toHaveProperty("messages");
  expect(buildBody({ ...form, endpoint: "v1/messages" })).toHaveProperty("max_tokens");
});

test("errors inside a started stream are read in both shapes", () => {
  expect(streamError({ error: "out of memory" })).toBe("out of memory");
  expect(streamError({ error: { message: "context too long" } })).toBe("context too long");
  expect(streamError({ error: {} })).toBeTruthy();
  expect(streamError({ choices: [] })).toBeNull();
});

test("Ollama gets the max tokens setting", () => {
  const { body } = buildChatRequest({
    provider: "ollama",
    model: "m",
    system: "",
    history: [{ role: "user", content: "hi" }],
    streaming: true,
    temperature: 0.2,
    maxTokens: 77,
  });
  expect(body.options).toEqual({ temperature: 0.2, num_predict: 77 });
});
