import { Link } from "@tanstack/react-router";
import {
  AlertTriangle,
  ArrowRight,
  Database,
  KeyRound,
  Radio,
  Search,
  ServerCog,
  ShieldCheck,
  Trophy,
  Wallet,
} from "lucide-react";
import { useMemo, useState } from "react";
import {
  compareSortValues,
  SortableTh,
  type SortState,
  toggleSort,
} from "@/components/ui/data-table";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { cn } from "@/lib/cn";
import { fmtAge, fmtMoney, fmtNumber } from "@/lib/format";
import type { ActiveIp, Overview, TopModel } from "./api";

const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });

const moreLink =
  "inline-flex items-center gap-1 text-caption font-medium text-accent-fg hover:underline";

/** "Manage →" style link to another page of the app (`href` is an app route, e.g. "/servers"). */
export function MoreLink({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <Link to={href} className={moreLink}>
      {children}
      <ArrowRight className="size-3" aria-hidden />
    </Link>
  );
}

// ── Server health ────────────────────────────────────────────────────────
const SERVER_STATE: Record<string, { health: Health; label: string }> = {
  closed: { health: "ok", label: "Healthy" },
  half_open: { health: "warn", label: "Recovering" },
  open: { health: "down", label: "Down" },
  idle: { health: "idle", label: "No traffic yet" },
};
const severity = (s: string) => ({ open: 0, half_open: 1, closed: 2, idle: 3 })[s] ?? 4;

export function ServerHealthPanel({ backends }: { backends?: Overview["backends"] }) {
  const sorted = backends
    ? [...backends].sort((a, b) => severity(a.state) - severity(b.state))
    : [];
  return (
    <Panel>
      <PanelHeader
        icon={<ServerCog />}
        title="Server health"
        description="Circuit-breaker state and average latency, worst first"
        actions={<MoreLink href="/servers">Manage</MoreLink>}
      />
      {!backends ? (
        <div className="space-y-2 px-5 pb-5">
          <Skeleton className="h-10" />
          <Skeleton className="h-10" />
        </div>
      ) : sorted.length === 0 ? (
        <p className="px-5 pb-5 text-sm text-ink-muted">
          No model servers yet.{" "}
          <Link className="text-accent-fg underline" to="/servers">
            Add the first one
          </Link>{" "}
          to start routing.
        </p>
      ) : (
        <ul className="divide-y divide-hairline border-t border-hairline">
          {sorted.map((b) => {
            const st = SERVER_STATE[b.state] ?? { health: "unknown" as Health, label: b.state };
            return (
              <li key={b.name} className="flex items-center gap-3 px-5 py-2.5">
                <div className="min-w-0 flex-1">
                  <p className="truncate font-mono text-sm text-ink">{b.name}</p>
                  <p className="text-caption text-ink-muted">
                    {b.backend_type} · {b.models} {b.models === 1 ? "model" : "models"}
                  </p>
                </div>
                <span className="num w-16 text-right text-caption text-ink-muted">
                  {b.avg_latency_ms == null ? "—" : `${fmtNumber(b.avg_latency_ms)} ms`}
                </span>
                <StatusBadge health={st.health} label={st.label} />
              </li>
            );
          })}
        </ul>
      )}
    </Panel>
  );
}

// ── Attention ────────────────────────────────────────────────────────────
export function attentionCount(o?: Overview) {
  if (!o) return 0;
  const down = o.backends.filter((b) => b.state === "open" || b.state === "half_open").length;
  return down + o.alerts.budgets.length + o.alerts.expiring_keys.length;
}

