import {
  GatewayError,
  GatewayTimeoutError,
  buildGatewayError,
  extractErrorMetadata,
  parseRetryAfterSeconds,
} from "./errors.ts";
import { parseSseStream } from "./sse.ts";
import type {
  AgentStepPayload,
  AgentStepResponse,
  ChatCompletionChunk,
  ChatCompletionRequest,
  ChatCompletionResponse,
  ContextPolicyQuery,
  EffectiveContextPolicyResponse,
  EmbeddingRequest,
  EmbeddingResponse,
  GatewayOptions,
  GatewayRunContext,
  ModelListResponse,
  RequestOptions,
} from "./types.ts";

export type ActiveRunResolver = () => GatewayRunContext | undefined;

let activeRunResolver: ActiveRunResolver | undefined;

/**
 * Registers a hook (used by `@deziss/gateway/node`) to supply the active
 * AsyncLocalStorage run context without importing `node:async_hooks` in browser bundles.
 */
export function registerActiveRunResolver(resolver: ActiveRunResolver | undefined): void {
  activeRunResolver = resolver;
}

export function getActiveRun(): GatewayRunContext | undefined {
  return activeRunResolver?.();
}

/**
 * Builds optional Context 2.0 routing/policy headers.
 */
export function contextHeaders(
  agent?: string,
  contextProfile?: string,
): Record<string, string> {
  const headers: Record<string, string> = {};
  if (agent) {
    headers["X-Gateway-Agent"] = agent;
  }
  if (contextProfile) {
    headers["X-Gateway-Context-Profile"] = contextProfile;
  }
  return headers;
}

const DEFAULT_BASE_URL = "http://localhost:6130";
const DEFAULT_TIMEOUT_MS = 60_000;
const DEFAULT_MAX_RETRIES = 2;
const DEFAULT_RETRY_BASE_DELAY_MS = 500;
const DEFAULT_RETRY_MAX_DELAY_MS = 10_000;
const RETRYABLE_STATUS_CODES = new Set([429, 502, 503, 529]);

function normalizeBaseUrl(baseUrl: string): string {
  const trimmed = baseUrl.trim().replace(/\/+$/, "");
  return trimmed.endsWith("/v1") ? trimmed.slice(0, -3) : trimmed;
}

function isTimeoutError(error: unknown): boolean {
  if (!error || typeof error !== "object") {
    return false;
  }
  const name = (error as { name?: unknown }).name;
  return name === "TimeoutError";
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== "object") {
    return false;
  }
  const name = (error as { name?: unknown }).name;
  return name === "AbortError";
}

