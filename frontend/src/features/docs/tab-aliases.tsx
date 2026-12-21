import { GitBranch, Layers, Route, Sparkles } from "lucide-react";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Callout, CodeBlock } from "./components";

const STRATEGIES = [
  {
    name: "prefix_aware",
    badge: "Prod default",
    summary:
      "Routes requests with shared prompt prefixes to the same backend to maximize KV-cache hit rate (default in docker-compose.prod.yml).",
  },
  {
    name: "gpu_aware",
    badge: "Telemetry",
    summary:
      "Prefers GPU hosts with lower VRAM pressure and queue depth using live backend telemetry.",
  },
  {
    name: "least_busy",
    badge: "Load",
    summary:
      "Selects the eligible backend with the fewest active in-flight requests.",
  },
  {
    name: "cost_aware",
    badge: "Cost",
    summary:
      "Selects the lowest-cost allowed backend/model pair that satisfies the request.",
  },
  {
    name: "weighted_random",
    badge: "Split",
    summary:
      "Distributes traffic proportionally according to configured backend weights.",
  },
] as const;

export function AliasesTab() {
  const baseUrl =
    typeof window !== "undefined" ? window.location.origin : "https://your-gateway";

  const useAliasCurl = `curl ${baseUrl}/v1/chat/completions \\
  -H "Authorization: Bearer sk-gateway-YOUR_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "company-fast",
    "messages": [
      { "role": "user", "content": "Give me a one-line status summary." }
    ]
  }'`;

  const createAliasJson = `{
  "alias": "company-fast",
  "backend_name": "vllm-west",
  "model_name": "Qwen/Qwen2.5-7B-Instruct",
  "fallback_chain_id": "chain-fast-ha"
}`;

  const createFallbackJson = `{
  "name": "chain-fast-ha",
  "targets": [
    {
      "backend_name": "vllm-west",
      "model": "Qwen/Qwen2.5-7B-Instruct",
      "translate": false
    },
    {
      "backend_name": "openai-cloud",
      "model": "gpt-4o-mini",
      "translate": true
    }
  ]
}`;

  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader
          icon={<Layers aria-hidden />}
          title="Using model aliases"
          description="Pass an alias name directly in the model field on /v1/chat/completions to decouple clients from physical backend names."
        />
        <div className="space-y-3 p-4">
          <CodeBlock title="Invoke an alias" language="bash" code={useAliasCurl} />
          <Callout tone="warn" title="Important caveats">
            <ul className="list-disc space-y-1 pl-4">
              <li>
                Aliases are <strong className="text-ink">global</strong> across the gateway (not
                scoped per project).
              </li>
              <li>
                The caller&apos;s project still requires explicit permission for the resolved target{" "}
                <code className="font-mono text-ink">backend_name</code> +{" "}
                <code className="font-mono text-ink">model_name</code>.
              </li>
              <li>
                Aliases are <strong className="text-ink">not listed</strong> in{" "}
                <code className="font-mono text-ink">GET /v1/models</code>.
              </li>
              <li>
                Alias resolution does <strong className="text-ink">not</strong> run on{" "}
                <code className="font-mono text-ink">/direct/{"{backend}"}/...</code>.
              </li>
            </ul>
          </Callout>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<GitBranch aria-hidden />}
          title="Creating aliases & fallback chains"
          description="Use POST /admin/aliases and POST /admin/fallback-chains to configure stable names with automatic failover."
        />
        <div className="grid gap-4 p-4 lg:grid-cols-2">
          <div className="space-y-2">
            <p className="text-caption font-semibold text-ink">
              POST <code className="font-mono">/admin/aliases</code>
            </p>
            <CodeBlock title="Create alias payload" language="json" code={createAliasJson} />
          </div>
          <div className="space-y-2">
            <p className="text-caption font-semibold text-ink">
              POST <code className="font-mono">/admin/fallback-chains</code>
            </p>
            <CodeBlock
              title="Create fallback chain payload"
              language="json"
              code={createFallbackJson}
            />
          </div>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Sparkles aria-hidden />}
          title="Built-in virtual routing names"
          description="Pass any of these reserved model names to invoke the complexity router without creating a custom alias."
        />
        <div className="grid gap-3 p-4 sm:grid-cols-3">
          {(["auto", "smart-route", "auto-router"] as const).map((name) => (
            <div
              key={name}
              className="rounded-control border border-hairline bg-inset p-3 space-y-1"
            >
              <code className="font-mono text-caption font-bold text-accent-fg">{`"${name}"`}</code>
              <p className="text-caption text-ink-muted">
                Complexity router selects an allowed model tier based on prompt characteristics and
                configured strategy.
              </p>
            </div>
          ))}
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Route aria-hidden />}
          title="Routing strategies"
          description="Configure how the gateway picks between healthy backends serving the requested model."
        />
        <div className="divide-y divide-hairline">
          {STRATEGIES.map((s) => (
            <div
              key={s.name}
              className="flex flex-col gap-1.5 px-4 py-3 sm:flex-row sm:items-center sm:justify-between"
            >
              <div className="min-w-0 space-y-0.5">
                <div className="flex flex-wrap items-center gap-2">
                  <code className="font-mono text-caption font-semibold text-ink">{s.name}</code>
                  <span className="rounded-control bg-inset px-1.5 py-0.5 text-micro font-medium text-ink-muted">
                    {s.badge}
                  </span>
                </div>
                <p className="text-caption text-ink-muted">{s.summary}</p>
              </div>
            </div>
          ))}
        </div>
        <div className="border-t border-hairline p-4">
          <Callout tone="info" title="Inspecting routing decisions">
            The gateway emits the{" "}
            <code className="font-mono text-ink">X-Gateway-Route-Reason</code> response header to
            explain why a backend was selected. This header is exposed in the{" "}
            <strong className="text-ink">admin UI only</strong>.
          </Callout>
        </div>
      </Panel>
    </div>
  );
}
