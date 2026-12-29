export type ChatRole = "system" | "user" | "assistant" | "tool" | "developer";

export interface ChatMessageTextPart {
  type: "text";
  text: string;
}

export interface ChatMessageImageUrlPart {
  type: "image_url";
  image_url: {
    url: string;
    detail?: "auto" | "low" | "high";
  };
}

export type ChatMessageContentPart = ChatMessageTextPart | ChatMessageImageUrlPart;

export interface ToolCall {
  id: string;
  type: "function";
  function: {
    name: string;
    arguments: string;
  };
}

export interface ChatMessage {
  role: ChatRole;
  content: string | ChatMessageContentPart[] | null;
  name?: string;
  tool_calls?: ToolCall[];
  tool_call_id?: string;
  reasoning_content?: string | null;
}

export interface UsageInfo {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  reasoning_tokens?: number;
  prompt_tokens_details?: {
    cached_tokens?: number;
    audio_tokens?: number;
  };
  completion_tokens_details?: {
    reasoning_tokens?: number;
    audio_tokens?: number;
  };
}

export interface ToolDefinition {
  type: "function";
  function: {
    name: string;
    description?: string;
    parameters?: Record<string, unknown>;
    strict?: boolean;
  };
}

export interface ChatCompletionRequest {
  model: string;
  messages: ChatMessage[];
  stream?: boolean;
  temperature?: number;
  top_p?: number;
  max_tokens?: number;
  max_completion_tokens?: number;
  stop?: string | string[];
  presence_penalty?: number;
  frequency_penalty?: number;
  n?: number;
  seed?: number;
  user?: string;
  tools?: ToolDefinition[];
  tool_choice?:
    | "none"
    | "auto"
    | "required"
    | { type: "function"; function: { name: string } };
  response_format?:
    | { type: "text" | "json_object" }
    | { type: "json_schema"; json_schema: Record<string, unknown> };
  stream_options?: {
    include_usage?: boolean;
  };
  metadata?: Record<string, string>;
  /** Optional Context 2.0 agent identifier sent via `X-Gateway-Agent` header. */
  agent?: string;
  /** Optional Context 2.0 profile identifier sent via `X-Gateway-Context-Profile` header. */
  contextProfile?: string;
}

export interface ChatCompletionChoice {
  index: number;
  message: ChatMessage;
  finish_reason: string | null;
  logprobs?: unknown;
}

export interface ChatCompletionResponse {
  id: string;
  object: string;
  created: number;
  model: string;
  choices: ChatCompletionChoice[];
  usage?: UsageInfo;
  system_fingerprint?: string;
}

export interface ChatCompletionChunkToolCallDelta {
  index: number;
  id?: string;
  type?: "function";
  function?: {
    name?: string;
    arguments?: string;
  };
}

export interface ChatCompletionChunkDelta {
  role?: ChatRole;
  content?: string | null;
  reasoning_content?: string | null;
  tool_calls?: ChatCompletionChunkToolCallDelta[];
}

export interface ChatCompletionChunkChoice {
  index: number;
  delta: ChatCompletionChunkDelta;
  finish_reason: string | null;
  logprobs?: unknown;
}

export interface ChatCompletionChunk {
  id: string;
  object: string;
  created: number;
  model: string;
  choices: ChatCompletionChunkChoice[];
  usage?: UsageInfo | null;
  system_fingerprint?: string;
}

export interface EmbeddingRequest {
  model: string;
  input: string | string[] | number[] | number[][];
  encoding_format?: "float" | "base64";
  dimensions?: number;
  user?: string;
}

export interface EmbeddingData {
  object: string;
  index: number;
  embedding: number[] | string;
}

export interface EmbeddingResponse {
  object: string;
  data: EmbeddingData[];
  model: string;
  usage: {
    prompt_tokens: number;
    total_tokens: number;
  };
}

export interface ModelInfo {
  id: string;
  object: string;
  created: number;
  owned_by: string;
}

export interface ModelListResponse {
  object: string;
  data: ModelInfo[];
}

export interface GatewayRunContext {
  runId: string;
  agent: string;
  parentAgent?: string;
  sessionId?: string;
  client?: string;
}

export interface AgentStepPayload {
  run_id?: string;
  seq?: number;
  kind: "llm" | "tool" | "mcp" | string;
  agent?: string;
  parent_agent?: string;
  session_id?: string;
  model?: string;
  server?: string;
  status?: "ok" | "error" | "cancelled";
  dur_ms?: number;
  ttft_ms?: number;
  tokens_in?: number;
  tokens_out?: number;
  tool?: string;
  error?: string;
  input_text?: string;
  output_text?: string;
  metadata?: Record<string, unknown>;
}

export interface AgentStepResponse {
  ok?: boolean;
  status?: string;
  run_id?: string;
  seq?: number;
  [key: string]: unknown;
}

export interface ContextPolicyQuery {
  ownerId?: string;
  keyHash?: string;
  keyPrefix?: string;
  userId?: string;
  agentId?: string;
}

export interface EffectiveContextPolicyResponse {
  global: Record<string, unknown>;
  project: Record<string, unknown>;
  api_key: Record<string, unknown>;
  key: Record<string, unknown>;
  user: Record<string, unknown>;
  agent: Record<string, unknown>;
  effective: Record<string, unknown>;
  sources: Record<string, string>;
  inheritance: Record<string, string>;
  [key: string]: unknown;
}

export interface RequestOptions {
  headers?: Record<string, string>;
  signal?: AbortSignal;
  timeoutMs?: number;
  maxRetries?: number;
  run?: GatewayRunContext;
  agent?: string;
  contextProfile?: string;
}

export interface GatewayOptions {
  baseUrl?: string;
  apiKey?: string;
  timeoutMs?: number;
  maxRetries?: number;
  retryBaseDelayMs?: number;
  retryMaxDelayMs?: number;
  defaultHeaders?: Record<string, string>;
  fetch?: typeof globalThis.fetch;
  run?: GatewayRunContext;
}
