import { AsyncLocalStorage } from "node:async_hooks";
import { Gateway, registerActiveRunResolver } from "./client.ts";
import type { GatewayRunContext } from "./types.ts";

export * from "./index.ts";

const runStorage = new AsyncLocalStorage<GatewayRunContext>();

registerActiveRunResolver(() => runStorage.getStore());

export function currentRun(): GatewayRunContext | undefined {
  return runStorage.getStore();
}

function generateRunId(): string {
  return `run-${globalThis.crypto.randomUUID().replace(/-/g, "").slice(0, 16)}`;
}

function envFallback(primary: string, legacy: string): string | undefined {
  const value = process.env[primary] ?? process.env[legacy];
  return value && value.trim() ? value.trim() : undefined;
}

export type AgentRunInput = Omit<GatewayRunContext, "runId"> & {
  runId?: string;
};

export type AgentRunOptions = Omit<GatewayRunContext, "runId" | "agent"> & {
  runId?: string;
};

export function withAgentRun<T>(run: AgentRunInput, fn: (run: GatewayRunContext) => T): T;
export function withAgentRun<T>(agent: string, fn: (run: GatewayRunContext) => T): T;
export function withAgentRun<T>(
  agent: string,
  options: AgentRunOptions,
  fn: (run: GatewayRunContext) => T,
): T;
export function withAgentRun<T>(
  agentOrRun: string | AgentRunInput,
  optionsOrFn: AgentRunOptions | ((run: GatewayRunContext) => T),
  maybeFn?: (run: GatewayRunContext) => T,
): T {
  const parent = runStorage.getStore();

  let input: AgentRunInput;
  let fn: (run: GatewayRunContext) => T;

  if (typeof agentOrRun === "string") {
    if (typeof optionsOrFn === "function") {
      input = { agent: agentOrRun };
      fn = optionsOrFn;
    } else {
      input = { ...optionsOrFn, agent: agentOrRun };
      if (!maybeFn) {
        throw new TypeError("withAgentRun(agent, options, fn) requires a callback function");
      }
      fn = maybeFn;
    }
  } else {
    if (typeof optionsOrFn !== "function") {
      throw new TypeError("withAgentRun(run, fn) requires a callback function");
    }
    input = agentOrRun;
    fn = optionsOrFn;
  }

  const runContext: GatewayRunContext = {
    runId:
      input.runId ??
      envFallback("LLM_GATEWAY_RUN_ID", "DEZISS_RUN_ID") ??
      generateRunId(),
    agent: input.agent,
    parentAgent: input.parentAgent ?? parent?.agent,
    sessionId:
      input.sessionId ??
      parent?.sessionId ??
      envFallback("LLM_GATEWAY_SESSION_ID", "DEZISS_SESSION_ID"),
    client: input.client ?? parent?.client,
  };

  return runStorage.run(runContext, () => fn(runContext));
}

export { Gateway };
