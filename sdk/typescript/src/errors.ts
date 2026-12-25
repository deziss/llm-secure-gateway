export interface GatewayErrorMetadata {
  status?: number;
  code?: string;
  requestId?: string;
  spendBasis?: string;
  optimizer?: string;
  reasoningTokens?: number;
  retryAfterSeconds?: number;
  cause?: unknown;
}

export class GatewayError extends Error {
  readonly status: number | undefined;
  readonly code: string | undefined;
  readonly requestId: string | undefined;
  readonly spendBasis: string | undefined;
  readonly optimizer: string | undefined;
  readonly reasoningTokens: number | undefined;
  readonly retryAfterSeconds: number | undefined;

  constructor(message: string, meta: GatewayErrorMetadata = {}) {
    super(message, meta.cause !== undefined ? { cause: meta.cause } : undefined);
    this.name = "GatewayError";
    this.status = meta.status;
    this.code = meta.code;
    this.requestId = meta.requestId;
    this.spendBasis = meta.spendBasis;
    this.optimizer = meta.optimizer;
    this.reasoningTokens = meta.reasoningTokens;
    this.retryAfterSeconds = meta.retryAfterSeconds;
  }
}

export class GatewayAuthError extends GatewayError {
  constructor(message: string, meta: GatewayErrorMetadata = {}) {
    super(message, meta);
    this.name = "GatewayAuthError";
  }
}

export class GatewayRateLimitError extends GatewayError {
  constructor(message: string, meta: GatewayErrorMetadata = {}) {
    super(message, meta);
    this.name = "GatewayRateLimitError";
  }
}

export class GatewayTimeoutError extends GatewayError {
  constructor(message: string, meta: GatewayErrorMetadata = {}) {
    super(message, meta);
    this.name = "GatewayTimeoutError";
  }
}

/**
 * Parses an HTTP Retry-After header value (seconds or HTTP-date) into non-negative seconds.
 */
export function parseRetryAfterSeconds(value: string | null): number | undefined {
  if (!value) {
    return undefined;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return undefined;
  }
  const numeric = Number(trimmed);
  if (Number.isFinite(numeric)) {
    return Math.max(0, numeric);
  }
  const targetMs = Date.parse(trimmed);
  if (Number.isFinite(targetMs)) {
    return Math.max(0, (targetMs - Date.now()) / 1000);
  }
  return undefined;
}

function parseOptionalInt(value: string | null): number | undefined {
  if (!value) {
    return undefined;
  }
  const parsed = Number.parseInt(value.trim(), 10);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : undefined;
}

function extractBodyCode(body: unknown): string | undefined {
  const root = asRecord(body);
  if (!root) {
    return undefined;
  }
  const err = asRecord(root["error"]);
  if (err) {
    if (typeof err["code"] === "string" && err["code"]) {
      return err["code"];
    }
    if (typeof err["type"] === "string" && err["type"]) {
      return err["type"];
    }
  }
  if (typeof root["code"] === "string" && root["code"]) {
    return root["code"];
  }
  return undefined;
}

function extractBodyReasoningTokens(body: unknown): number | undefined {
  const root = asRecord(body);
  const usage = asRecord(root?.["usage"]);
  if (!usage) {
    return undefined;
  }
  if (typeof usage["reasoning_tokens"] === "number" && Number.isFinite(usage["reasoning_tokens"])) {
    return usage["reasoning_tokens"];
  }
  const details = asRecord(usage["completion_tokens_details"]);
  if (
    details &&
    typeof details["reasoning_tokens"] === "number" &&
    Number.isFinite(details["reasoning_tokens"])
  ) {
    return details["reasoning_tokens"];
  }
  return undefined;
}

function extractBodyMessage(body: unknown): string | undefined {
  if (typeof body === "string" && body.trim()) {
    return body.trim();
  }
  const root = asRecord(body);
  if (!root) {
    return undefined;
  }
  const err = root["error"];
  if (typeof err === "string" && err.trim()) {
    return err.trim();
  }
  const errObj = asRecord(err);
  if (errObj) {
    const msg = errObj["message"] ?? errObj["detail"];
    if (typeof msg === "string" && msg.trim()) {
      return msg.trim();
    }
  }
  for (const key of ["message", "detail", "error_message"] as const) {
    const val = root[key];
    if (typeof val === "string" && val.trim()) {
      return val.trim();
    }
  }
  return undefined;
}

export function extractErrorMetadata(response: Response, body?: unknown): GatewayErrorMetadata {
  const requestId =
    response.headers.get("x-request-id") ??
    response.headers.get("x-gateway-request-id") ??
    response.headers.get("request-id") ??
    undefined;

  const spendBasis = response.headers.get("x-gateway-spend-basis") ?? undefined;
  const optimizer = response.headers.get("x-gateway-optimizer") ?? undefined;
  const reasoningTokens =
    parseOptionalInt(response.headers.get("x-gateway-reasoning-tokens")) ??
    extractBodyReasoningTokens(body);
  const retryAfterSeconds = parseRetryAfterSeconds(response.headers.get("retry-after"));
  const code = extractBodyCode(body);

  return {
    status: response.status,
    code,
    requestId,
    spendBasis,
    optimizer,
    reasoningTokens,
    retryAfterSeconds,
  };
}

export function buildGatewayError(response: Response, rawBody: string): GatewayError {
  let parsedBody: unknown;
  const trimmed = rawBody.trim();
  if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
    try {
      parsedBody = JSON.parse(trimmed);
    } catch {
      parsedBody = undefined;
    }
  }

  const meta = extractErrorMetadata(response, parsedBody);
  const message =
    extractBodyMessage(parsedBody) ??
    (trimmed || `Gateway request failed with HTTP ${response.status}`);

  if (response.status === 401 || response.status === 403) {
    return new GatewayAuthError(message, meta);
  }
  if (response.status === 429) {
    return new GatewayRateLimitError(message, meta);
  }
  if (response.status === 408 || response.status === 504) {
    return new GatewayTimeoutError(message, meta);
  }
  return new GatewayError(message, meta);
}
