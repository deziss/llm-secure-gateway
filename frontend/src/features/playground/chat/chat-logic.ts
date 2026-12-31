export type ChatProvider = "ollama" | "openai" | "vllm";

export const CHAT_PROVIDERS: { value: ChatProvider; label: string }[] = [
  { value: "ollama", label: "Ollama" },
  { value: "openai", label: "OpenAI" },
  { value: "vllm", label: "vLLM" },
];

export interface HistoryMessage {
  role: "system" | "user" | "assistant";
  content: string;
  /** Data URLs of attached images (user turns only). */
  images?: string[];
}

/** Token usage as the backend reports it (OpenAI shape; Ollama counts are mapped onto it). */
export interface Usage {
  prompt_tokens?: number;
  completion_tokens?: number;
  total_tokens?: number;
}

export interface Accumulator {
  content: string;
  reasoning: string;
  usage: Usage | null;
  /** Time of the first token of any kind, and of the first answer text. */
  firstAnyAt: number | null;
  firstContentAt: number | null;
}

export const newAccumulator = (): Accumulator => ({
  content: "",
  reasoning: "",
  usage: null,
  firstAnyAt: null,
  firstContentAt: null,
});

// biome-ignore lint/suspicious/noExplicitAny: loose provider stream payloads
type Chunk = Record<string, any>;

/** The message of an error sent inside a stream that had already started with HTTP 200. */
export function streamError(data: Chunk): string | null {
  const e = data?.error;
  if (!e) return null;
  if (typeof e === "string") return e;
  return typeof e.message === "string" && e.message ? e.message : "The model server failed.";
}

/** Folds one parsed chunk (stream event or whole reply) into the accumulator. */
export function takeChunk(acc: Accumulator, data: Chunk, now: number): Accumulator {
  const choice = Array.isArray(data.choices) ? data.choices[0] : undefined;
  const delta: Chunk = choice?.delta || choice?.message || {};
  const reasoning: string =
    delta.reasoning_content || delta.reasoning || data.message?.thinking || "";
  const content: string = delta.content || data.message?.content || data.response || "";
  const next = { ...acc };
  if ((reasoning || content) && next.firstAnyAt === null) next.firstAnyAt = now;
  if (content && next.firstContentAt === null) next.firstContentAt = now;
  next.reasoning += reasoning;
  if (typeof content === "string") next.content += content;
  if (data.usage) next.usage = data.usage;
  if (data.prompt_eval_count != null || data.eval_count != null) {
    next.usage = {
      prompt_tokens: data.prompt_eval_count || 0,
      completion_tokens: data.eval_count || 0,
    };
  }
  return next;
}

/** ~4 characters per token. Only used when the server reports no usage. */
export const estimateTokens = (text: string) => Math.max(1, Math.round((text || "").length / 4));

export interface ChatRequest {
  url: string;
  body: Record<string, unknown>;
}

/**
 * Gateway route and body for one turn. Ollama uses /api/chat with base64
 * images under `images`; the others use OpenAI chat completions with image parts.
 */
export function buildChatRequest(opts: {
  provider: ChatProvider;
  model: string;
  system: string;
  history: HistoryMessage[];
  streaming: boolean;
  temperature: number;
  maxTokens: number;
}): ChatRequest {
  const all: HistoryMessage[] = opts.system
    ? [{ role: "system", content: opts.system }, ...opts.history]
    : opts.history;
  if (opts.provider === "ollama") {
    return {
      url: "/provider/ollama/api/chat",
      body: {
        model: opts.model,
        messages: all.map((m) => ({
          role: m.role,
          content: m.content,
          ...(m.images?.length ? { images: m.images.map((u) => u.split(",")[1] ?? "") } : {}),
        })),
        stream: opts.streaming,
        options: { temperature: opts.temperature, num_predict: opts.maxTokens },
      },
    };
  }
  return {
    url: `/provider/${opts.provider}/v1/chat/completions`,
    body: {
      model: opts.model,
      messages: all.map((m) =>
        m.images?.length
          ? {
              role: m.role,
              content: [
                { type: "text", text: m.content },
                ...m.images.map((u) => ({ type: "image_url", image_url: { url: u } })),
              ],
            }
          : { role: m.role, content: m.content },
      ),
      stream: opts.streaming,
      ...(opts.streaming ? { stream_options: { include_usage: true } } : {}),
      temperature: opts.temperature,
      max_tokens: opts.maxTokens,
    },
  };
}

export interface TurnStatsInput {
  usage: Usage | null;
  promptText: string;
  completionText: string;
  startedAt: number;
  firstAnyAt: number | null;
  endedAt: number;
  memoryMessages: number;
  contextWindow: number | null;
}

export interface TurnStats {
  exact: boolean;
  prompt: number;
  completion: number;
  total: number;
  seconds: number;
  firstTokenSeconds: number | null;
  tokensPerSecond: number | null;
  memoryMessages: number;
  contextWindow: number | null;
  /** Share of the context window used by this turn's prompt, 0 to 100. */
  contextPct: number | null;
}

export function turnStats(s: TurnStatsInput): TurnStats {
  const u = s.usage;
  const exact = !!(u && (u.prompt_tokens != null || u.completion_tokens != null));
  const prompt = exact ? (u?.prompt_tokens ?? 0) : estimateTokens(s.promptText);
  const completion = exact ? (u?.completion_tokens ?? 0) : estimateTokens(s.completionText);
  const total = exact && u?.total_tokens != null ? u.total_tokens : prompt + completion;
  const seconds = (s.endedAt - s.startedAt) / 1000;
  const genSeconds = s.firstAnyAt !== null ? (s.endedAt - s.firstAnyAt) / 1000 : seconds;
  return {
    exact,
    prompt,
    completion,
    total,
    seconds,
    firstTokenSeconds: s.firstAnyAt !== null ? (s.firstAnyAt - s.startedAt) / 1000 : null,
    tokensPerSecond: genSeconds > 0 && completion > 0 ? completion / genSeconds : null,
    memoryMessages: s.memoryMessages,
    contextWindow: s.contextWindow,
    contextPct: s.contextWindow ? Math.min(100, (prompt / s.contextWindow) * 100) : null,
  };
}

export const gaugeTone = (pct: number) => (pct >= 90 ? "down" : pct >= 70 ? "warn" : "ok");

/** Conversation totals for the header: sums over the turns that have stats. */
export function conversationTotals(stats: TurnStats[]) {
  let prompt = 0;
  let completion = 0;
  let estimated = false;
  for (const s of stats) {
    prompt += s.prompt;
    completion += s.completion;
    estimated = estimated || !s.exact;
  }
  const last = stats.at(-1);
  return {
    turns: stats.length,
    prompt,
    completion,
    estimated,
    contextPct: last?.contextWindow ? Math.round((last.prompt / last.contextWindow) * 100) : null,
  };
}

export const ctxWindowKey = (model: string) => `ctxWindow:${model}`;

export function loadContextWindow(
  model: string,
  storage: Pick<Storage, "getItem"> = localStorage,
): string {
  try {
    return storage.getItem(ctxWindowKey(model)) ?? "";
  } catch {
    return "";
  }
}

export function saveContextWindow(
  model: string,
  value: string,
  storage: Pick<Storage, "setItem" | "removeItem"> = localStorage,
) {
  try {
    if (value) storage.setItem(ctxWindowKey(model), value);
    else storage.removeItem(ctxWindowKey(model));
  } catch {
    /* storage blocked */
  }
}

export const parseContextWindow = (raw: string): number | null => {
  const v = Number.parseInt(raw, 10);
  return Number.isFinite(v) && v > 0 ? v : null;
};
