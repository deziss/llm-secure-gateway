import { ArrowDown, ArrowUp } from "lucide-react";
import type { ReactNode } from "react";
import { Skeleton } from "@/components/ui/skeleton";
import { cn } from "@/lib/cn";
import { fmtMoney, fmtNumber } from "@/lib/format";
import type { Overview, Range, Spend, SystemMetrics } from "./api";

const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });

/** One signage tile. A tone paints the top rule, so a bad number is found from across the room. */
function Tile({
  label,
  value,
  unit,
  sub,
  tone,
}: {
  label: string;
  value: ReactNode;
  unit?: string;
  sub?: ReactNode;
  tone?: "down" | "warn";
}) {
  return (
    <div
      className={cn(
        "grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 border-t-4 border-hairline bg-raised px-4 py-3",
        tone === "down" && "border-down",
        tone === "warn" && "border-warn",
      )}
    >
      <dt className="sign col-start-1 row-start-1 truncate text-ink-muted" title={label}>
        {label}
      </dt>
      <dd
        className={cn(
          "readout col-start-2 row-span-2 row-start-1 self-center text-right text-2xl leading-tight font-bold whitespace-nowrap text-ink",
          tone === "down" && "text-down",
        )}
      >
        {value}
        {unit && (
          <span className="ml-1 font-sans text-sm font-semibold text-ink-muted">{unit}</span>
        )}
      </dd>
      {sub && (
        <dd className="col-start-1 row-start-2 truncate text-caption text-ink-muted">{sub}</dd>
      )}
    </div>
  );
}

function Delta({ pct, upIsGood = true }: { pct: number | null; upIsGood?: boolean }) {
  if (pct == null) return null;
  const up = pct >= 0;
  const Icon = up ? ArrowUp : ArrowDown;
  return (
    <span
      className={cn("inline-flex items-center gap-0.5", up === upIsGood ? "text-ok" : "text-warn")}
    >
      <Icon className="size-3" aria-hidden />
      {Math.abs(pct)}%
    </span>
  );
}

const money = (n: number) => (n > 0 && n < 0.01 ? "<$0.01" : fmtMoney(n));

export function KpiBand({
  range,
  overview,
  spend,
  metrics,
  liveClients,
}: {
  range: Range;
  overview?: Overview;
  spend?: Spend;
  metrics?: SystemMetrics;
  liveClients?: number;
}) {
  const grid = "grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4";
  if (!overview) {
    return (
      <div className={grid}>
        {["req", "err", "ttft", "spend", "tok", "clients", "srv", "mod"].map((k) => (
          <div
            key={k}
            className="flex items-center justify-between gap-3 border-t-4 border-hairline bg-raised px-4 py-3"
          >
            <div className="space-y-2">
              <Skeleton className="h-3 w-24" />
              <Skeleton className="h-3 w-28" />
            </div>
            <Skeleton className="h-7 w-16 shrink-0" />
          </div>
        ))}
      </div>
    );
  }
  const h = overview.headline;
  const errPct = h.error_rate * 100;
  const month = spend?.month;
  const prev = spend?.prev_month_to_date;
  const monthDelta =
    month && prev && prev.cost_usd > 0
      ? Math.round(((month.cost_usd - prev.cost_usd) / prev.cost_usd) * 1000) / 10
      : null;
  const today = spend?.today;
  const tokTotal = (today?.input_tokens ?? 0) + (today?.output_tokens ?? 0);
  const inShare = tokTotal ? ((today?.input_tokens ?? 0) / tokTotal) * 100 : 0;
  const serversUp = metrics?.active_backends;
  const serversTotal = metrics?.total_backends ?? overview.backends.length;
  const serversDown = overview.backends.filter((b) => b.state === "open").length;

  return (
    <dl className={grid}>
      <Tile
        label={`Requests · ${range}`}
        value={fmtNumber(h.requests)}
        sub={
          <>
            <Delta pct={h.requests_delta_pct} /> vs previous {range}
          </>
        }
      />
      <Tile
        label="Error rate"
        value={h.requests ? errPct.toFixed(1) : "—"}
        unit={h.requests ? "%" : undefined}
        tone={errPct >= 5 ? "down" : errPct >= 1 ? "warn" : undefined}
        sub={`${fmtNumber(h.errors)} of ${fmtNumber(h.requests)} requests`}
      />
      <Tile
        label="p90 first token"
        value={h.ttft_p90_ms == null ? "—" : fmtNumber(Math.round(h.ttft_p90_ms))}
        unit={h.ttft_p90_ms == null ? undefined : "ms"}
        sub={`p50/avg ${h.ttft_p50_ms == null ? "—" : Math.round(h.ttft_p50_ms)}/${
          h.avg_ttft_ms == null ? "—" : Math.round(h.avg_ttft_ms)
        } ms`}
      />
      <Tile
        label="Spend · month"
        value={money(overview.month_cost_usd)}
        sub={
          <>
            Today {today ? money(today.cost_usd) : "—"}
            {monthDelta != null && (
              <>
                {" · "}
                <Delta pct={monthDelta} upIsGood={false} />
              </>
            )}
          </>
        }
      />
      <Tile
        label="Tokens · today"
        value={today ? compact.format(tokTotal) : "—"}
        sub={
          today ? (
            <span className="flex items-center gap-2">
              <span
                className="relative h-1.5 w-14 overflow-hidden bg-chart-3"
                role="img"
                aria-label={`${Math.round(inShare)}% input tokens`}
              >
                <span
                  className="absolute inset-y-0 left-0 bg-chart-1"
                  style={{ width: `${inShare}%` }}
                />
              </span>
              in {compact.format(today.input_tokens)} · out {compact.format(today.output_tokens)}
            </span>
          ) : undefined
        }
      />
      <Tile
        label="Clients · 5 min"
        value={liveClients ?? "—"}
        sub={liveClients ? "Distinct origin IPs" : "No client traffic"}
      />
      <Tile
        label="Model servers"
        value={
          serversUp == null ? (
            fmtNumber(serversTotal)
          ) : (
            <>
              {serversUp}
              <span className="text-sm font-semibold text-ink-muted"> / {serversTotal}</span>
            </>
          )
        }
        tone={serversDown > 0 ? "down" : undefined}
        sub={
          serversDown > 0
            ? `${serversDown} down`
            : serversUp == null
              ? "Circuit breakers closed"
              : "Reachable now"
        }
      />
      <Tile
        label="Models"
        value={fmtNumber(
          metrics?.total_models_available ?? overview.backends.reduce((n, b) => n + b.models, 0),
        )}
        sub="Federated across servers"
      />
    </dl>
  );
}