/** Health first: anything that needs a person sits above the charts. */
export function AttentionPanel({ overview }: { overview: Overview }) {
  const down = overview.backends.filter((b) => b.state === "open" || b.state === "half_open");
  const { budgets, expiring_keys } = overview.alerts;
  return (
    <Panel className="border-warn/40 bg-warn-soft/40">
      <PanelHeader
        icon={<AlertTriangle />}
        title={`Needs attention · ${attentionCount(overview)}`}
        description="Servers failing, budgets at 80% or more, keys expiring within 7 days"
      />
      <ul className="grid overflow-hidden border-t border-hairline sm:grid-cols-2 xl:grid-cols-3 [&>li]:-mr-px [&>li]:-mb-px [&>li]:border-r [&>li]:border-b [&>li]:border-hairline">
        {down.map((b) => (
          <li key={`s-${b.name}`} className="flex items-center gap-3 px-5 py-3">
            <ServerCog className="size-4 text-down" aria-hidden />
            <div className="min-w-0 flex-1">
              <p className="truncate font-mono text-sm">{b.name}</p>
              <p className="text-caption text-ink-muted">
                {b.state === "open" ? "Circuit open: requests fail over" : "Probing after failures"}
              </p>
            </div>
            <StatusBadge
              health={b.state === "open" ? "down" : "warn"}
              label={b.state === "open" ? "Down" : "Recovering"}
            />
          </li>
        ))}
        {budgets.map((b) => {
          const pct = Math.round(b.ratio * 100);
          return (
            <li key={`b-${b.kind}-${b.label}`} className="px-5 py-3">
              <div className="flex items-center gap-3">
                <Wallet
                  className={cn("size-4", pct >= 100 ? "text-down" : "text-warn")}
                  aria-hidden
                />
                <p className="min-w-0 flex-1 truncate text-sm">
                  {b.kind === "key" ? "Key " : "Project "}
                  <span className="font-mono">{b.label}</span>
                </p>
                <span
                  className={cn(
                    "num text-sm font-semibold",
                    pct >= 100 ? "text-down" : "text-warn",
                  )}
                >
                  {pct}%
                </span>
              </div>
              <div
                className="mt-2 h-1.5 overflow-hidden rounded-full bg-inset"
                role="img"
                aria-label={`${pct}% of budget used`}
              >
                <div
                  className={cn("h-full", pct >= 100 ? "bg-down" : "bg-warn")}
                  style={{ width: `${Math.min(pct, 100)}%` }}
                />
              </div>
              <p className="num mt-1 text-caption text-ink-muted">
                {fmtMoney(b.spent_usd)} of {fmtMoney(b.budget_usd)} monthly budget
              </p>
            </li>
          );
        })}
        {expiring_keys.map((k) => (
          <li key={`k-${k.label}`} className="flex items-center gap-3 px-5 py-3">
            <KeyRound className="size-4 text-warn" aria-hidden />
            <div className="min-w-0 flex-1">
              <p className="truncate text-sm">
                Key <span className="font-mono">{k.label}</span> · {k.owner_id}
              </p>
              <p className="text-caption text-ink-muted">Expires {fmtAge(k.expires_at)}</p>
            </div>
          </li>
        ))}
      </ul>
    </Panel>
  );
}

