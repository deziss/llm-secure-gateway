import { Link } from "@tanstack/react-router";
import {
  Activity,
  BookOpen,
  Bug,
  ExternalLink,
  GitBranch,
  LifeBuoy,
  Mail,
  MessageSquareText,
  ShieldCheck,
} from "lucide-react";
import { buttonVariants } from "@/components/ui/button";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { Callout, CodeBlock } from "./components";

const REPO_URL = "https://github.com/deziss/llm-secure-gateway";
const DEFAULT_ISSUES_URL = `${REPO_URL}/issues`;

export function SupportTab({ isAuthenticated = true }: { isAuthenticated?: boolean }) {
  const ctx = useUIContext();
  const support = ctx.support;
  const contactName = support?.contact_name?.trim() || "";
  const supportEmail = support?.email?.trim() || "";
  const supportUrl = support?.support_url?.trim() || DEFAULT_ISSUES_URL;
  const docsUrl = support?.docs_url?.trim() || "";
  const supportNotes = support?.notes?.trim() || "";
  const isCustomSupportUrl = Boolean(support?.support_url?.trim());

  const origin = typeof window !== "undefined" ? window.location.origin : "https://your-gateway";
  const diagnosticSnippet = JSON.stringify(
    {
      gateway_url: origin,
      version: ctx.version,
      path:
        typeof window !== "undefined"
          ? window.location.pathname + window.location.search
          : "/guides?tab=support",
      timestamp: new Date().toISOString(),
    },
    null,
    2,
  );

  return (
    <div className="grid gap-4">
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel>
          <PanelHeader
            title="Help & support"
            description="Self-service troubleshooting, live diagnostics, and escalation channels."
          />
          <div className="grid gap-3 p-4">
            <a
              href={supportUrl}
              target="_blank"
              rel="noreferrer"
              className="flex items-start justify-between gap-3 rounded-control border border-hairline bg-inset p-3 transition-colors hover:border-accent/50 hover:bg-raised"
            >
              <div className="flex items-start gap-3">
                <Bug className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
                <div>
                  <p className="text-sm font-medium text-ink">
                    {isCustomSupportUrl
                      ? "Open support portal / ticket"
                      : "Report a bug or request a feature"}
                  </p>
                  <p className="text-caption text-ink-muted">
                    {isCustomSupportUrl
                      ? supportUrl
                      : "Open an issue on GitHub with reproduction steps and error codes."}
                  </p>
                </div>
              </div>
              <ExternalLink className="mt-0.5 size-4 shrink-0 text-ink-faint" aria-hidden />
            </a>

            {docsUrl && (
              <a
                href={docsUrl}
                target="_blank"
                rel="noreferrer"
                className="flex items-start justify-between gap-3 rounded-control border border-hairline bg-inset p-3 transition-colors hover:border-accent/50 hover:bg-raised"
              >
                <div className="flex items-start gap-3">
                  <BookOpen className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
                  <div>
                    <p className="text-sm font-medium text-ink">External documentation</p>
                    <p className="text-caption text-ink-muted">{docsUrl}</p>
                  </div>
                </div>
                <ExternalLink className="mt-0.5 size-4 shrink-0 text-ink-faint" aria-hidden />
              </a>
            )}

            <a
              href="/docs"
              target="_blank"
              rel="noreferrer"
              className="flex items-start justify-between gap-3 rounded-control border border-hairline bg-inset p-3 transition-colors hover:border-accent/50 hover:bg-raised"
            >
              <div className="flex items-start gap-3">
                <BookOpen className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
                <div>
                  <p className="text-sm font-medium text-ink">Interactive API Explorer</p>
                  <p className="text-caption text-ink-muted">
                    Inspect live OpenAPI schemas and test endpoints in Swagger UI.
                  </p>
                </div>
              </div>
              <ExternalLink className="mt-0.5 size-4 shrink-0 text-ink-faint" aria-hidden />
            </a>

            {isAuthenticated && (
              <Link
                to="/observe/traces"
                className="flex items-start justify-between gap-3 rounded-control border border-hairline bg-inset p-3 transition-colors hover:border-accent/50 hover:bg-raised"
              >
                <div className="flex items-start gap-3">
                  <Activity className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
                  <div>
                    <p className="text-sm font-medium text-ink">Live traces & health</p>
                    <p className="text-caption text-ink-muted">
                      Check upstream latency, status codes, and agent runs before escalating.
                    </p>
                  </div>
                </div>
                <LifeBuoy className="mt-0.5 size-4 shrink-0 text-ink-faint" aria-hidden />
              </Link>
            )}
          </div>
        </Panel>

        <Panel>
          <PanelHeader
            title="Contact"
            description={
              contactName
                ? `Reach ${contactName} or your organization administrator.`
                : "Reach the gateway maintainers or your organization administrator."
            }
          />
          <div className="grid gap-3 p-4">
            <div className="flex items-start gap-3 rounded-control border border-hairline bg-inset p-3">
              <ShieldCheck className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
              <div className="min-w-0">
                <p className="text-sm font-medium text-ink">Project & API key access</p>
                <p className="text-caption text-ink-muted">
                  For new API keys, model permissions, rate-limit raises, or budget changes, contact
                  {contactName ? ` ${contactName}.` : " your gateway administrator."}
                </p>
              </div>
            </div>

            <div className="flex items-start gap-3 rounded-control border border-hairline bg-inset p-3">
              <Mail className="mt-0.5 size-4 shrink-0 text-accent-fg" aria-hidden />
              <div className="min-w-0">
                <p className="text-sm font-medium text-ink">
                  {supportEmail ? "Support email" : "Technical support & security"}
                </p>
                {supportEmail ? (
                  <a
                    href={`mailto:${supportEmail}`}
                    className="readout text-sm text-accent-fg hover:underline"
                  >
                    {supportEmail}
                  </a>
                ) : (
                  <p className="text-caption text-ink-muted">
                    For deployment bugs, integrations, or enterprise licensing, open a ticket in the
                    repository or reach your support contact.
                  </p>
                )}
                {supportNotes && (
                  <p className="mt-1.5 text-caption text-ink-muted">{supportNotes}</p>
                )}
              </div>
            </div>

            <div className="flex flex-wrap gap-2 pt-1">
              {supportEmail && (
                <a
                  href={`mailto:${supportEmail}`}
                  className={cn(buttonVariants({ variant: "primary", size: "sm" }))}
                >
                  <Mail aria-hidden />
                  Email support
                </a>
              )}
              <a
                href={supportUrl}
                target="_blank"
                rel="noreferrer"
                className={cn(
                  buttonVariants({ variant: supportEmail ? "secondary" : "primary", size: "sm" }),
                )}
              >
                <MessageSquareText aria-hidden />
                {isCustomSupportUrl ? "Open support portal" : "Open support issue"}
              </a>
              <a
                href={REPO_URL}
                target="_blank"
                rel="noreferrer"
                className={cn(buttonVariants({ variant: "secondary", size: "sm" }))}
              >
                <GitBranch aria-hidden />
                GitHub repository
              </a>
            </div>
          </div>
        </Panel>
      </div>

      <Panel>
        <PanelHeader
          title="Quick troubleshooting checklist"
          description="Most common errors returned by the gateway and how to resolve them."
        />
        <div className="grid gap-3 p-4 md:grid-cols-2">
          <Callout tone="info" title="401 / 403 on inference">
            Use a project API key (`Authorization: Bearer sk-gateway-...`) for `/v1/*` routes. Admin
            browser cookies work only on `/admin/*`. Ensure your project has permission for the
            target backend and model.
          </Callout>
          <Callout tone="warn" title="429 rate limit exceeded">
            Respect the `Retry-After` header and back off exponentially. Ask an admin to adjust
            `rate_limit_rpm`, `rate_limit_tpm`, or `max_concurrency` on the key or project.
          </Callout>
          <Callout tone="info" title="Thinking model stopped with no text">
            Check `finish_reason` and `X-Gateway-Empty-Retry: truncated-reasoning`. Raise
            `max_tokens` above the reasoning budget or set `enable_thinking: false` for short turns.
          </Callout>
          <Callout tone="info" title="405 on POST /v1/models">
            `/v1/models` is read-only (`GET` only). Use `POST /v1/chat/completions` for inference or
            `/admin/servers` to register models.
          </Callout>
        </div>
      </Panel>

      <Panel>
        <PanelHeader
          title="Diagnostic context"
          description="Include this snippet (never include API keys or secrets) when reporting an issue."
        />
        <div className="p-4">
          <CodeBlock title="Request context" language="json" code={diagnosticSnippet} />
        </div>
      </Panel>
    </div>
  );
}
