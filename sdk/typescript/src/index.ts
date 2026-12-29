export { Gateway, contextHeaders, getActiveRun, registerActiveRunResolver } from "./client.ts";
export type {
  ActiveRunResolver,
  ChatCompletionsResource,
  ContextResource,
  EmbeddingsResource,
  ModelsResource,
} from "./client.ts";

export {
  GatewayAuthError,
  GatewayError,
  GatewayRateLimitError,
  GatewayTimeoutError,
  buildGatewayError,
  extractErrorMetadata,
  parseRetryAfterSeconds,
} from "./errors.ts";
export type { GatewayErrorMetadata } from "./errors.ts";

export { parseSseStream } from "./sse.ts";

export type {
  AgentStepPayload,
  AgentStepResponse,
  ChatCompletionChoice,
  ChatCompletionChunk,
  ChatCompletionChunkChoice,
  ChatCompletionChunkDelta,
  ChatCompletionChunkToolCallDelta,
  ChatCompletionRequest,
  ChatCompletionResponse,
  ChatMessage,
  ChatMessageContentPart,
  ChatMessageImageUrlPart,
  ChatMessageTextPart,
  ChatRole,
  ContextPolicyQuery,
  EffectiveContextPolicyResponse,
  EmbeddingData,
  EmbeddingRequest,
  EmbeddingResponse,
  GatewayOptions,
  GatewayRunContext,
  ModelInfo,
  ModelListResponse,
  RequestOptions,
  ToolCall,
  ToolDefinition,
  UsageInfo,
} from "./types.ts";
