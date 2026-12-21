import { ExternalLink, FileJson, Lock, Server, ShieldAlert } from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { cn } from "@/lib/cn";
import { Callout, CodeBlock, EndpointRow } from "./components";

export function ApiTab() {
  const rateLimitShape = `{
  "detail": "API key rate limit exceeded",
  "error": "rate_limit_exceeded"
}
// Response header:
// Retry-After: 12`;

  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader
          icon={<FileJson aria-hidden />}
          title="Interactive API explorers"
          description="Inspect live request/response schemas directly generated from the gateway OpenAPI spec."
        />
        <div className="flex flex-wrap items-center gap-3 p-4">
          <a
            href="/docs"
            target="_blank"
            rel="noreferrer"
            className={cn(buttonVariants({ variant: "primary", size: "sm" }))}
          >
            Open Swagger UI (/docs)
            <ExternalLink aria-hidden />
          </a>
          <a
            href="/redoc"
            target="_blank"
            rel="noreferrer"
            className={cn(buttonVariants({ variant: "secondary", size: "sm" }))}
          >
            Open ReDoc (/redoc)
            <ExternalLink aria-hidden />
          </a>
          <p className="text-caption text-ink-muted">
            Opens in a new tab against the running gateway instance.
          </p>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Server aria-hidden />}
          title="Inference & MCP endpoints"
          description="Data-plane endpoints authenticated with a project API key (Authorization: Bearer sk-gateway-...)."
        />
        <div>
          <EndpointRow
            method="POST"
            path="/v1/chat/completions"
            auth="API key"
            description="OpenAI-compatible chat completions (streaming and non-streaming). Supports model aliases and virtual routing names."
          />
          <EndpointRow
            method="POST"
            path="/v1/embeddings"
            auth="API key"
            description="Generate vector embeddings using an allowed embedding backend and model."
          />
          <EndpointRow
            method="GET"
            path="/v1/models"
            auth="API key"
            description="List models allowed for the caller's API key/project. Non-GET requests return 405 Method Not Allowed with Allow: GET."
          />
          <EndpointRow
            method="POST"
            path="/v1/messages"
            auth="API key"
            description="Anthropic Messages API compatible endpoint for Claude-native SDKs and coding agents."
          />
          <EndpointRow
            method="POST"
            path="/direct/{backend}/{path}"
            auth="API key"
            description="Direct passthrough to a specific registered backend. Note: virtual model alias resolution does not run on this route."
          />
          <EndpointRow
            method="POST"
            path="/provider/{provider}/{path}"
            auth="API key"
            description="Provider-prefixed passthrough route for upstream APIs configured on the gateway."
          />
          <EndpointRow
            method="POST"
            path="/mcp"
            auth="API key"
            description={
              <>
                Model Context Protocol endpoint. Automatically exposes the built-in{" "}
                <code className="font-mono text-ink">gateway_context_retrieve</code> tool when
                Recursive Context Management (RCM) is enabled.
              </>
            }
          />
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<Lock aria-hidden />}
          title="Context management & observability (Admin)"
          description="Control-plane endpoints for RCM sessions, settings, GDPR tenant purge, and live GPU/traffic telemetry."
        />
        <div>
          <EndpointRow
            method="GET"
            path="/admin/context/metrics"
            auth="Manager+"
            description="Retrieve aggregated RCM token savings, compaction counts, and context retrieval metrics."
          />
          <EndpointRow
            method="GET"
            path="/admin/context/settings"
            auth="Admin"
            description="Read current Recursive Context Management settings and thresholds."
          />
          <EndpointRow
            method="PUT"
            path="/admin/context/settings"
            auth="Admin"
            description="Update RCM configuration. Requires double-submit CSRF header for cookie-authenticated browser requests."
          />
          <EndpointRow
            method="GET"
            path="/admin/context/sessions"
            auth="Manager+"
            description="List tracked context sessions with compaction state and isolation metadata."
          />
          <EndpointRow
            method="POST"
            path="/admin/context/sessions/{session_id}/compact"
            auth="Admin"
            description="Trigger manual context compaction for a specific session ID."
          />
          <EndpointRow
            method="POST"
            path="/admin/context/sessions/{session_id}/retrieve"
            auth="Admin"
            description="Retrieve archived context snippets from a compacted session."
          />
          <EndpointRow
            method="DELETE"
            path="/admin/context/tenants/{owner_id}"
            auth="Admin"
            description="GDPR purge: permanently delete all stored context sessions and artifacts belonging to an owner_id."
          />
          <EndpointRow
            method="GET"
            path="/admin/observability/live"
            auth="Manager+"
            description="Live snapshot of active requests, backend health, and gateway throughput."
          />
          <EndpointRow
            method="GET"
            path="/admin/observability/history"
            auth="Manager+"
            description="Time-series history for latency, request volume, errors, and token usage."
          />
          <EndpointRow
            method="GET"
            path="/admin/observability/gpu-hosts"
            auth="Manager+"
            description="Fleet telemetry for connected GPU hosts, VRAM utilization, and queue depth."
          />
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          icon={<ShieldAlert aria-hidden />}
          title="Authentication, CSRF & error format"
          description="Key differences between data-plane API keys and browser admin sessions."
        />
        <div className="space-y-3 p-4">
          <Callout tone="info" title="Inference auth: Bearer API key">
            Send <code className="font-mono text-ink">Authorization: Bearer sk-gateway-...</code>{" "}
            on <code className="font-mono text-ink">/v1/*</code>,{" "}
            <code className="font-mono text-ink">/direct/*</code>,{" "}
            <code className="font-mono text-ink">/provider/*</code>, and{" "}
            <code className="font-mono text-ink">/mcp</code>.
          </Callout>
          <Callout tone="warn" title="Admin browser mutations: double-submit CSRF">
            State-changing requests (<code className="font-mono text-ink">POST</code>,{" "}
            <code className="font-mono text-ink">PUT</code>,{" "}
            <code className="font-mono text-ink">DELETE</code>) to{" "}
            <code className="font-mono text-ink">/admin/*</code> from a cookie-authenticated
            browser session must copy the <code className="font-mono text-ink">csrf_token</code>{" "}
            cookie value into the <code className="font-mono text-ink">X-CSRF-Token</code> header.
          </Callout>
          <div className="space-y-1.5">
            <p className="text-caption font-semibold text-ink">
              Rate-limit response (HTTP 429)
            </p>
            <p className="text-caption text-ink-muted">
              Returned with <code className="font-mono text-ink">"API key rate limit exceeded"</code>{" "}
              or <code className="font-mono text-ink">"Project rate limit exceeded"</code> plus a{" "}
              <code className="font-mono text-ink">Retry-After</code> header indicating seconds to
              wait before retrying.
            </p>
            <CodeBlock title="HTTP 429 Too Many Requests" language="json" code={rateLimitShape} />
          </div>
        </div>
      </Panel>
    </div>
  );
}
