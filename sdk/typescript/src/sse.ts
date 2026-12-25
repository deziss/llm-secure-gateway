import { GatewayError } from "./errors.ts";
import type { ChatCompletionChunk } from "./types.ts";

/**
 * Parses an OpenAI-compatible Server-Sent Events (SSE) byte stream into typed
 * ChatCompletionChunk objects.
 *
 * Handles multi-byte UTF-8 sequences split across chunks, partial lines across
 * chunk boundaries, CRLF/LF/CR line endings, `:keepalive` comments, and `[DONE]`.
 */
export async function* parseSseStream(
  stream: ReadableStream<Uint8Array>,
): AsyncGenerator<ChatCompletionChunk, void, unknown> {
  const reader = stream.getReader();
  const decoder = new TextDecoder("utf-8");

  let buffer = "";
  let dataLines: string[] = [];
  let eventType = "";
  let completed = false;

  const findNextLineBreak = (text: string): number => {
    for (let i = 0; i < text.length; i += 1) {
      const ch = text.charCodeAt(i);
      if (ch === 10 || ch === 13) {
        return i;
      }
    }
    return -1;
  };

  const processLine = (line: string): { done: boolean; chunk?: ChatCompletionChunk } => {
    if (line === "") {
      if (dataLines.length === 0) {
        eventType = "";
        return { done: false };
      }
      const payload = dataLines.join("\n").trim();
      const currentEvent = eventType;
      dataLines = [];
      eventType = "";

      if (!payload) {
        return { done: false };
      }
      if (payload === "[DONE]") {
        return { done: true };
      }

      const parsed = JSON.parse(payload) as unknown;
      if (
        currentEvent === "error" &&
        parsed !== null &&
        typeof parsed === "object" &&
        "error" in parsed
      ) {
        const errObj = (parsed as { error?: { message?: string; code?: string } }).error;
        throw new GatewayError(errObj?.message ?? "Stream error", {
          code: errObj?.code,
        });
      }
      return { done: false, chunk: parsed as ChatCompletionChunk };
    }

    // Ignore SSE comments such as `:keepalive` or `: ping`.
    if (line.startsWith(":")) {
      return { done: false };
    }

    const colonIndex = line.indexOf(":");
    const field = colonIndex === -1 ? line : line.slice(0, colonIndex);
    let value = colonIndex === -1 ? "" : line.slice(colonIndex + 1);
    if (value.startsWith(" ")) {
      value = value.slice(1);
    }

    if (field === "data") {
      dataLines.push(value);
    } else if (field === "event") {
      eventType = value;
    }
    return { done: false };
  };

  const drainLines = function* (isEof: boolean): Generator<ChatCompletionChunk, boolean, unknown> {
    while (buffer.length > 0) {
      const idx = findNextLineBreak(buffer);
      if (idx === -1) {
        break;
      }
      // Hold a trailing CR until we see whether the next chunk begins with LF.
      if (!isEof && idx === buffer.length - 1 && buffer.charCodeAt(idx) === 13) {
        break;
      }
      const line = buffer.slice(0, idx);
      const advance =
        buffer.charCodeAt(idx) === 13 && buffer.charCodeAt(idx + 1) === 10 ? 2 : 1;
      buffer = buffer.slice(idx + advance);

      const outcome = processLine(line);
      if (outcome.chunk !== undefined) {
        yield outcome.chunk;
      }
      if (outcome.done) {
        return true;
      }
    }

    if (isEof && buffer.length > 0) {
      const lastLine = buffer;
      buffer = "";
      const outcome = processLine(lastLine);
      if (outcome.chunk !== undefined) {
        yield outcome.chunk;
      }
      if (outcome.done) {
        return true;
      }
    }

    if (isEof && dataLines.length > 0) {
      const outcome = processLine("");
      if (outcome.chunk !== undefined) {
        yield outcome.chunk;
      }
      if (outcome.done) {
        return true;
      }
    }

    return false;
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) {
        buffer += decoder.decode();
        const terminated = yield* drainLines(true);
        completed = true;
        if (terminated) {
          return;
        }
        return;
      }

      if (value && value.byteLength > 0) {
        buffer += decoder.decode(value, { stream: true });
        const terminated = yield* drainLines(false);
        if (terminated) {
          completed = true;
          await reader.cancel().catch(() => undefined);
          return;
        }
      }
    }
  } finally {
    if (!completed) {
      await reader.cancel().catch(() => undefined);
    }
    reader.releaseLock();
  }
}
