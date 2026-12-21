import { AlertTriangle, Info } from "lucide-react";
import type { ReactNode } from "react";
import { CopyButton } from "@/components/ui/copy-button";
import { cn } from "@/lib/cn";

export function CodeBlock({
  title,
  language,
  code,
  className,
}: {
  title?: string;
  language?: string;
  code: string;
  className?: string;
}) {
  const headerLabel = title || language;
  return (
    <div
      className={cn(
        "overflow-hidden rounded-control border border-hairline bg-inset",
        className,
      )}
    >
      <div className="flex items-center justify-between gap-3 border-b border-hairline px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          {headerLabel && (
            <span className="truncate font-mono text-micro font-medium text-ink-muted">
              {title ?? language}
            </span>
          )}
          {title && language && (
            <span className="rounded-control bg-raised px-1.5 py-0.5 font-mono text-micro text-ink-faint">
              {language}
            </span>
          )}
        </div>
        <CopyButton value={code} label="Copy" />
      </div>
      <pre className="overflow-x-auto p-3 font-mono text-caption leading-relaxed text-ink">
        <code>{code}</code>
      </pre>
    </div>
  );
}

export type HttpMethod = "GET" | "POST" | "PUT" | "DELETE";
export type EndpointAuth = "API key" | "Admin" | "Manager+" | "Public";

const METHOD_STYLES: Record<HttpMethod, string> = {
  GET: "bg-ok-soft text-ok",
  POST: "bg-accent-soft text-accent-fg",
  PUT: "bg-warn-soft text-warn",
  DELETE: "bg-down-soft text-down",
};

const AUTH_STYLES: Record<EndpointAuth, string> = {
  "API key": "bg-accent-soft text-accent-fg",
  Admin: "bg-down-soft text-down",
  "Manager+": "bg-warn-soft text-warn",
  Public: "bg-inset text-ink-muted",
};

export function EndpointRow({
  method,
  path,
  auth,
  description,
}: {
  method: HttpMethod;
  path: string;
  auth: EndpointAuth;
  description: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-2 border-b border-hairline px-4 py-3 last:border-b-0 sm:flex-row sm:items-start sm:justify-between">
      <div className="min-w-0 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <span
            className={cn(
              "inline-flex w-16 shrink-0 items-center justify-center rounded-control px-1.5 py-0.5 font-mono text-micro font-bold",
              METHOD_STYLES[method],
            )}
          >
            {method}
          </span>
          <code className="break-all font-mono text-caption font-semibold text-ink">{path}</code>
          <CopyButton value={path} label="Copy path" />
        </div>
        <p className="text-caption text-ink-muted">{description}</p>
      </div>
      <div className="shrink-0 sm:pt-0.5">
        <span
          className={cn(
            "inline-flex items-center rounded-control px-2 py-0.5 text-micro font-semibold whitespace-nowrap",
            AUTH_STYLES[auth],
          )}
        >
          {auth}
        </span>
      </div>
    </div>
  );
}

export function Callout({
  tone = "info",
  title,
  children,
  className,
}: {
  tone?: "info" | "warn";
  title: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  const isWarn = tone === "warn";
  const Icon = isWarn ? AlertTriangle : Info;
  return (
    <div
      className={cn(
        "flex gap-3 rounded-control border px-3.5 py-3",
        isWarn
          ? "border-warn/30 bg-warn-soft text-ink"
          : "border-hairline bg-inset text-ink",
        className,
      )}
    >
      <Icon
        aria-hidden
        className={cn("mt-0.5 size-4 shrink-0", isWarn ? "text-warn" : "text-accent-fg")}
      />
      <div className="min-w-0 space-y-1 text-caption">
        <p className="font-semibold text-ink">{title}</p>
        <div className="text-ink-muted">{children}</div>
      </div>
    </div>
  );
}