// ── Edge connectivity ────────────────────────────────────────────────────
export function EdgePanel({ ips }: { ips?: ActiveIp[] }) {
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<SortState>(null);

  const needle = q.trim().toLowerCase();
  const shown = useMemo(() => {
    const base = ips ?? [];
    const filtered = needle
      ? base.filter((ip) =>
          [ip.ip_display, ip.real_ip ?? "", ip.client_tool ?? "", ...ip.models]
            .join(" ")
            .toLowerCase()
            .includes(needle),
        )
      : base;
    if (!sort) return filtered;
    const val = (ip: ActiveIp): string | number => {
      switch (sort.id) {
        case "origin":
          return ip.ip_display;
        case "last_seen":
          return ip.last_seen_seconds_ago;
        case "requests":
          return ip.request_count;
        default:
          return ip.ip_display;
      }
    };
    return [...filtered].sort(
      (a, b) => compareSortValues(val(a), val(b), sort.desc) || a.ip.localeCompare(b.ip),
    );
  }, [ips, needle, sort]);

  return (
    <Panel>
      <PanelHeader
        icon={<Radio />}
        title="Edge connectivity"
        description="Client IPs with requests in the last 5 minutes"
      />
      {!ips ? (
        <p className="px-5 pb-5 text-sm text-ink-muted">Listening for edge connections…</p>
      ) : ips.length === 0 ? (
        <p className="px-5 pb-5 text-sm text-ink-muted">
          No client has called the gateway in the last 5 minutes.
        </p>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2 border-t border-hairline px-5 py-2">
            <div className="relative w-full max-w-xs">
              <Search
                aria-hidden
                className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-ink-faint"
              />
              <Input
                type="search"
                aria-label="Filter edge origins"
                placeholder="Filter IP, client, or model…"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                className="h-8 pl-8 text-xs"
              />
            </div>
            {needle && (
              <span className="text-caption text-ink-muted">
                <span className="readout">{shown.length}</span> of{" "}
                <span className="readout">{ips.length}</span>
              </span>
            )}
          </div>
          {shown.length === 0 ? (
            <p className="border-t border-hairline px-5 py-6 text-center text-sm text-ink-muted">
              Nothing matches “{q.trim()}”.
            </p>
          ) : (
            <div className="max-h-72 overflow-auto border-t border-hairline">
              <table className="w-full text-sm">
                <thead className="sticky top-0 bg-raised text-left text-caption text-ink-muted">
                  <tr>
                    <SortableTh
                      id="origin"
                      header="Origin"
                      sort={sort}
                      onSort={(id) => setSort((prev) => toggleSort(prev, id))}
                      className="h-9 px-5 py-2 font-medium"
                    />
                    <SortableTh
                      id="last_seen"
                      header="Last activity"
                      sort={sort}
                      onSort={(id) => setSort((prev) => toggleSort(prev, id))}
                      className="h-9 px-3 py-2 font-medium"
                    />
                    <SortableTh
                      id="requests"
                      header="Requests"
                      sort={sort}
                      onSort={(id) => setSort((prev) => toggleSort(prev, id))}
                      align="right"
                      className="h-9 px-5 py-2 font-medium"
                    />
                  </tr>
                </thead>
                <tbody className="divide-y divide-hairline">
                  {shown.map((ip) => (
                    <tr key={ip.ip}>
                      <td className="px-5 py-2.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <p
                            className="font-mono text-accent-fg"
                            title={
                              ip.real_ip ? `Forwarded via ${ip.ip} (X-Forwarded-For)` : undefined
                            }
                          >
                            {ip.ip_display}
                          </p>
                          {ip.direct && <StatusBadge health="warn" label="Direct" />}
                        </div>
                        <p className="truncate text-caption text-ink-muted">
                          {[ip.client_tool, ip.models.slice(0, 2).join(", ")]
                            .filter(Boolean)
                            .join(" · ") || "—"}
                        </p>
                      </td>
                      <td className="num px-3 py-2.5 text-ink-muted">
                        {ip.last_seen_seconds_ago}s ago
                      </td>
                      <td className="num px-5 py-2.5 text-right">{fmtNumber(ip.request_count)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </Panel>
  );
}

// ── Top models ───────────────────────────────────────────────────────────
export function TopModelsPanel({ models }: { models?: TopModel[] }) {
  const max = Math.max(1, ...(models ?? []).map((m) => m.requests));
  return (
    <Panel>
      <PanelHeader icon={<Trophy />} title="Top models this month" description="By request count" />
      {!models ? (
        <div className="space-y-3 px-5 pb-5">
          <Skeleton className="h-8" />
          <Skeleton className="h-8" />
        </div>
      ) : models.length === 0 ? (
        <p className="px-5 pb-5 text-sm text-ink-muted">No requests this month yet.</p>
      ) : (
        <ol className="space-y-3 px-5 pb-5">
          {models.map((m) => (
            <li key={m.model}>
              <div className="flex items-baseline justify-between gap-3">
                <span className="truncate font-mono text-sm">{m.model}</span>
                <span className="num shrink-0 text-caption text-ink-muted">
                  {fmtNumber(m.requests)} req · {compact.format(m.tokens)} tok ·{" "}
                  {fmtMoney(m.cost_usd)}
                </span>
              </div>
              <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-inset">
                <div
                  className="h-full bg-chart-1"
                  style={{ width: `${(m.requests / max) * 100}%` }}
                />
              </div>
            </li>
          ))}
        </ol>
      )}
    </Panel>
  );
}

// ── Security ─────────────────────────────────────────────────────────────
export function SecurityPanel({ security }: { security?: Overview["security"] }) {
  return (
    <Panel>
      <PanelHeader
        icon={<ShieldCheck />}
        title="Security · 24 h"
        actions={<MoreLink href="/audit">Audit log</MoreLink>}
      />
      {!security ? (
        <Skeleton className="mx-5 mb-5 h-16" />
      ) : !security.audit_enabled ? (
        <p className="px-5 pb-5 text-sm text-ink-muted">
          Audit logging is off. Turn on <span className="font-mono">ENABLE_AUDIT_DB</span> in{" "}
          <a className="text-accent-fg underline" href="/settings?tab=compliance">
            Settings › Compliance
          </a>{" "}
          to record denials.
        </p>
      ) : (
        <div className="px-5 pb-5">
          <dl className="grid grid-cols-2 gap-4">
            <div>
              <dt className="text-caption text-ink-muted">Policy denials</dt>
              <dd
                className={cn("num text-xl font-semibold", security.denied_24h > 0 && "text-warn")}
              >
                {security.denied_24h}
              </dd>
            </div>
            <div>
              <dt className="text-caption text-ink-muted">Auth errors</dt>
              <dd
                className={cn("num text-xl font-semibold", security.errors_24h > 0 && "text-down")}
              >
                {security.errors_24h}
              </dd>
            </div>
          </dl>
          {security.recent.length === 0 ? (
            <p className="mt-3 text-caption text-ink-muted">
              No denied or failed events in the last 24 hours.
            </p>
          ) : (
            <ul className="mt-3 divide-y divide-hairline text-sm">
              {security.recent.map((r) => (
                <li
                  key={`${r.timestamp}-${r.identity}-${r.resource}`}
                  className="flex items-center gap-3 py-2"
                >
                  <StatusBadge
                    health={r.decision === "deny" ? "warn" : "down"}
                    label={r.decision}
                  />
                  <span className="min-w-0 flex-1 truncate font-mono text-caption">
                    {r.identity ?? "anonymous"} → {r.resource ?? r.event_type}
                  </span>
                  <span className="shrink-0 text-caption text-ink-muted">
                    {fmtAge(r.timestamp)}
                  </span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </Panel>
  );
}

// ── Cache ────────────────────────────────────────────────────────────────
export function CachePanel({ cache }: { cache?: Overview["cache"] }) {
  return (
    <Panel>
      <PanelHeader
        icon={<Database />}
        title="Response cache"
        description="Exact-match cache (temperature ≤ 0.1)"
      />
      <dl className="grid grid-cols-3 gap-4 px-5 pb-5">
        {(
          [
            ["Hits", cache?.hits],
            ["Entries", cache?.entries],
            ["Tokens saved", cache?.tokens_saved],
          ] as const
        ).map(([label, v]) => (
          <div key={label}>
            <dt className="text-caption text-ink-muted">{label}</dt>
            <dd
              className={cn(
                "num text-xl font-semibold",
                label === "Tokens saved" && (v ?? 0) > 0 && "text-ok",
              )}
            >
              {v == null ? "—" : compact.format(v)}
            </dd>
          </div>
        ))}
      </dl>
    </Panel>
  );
}
