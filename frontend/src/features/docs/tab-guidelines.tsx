import { Brain, Gauge, ShieldCheck, Split } from "lucide-react";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Callout } from "./components";

const ISOLATION_HEADERS = [
  {
    header: "x-llm-gateway-session-id",
    purpose:
      "Primary session key for grouping turns, prefix routing affinity, and RCM compaction scope.",
  },
  {
    header: "x-llm-gateway-agent",
    purpose:
      "Logical name of the calling agent (e.g., planner, coder, reviewer) for isolated context slices.",
  },
  {
    header: "x-llm-gateway-parent-agent",
    purpose:
      "Identifies the parent orchestrator when a subagent spawns child work, preserving trace lineage.",
  },
  {
    header: "x-llm-gateway-run-id",
    purpose:
      "Unique execution/run identifier to separate parallel runs of the same agent inside a session.",
  },
  {
    header: "x-llm-gateway-client",
    purpose:
      "Client application label (e.g., vscode, claude-code, ci-bot) surfaced in telemetry and audit logs.",
  },
] as const;

export function GuidelinesTab() {
  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader
          icon={<Brain aria-hidden />}
          title="Thinking & reasoning models"
          description="Avoid empty responses and unnecessary retries when calling models that emit internal reasoning tokens."
        />
        <div className="space-y-3 p-4 text-sm text-ink-muted">
          <p>
            Reasoning models consume part of{" "}
            <code className="font-mono text-caption text-ink">max_tokens</code> for internal
            thinking before emitting visible output. If the budget is exhausted mid-thought, the
            upstream returns{" "}
            <code className="font-mono text-caption text-ink">finish_reason="length"</code> with
            empty content.
          </p>
          <Callout tone="info" title="X-Gateway-Empty-Retry: truncated-reasoning">
            When the gateway detects an empty completion caused by truncated reasoning, it passes
            the response through with{" "}
            <code className="font-mono text-ink">X-Gateway-Empty-Retry: truncated-reasoning</code>{" "}
            instead of wasting an automatic replay or turning it into a{" "}
            <code className="font-mono text-ink">502</code>.
          </Callout>
          <ul className="list-disc space-y-1 pl-5 text-caption">
            <li>
              Raise <code className="font-mono text-ink">max_tokens</code> when calling reasoning
              models so there is headroom for both thinking and the final answer.
            </li>
            <li>
              Disable thinking mode explicitly for short, structured, or low-latency calls (such as
              classification, titles, or JSON extraction).
            </li>
          </ul>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<ShieldCheck aria-hidden />}
          title="Tool-call guard"
          description="Automatic validation and aliasing of model-emitted tool calls before they reach your agent loop."
        />
        <div className="space-y-3 p-4 text-caption text-ink-muted">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="rounded-control border border-hairline bg-inset p-3 space-y-1">
              <p className="font-semibold text-ink">Response header</p>
              <p>
                <code className="font-mono text-ink">X-Gateway-Tool-Guard</code> reports{" "}
                <code className="font-mono text-accent-fg">aliased</code> when a near-match tool
                name was normalized, or <code className="font-mono text-down">invalid</code> when a
                call failed validation.
              </p>
            </div>
            <div className="rounded-control border border-hairline bg-inset p-3 space-y-1">
              <p className="font-semibold text-ink">Prometheus metric</p>
              <p>
                Alert on{" "}
                <code className="font-mono text-ink">gateway_invalid_tool_calls_total</code> to
                catch prompt regressions or misbehaving model upgrades early.
              </p>
            </div>
          </div>
          <Callout tone="warn" title="Built-in stub guard for gateway_context_retrieve">
            When Recursive Context Management is enabled, the gateway guards calls to{" "}
            <code className="font-mono text-ink">gateway_context_retrieve</code> so hallucinated or
            malformed stub calls are intercepted safely instead of breaking tool execution loops.
          </Callout>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Split aria-hidden />}
          title="Coding-agent context isolation headers"
          description="Send these optional HTTP headers so parallel subagents never clobber each other's KV-cache affinity or compacted history."
        />
        <div className="overflow-x-auto">
          <table className="w-full text-left text-caption">
            <thead className="border-b border-hairline bg-inset text-micro font-semibold uppercase tracking-wide text-ink-faint">
              <tr>
                <th className="px-4 py-2.5">Header</th>
                <th className="px-4 py-2.5">Purpose</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-hairline">
              {ISOLATION_HEADERS.map((row) => (
                <tr key={row.header}>
                  <td className="whitespace-nowrap px-4 py-2.5 align-top">
                    <code className="font-mono font-semibold text-ink">{row.header}</code>
                  </td>
                  <td className="px-4 py-2.5 text-ink-muted">{row.purpose}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Gauge aria-hidden />}
          title="Rate limits & concurrency best practices"
          description="Protect shared GPUs and upstream quotas with predictable, atomic limits."
        />
        <div className="space-y-3 p-4 text-caption text-ink-muted">
          <div className="grid gap-3 md:grid-cols-3">
            <div className="rounded-control border border-hairline bg-inset p-3 space-y-1">
              <p className="font-semibold text-ink">3-tier inheritance</p>
              <p>
                Limits resolve from <strong className="text-ink">API key</strong> →{" "}
                <strong className="text-ink">Project</strong> →{" "}
                <strong className="text-ink">Gateway default</strong>. Leave a field unset to
                inherit the parent tier.
              </p>
            </div>
            <div className="rounded-control border border-hairline bg-inset p-3 space-y-1">
              <p className="font-semibold text-ink">Atomic sliding-window RPM</p>
              <p>
                Configure <code className="font-mono text-ink">REDIS_URL</code> in production to
                enforce atomic Lua sliding-window RPM across all gateway replicas.
              </p>
            </div>
            <div className="rounded-control border border-hairline bg-inset p-3 space-y-1">
              <p className="font-semibold text-ink">Per-key/project concurrency</p>
              <p>
                Set <code className="font-mono text-ink">max_concurrency</code> to match model
                capacity—for example, <strong className="text-ink">20–32</strong> for flash/8B
                models and <strong className="text-ink">~8</strong> for 70B models.
              </p>
            </div>
          </div>
          <Callout tone="info" title="Handling HTTP 429 cleanly in clients">
            Always respect the <code className="font-mono text-ink">Retry-After</code> header and
            apply jittered exponential backoff rather than tight retry loops.
          </Callout>
        </div>
      </Panel>
    </div>
  );
}