async function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (ms <= 0) {
    return;
  }
  if (signal?.aborted) {
    throw signal.reason ?? new DOMException("The operation was aborted.", "AbortError");
  }
  await new Promise<void>((resolve, reject) => {
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);

    const onAbort = () => {
      clearTimeout(timer);
      reject(signal?.reason ?? new DOMException("The operation was aborted.", "AbortError"));
    };

    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

export interface ChatCompletionsResource {
  create(
    req: ChatCompletionRequest & { stream: true },
    options?: RequestOptions,
  ): Promise<AsyncIterable<ChatCompletionChunk>>;
  create(
    req: ChatCompletionRequest & { stream?: false },
    options?: RequestOptions,
  ): Promise<ChatCompletionResponse>;
  create(
    req: ChatCompletionRequest,
    options?: RequestOptions,
  ): Promise<ChatCompletionResponse | AsyncIterable<ChatCompletionChunk>>;
}

export interface EmbeddingsResource {
  create(req: EmbeddingRequest, options?: RequestOptions): Promise<EmbeddingResponse>;
}

export interface ModelsResource {
  list(options?: RequestOptions): Promise<ModelListResponse>;
}

export interface ContextResource {
  effective(
    query?: ContextPolicyQuery,
    options?: RequestOptions,
  ): Promise<EffectiveContextPolicyResponse>;
}

function buildEffectiveContextPath(query?: ContextPolicyQuery): string {
  if (!query) {
    return "/admin/context/effective";
  }
  const params = new URLSearchParams();
  if (query.ownerId) params.set("owner_id", query.ownerId);
  if (query.keyHash) params.set("key_hash", query.keyHash);
  if (query.keyPrefix) params.set("key_prefix", query.keyPrefix);
  if (query.userId) params.set("user_id", query.userId);
  if (query.agentId) params.set("agent_id", query.agentId);
  const qs = params.toString();
  return qs ? `/admin/context/effective?${qs}` : "/admin/context/effective";
}

export class Gateway {
  readonly baseUrl: string;
  readonly timeoutMs: number;
  readonly maxRetries: number;
  readonly retryBaseDelayMs: number;
  readonly retryMaxDelayMs: number;
  readonly chat: { readonly completions: ChatCompletionsResource };
  readonly embeddings: EmbeddingsResource;
  readonly models: ModelsResource;
  readonly context: ContextResource;

  private readonly apiKey: string | undefined;
  private readonly defaultHeaders: Record<string, string>;
  private readonly fetchImpl: typeof globalThis.fetch;
  private readonly defaultRun: GatewayRunContext | undefined;

  constructor(options: GatewayOptions = {}) {
    this.baseUrl = normalizeBaseUrl(options.baseUrl ?? DEFAULT_BASE_URL);
    this.apiKey = options.apiKey;
    this.timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    this.maxRetries = Math.max(0, options.maxRetries ?? DEFAULT_MAX_RETRIES);
    this.retryBaseDelayMs = Math.max(0, options.retryBaseDelayMs ?? DEFAULT_RETRY_BASE_DELAY_MS);
    this.retryMaxDelayMs = Math.max(
      this.retryBaseDelayMs,
      options.retryMaxDelayMs ?? DEFAULT_RETRY_MAX_DELAY_MS,
    );
    this.defaultHeaders = { ...(options.defaultHeaders ?? {}) };
    this.defaultRun = options.run;

    const fetchFn = options.fetch ?? globalThis.fetch;
    if (typeof fetchFn !== "function") {
      throw new Error(
        "No fetch implementation available. Pass `options.fetch` or run in an environment with global fetch.",
      );
    }
    this.fetchImpl = fetchFn;

    const createChatCompletion = ((
      req: ChatCompletionRequest,
      reqOptions?: RequestOptions,
    ): Promise<ChatCompletionResponse | AsyncIterable<ChatCompletionChunk>> =>
      this.createChatCompletion(req, reqOptions)) as ChatCompletionsResource["create"];

    this.chat = {
      completions: {
        create: createChatCompletion,
      },
    };

    this.embeddings = {
      create: (req: EmbeddingRequest, reqOptions?: RequestOptions) =>
        this.requestJson<EmbeddingResponse>("POST", "/v1/embeddings", req, reqOptions),
    };

    this.models = {
      list: (reqOptions?: RequestOptions) =>
        this.requestJson<ModelListResponse>("GET", "/v1/models", undefined, reqOptions),
    };

    this.context = {
      effective: (query?: ContextPolicyQuery, reqOptions?: RequestOptions) =>
        this.requestJson<EffectiveContextPolicyResponse>(
          "GET",
          buildEffectiveContextPath(query),
          undefined,
          reqOptions,
        ),
    };
  }

  /**
   * Builds `x-llm-gateway-*` attribution headers for the given run, or falls back
   * to the active Node run context / client default run. Returns `{}` when none.
   */
  runHeaders(run?: GatewayRunContext): Record<string, string> {
    const ctx = run ?? getActiveRun() ?? this.defaultRun;
    if (!ctx) {
      return {};
    }
    const headers: Record<string, string> = {
      "x-llm-gateway-run-id": ctx.runId,
      "x-llm-gateway-agent": ctx.agent,
    };
    if (ctx.parentAgent) {
      headers["x-llm-gateway-parent-agent"] = ctx.parentAgent;
    }
    if (ctx.sessionId) {
      headers["x-llm-gateway-session-id"] = ctx.sessionId;
    }
    if (ctx.client) {
      headers["x-llm-gateway-client"] = ctx.client;
    }
    return headers;
  }

  /**
   * Reports an agent step (LLM, tool, or MCP invocation) to `/v1/agents/steps`.
   */
  async reportStep(
    payload: AgentStepPayload,
    run?: GatewayRunContext,
    options?: RequestOptions,
  ): Promise<AgentStepResponse> {
    const ctx = run ?? options?.run ?? getActiveRun() ?? this.defaultRun;
    const body: AgentStepPayload = {
      ...payload,
      ...(payload.run_id === undefined && ctx?.runId ? { run_id: ctx.runId } : {}),
      ...(payload.agent === undefined && ctx?.agent ? { agent: ctx.agent } : {}),
      ...(payload.parent_agent === undefined && ctx?.parentAgent
        ? { parent_agent: ctx.parentAgent }
        : {}),
      ...(payload.session_id === undefined && ctx?.sessionId
        ? { session_id: ctx.sessionId }
        : {}),
    };
    return this.requestJson<AgentStepResponse>("POST", "/v1/agents/steps", body, {
      ...options,
      run: ctx,
    });
  }

  private async createChatCompletion(
    req: ChatCompletionRequest,
    options?: RequestOptions,
  ): Promise<ChatCompletionResponse | AsyncIterable<ChatCompletionChunk>> {
    const { agent, contextProfile, ...body } = req;
    const effectiveAgent = options?.agent ?? agent;
    const effectiveProfile = options?.contextProfile ?? contextProfile;
    const effectiveOptions: RequestOptions | undefined =
      effectiveAgent !== undefined || effectiveProfile !== undefined
        ? { ...options, agent: effectiveAgent, contextProfile: effectiveProfile }
        : options;

    if (body.stream) {
      const response = await this.performFetch(
        "POST",
        "/v1/chat/completions",
        body,
        effectiveOptions,
      );
      if (!response.body) {
        throw new GatewayError("Gateway returned a streaming response with an empty body", {
          ...extractErrorMetadata(response),
        });
      }
      return parseSseStream(response.body);
    }

    return this.requestJson<ChatCompletionResponse>(
      "POST",
      "/v1/chat/completions",
      body,
      effectiveOptions,
    );
  }

  private buildHeaders(hasBody: boolean, options?: RequestOptions): Record<string, string> {
    const headers: Record<string, string> = {};
    const lowerToKey = new Map<string, string>();
    const setHeader = (key: string, value: string): void => {
      const lower = key.toLowerCase();
      const existing = lowerToKey.get(lower);
      if (existing !== undefined && existing !== key) {
        delete headers[existing];
      }
      lowerToKey.set(lower, key);
      headers[key] = value;
    };

    for (const [k, v] of Object.entries(this.defaultHeaders)) {
      setHeader(k, v);
    }
    for (const [k, v] of Object.entries(this.runHeaders(options?.run))) {
      setHeader(k, v);
    }
    for (const [k, v] of Object.entries(contextHeaders(options?.agent, options?.contextProfile))) {
      setHeader(k, v);
    }
    if (this.apiKey && !lowerToKey.has("authorization")) {
      setHeader("Authorization", `Bearer ${this.apiKey}`);
    }
    if (hasBody && !lowerToKey.has("content-type")) {
      setHeader("Content-Type", "application/json");
    }
    if (options?.headers) {
      for (const [k, v] of Object.entries(options.headers)) {
        setHeader(k, v);
      }
    }
    return headers;
  }

  private computeBackoffDelayMs(attempt: number, retryAfterSeconds?: number): number {
    if (retryAfterSeconds !== undefined) {
      return Math.max(0, Math.round(retryAfterSeconds * 1000));
    }
    const exp = Math.min(this.retryMaxDelayMs, this.retryBaseDelayMs * 2 ** attempt);
    // Half-to-full jitter prevents thundering-herd retry bursts while bounding latency.
    return Math.round(exp * (0.5 + Math.random() * 0.5));
  }

  private async performFetch(
    method: "GET" | "POST",
    path: string,
    body: unknown,
    options?: RequestOptions,
  ): Promise<Response> {
    const url = `${this.baseUrl}${path}`;
    const maxRetries = Math.max(0, options?.maxRetries ?? this.maxRetries);
    const timeoutMs = options?.timeoutMs ?? this.timeoutMs;
    const callerSignal = options?.signal;
    const hasBody = body !== undefined;
    const serializedBody = hasBody ? JSON.stringify(body) : undefined;

    for (let attempt = 0; attempt <= maxRetries; attempt += 1) {
      if (callerSignal?.aborted) {
        throw callerSignal.reason ?? new DOMException("The operation was aborted.", "AbortError");
      }

      const timeoutSignal = timeoutMs > 0 ? AbortSignal.timeout(timeoutMs) : undefined;
      const attemptSignal =
        callerSignal && timeoutSignal
          ? AbortSignal.any([callerSignal, timeoutSignal])
          : (callerSignal ?? timeoutSignal);

      let response: Response;
      try {
        response = await this.fetchImpl(url, {
          method,
          headers: this.buildHeaders(hasBody, options),
          body: serializedBody,
          signal: attemptSignal,
        });
      } catch (err) {
        if (callerSignal?.aborted || isAbortError(err)) {
          throw err;
        }
        const timedOut = timeoutSignal?.aborted || isTimeoutError(err);
        if (attempt < maxRetries) {
          await sleepWithSignal(this.computeBackoffDelayMs(attempt), callerSignal);
          continue;
        }
        if (timedOut) {
          throw new GatewayTimeoutError(`Gateway request timed out after ${timeoutMs}ms`, {
            cause: err,
          });
        }
        throw new GatewayError(
          err instanceof Error ? err.message : "Gateway network request failed",
          { cause: err },
        );
      }

      if (response.ok) {
        return response;
      }

      if (RETRYABLE_STATUS_CODES.has(response.status) && attempt < maxRetries) {
        const retryAfterSeconds = parseRetryAfterSeconds(response.headers.get("retry-after"));
        await response.body?.cancel().catch(() => undefined);
        await sleepWithSignal(
          this.computeBackoffDelayMs(attempt, retryAfterSeconds),
          callerSignal,
        );
        continue;
      }

      const rawBody = await response.text();
      throw buildGatewayError(response, rawBody);
    }

    throw new GatewayError("Gateway request exhausted retries");
  }

  private async requestJson<T>(
    method: "GET" | "POST",
    path: string,
    body: unknown,
    options?: RequestOptions,
  ): Promise<T> {
    const response = await this.performFetch(method, path, body, options);
    const text = await response.text();
    if (!text) {
      return {} as T;
    }
    return JSON.parse(text) as T;
  }
}
