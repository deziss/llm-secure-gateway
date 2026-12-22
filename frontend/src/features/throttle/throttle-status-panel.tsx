import { useQuery } from "@tanstack/react-query";
import { Activity, AlertTriangle, Clock, Gauge, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { cn } from "@/lib/cn";
import {
  type ThrottleForecastResponse,
  type ThrottleMode,
  type ThrottleTargetStatus,
  throttleStatusQuery,
} from "./api";

const MODE_BADGE: Record<ThrottleMode, { health: Health; label: string }> = {
  off: { health: "idle", label: "Off" },
  observe: { health: "warn", label: "Observe" },
  queue: { health: "ok", label: "Queue" },
  throttle_and_fallback: { health: "ok", label: "Throttle & fallback" },
};

/** Accepts either 0..1 ratio or 0..100 percentage and clamps to [0, 100]. */
function toPercent(raw: number | null | undefined): number | null {
  if (raw === null || raw === undefined || !Number.isFinite(raw)) return null;
  const pct = raw > 0 && raw <= 1 ? raw * 100 : raw;
  return Math.max(0, Math.min(100, Math.round(pct)));
}

function pressureTone(pct: number): "ok" | "warn" | "down" {
  if (pct >= 80) return "down";
  if (pct >= 50) return "warn";
  return "ok";
}

function formatPct(raw: number | null | undefined): string {
  const pct = toPercent(raw);
  return pct === null ? "—" : `${pct}%`;
}

function PressureBar({ value, label }: { value: number | null | undefined; label: string }) {
  const pct = toPercent(value);
  if (pct === null) {
    return <span className="readout text-caption text-ink-faint">—</span>;
  }
  const tone = pressureTone(pct);
  const fillClass = tone === "down" ? "bg-down" : tone === "warn" ? "bg-warn" : "bg-ok";
  const textClass = tone === "down" ? "text-down" : tone === "warn" ? "text-warn" : "text-ok";
  return (
    <div className="flex min-w-28 items-center gap-2">
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct}
        className="h-2 flex-1 overflow-hidden rounded-full bg-inset"
      >
        <div
          className={cn("h-full rounded-full transition-[width] duration-300", fillClass)}
          style={{ width: `${pct}%` }}
        />
      </div>
      <span className={cn("readout w-9 text-right text-caption font-semibold", textClass)}>
        {pct}%
      </span>
    </div>
  );
}

function ForecastMetrics({ forecast }: { forecast: ThrottleForecastResponse }) {
  const horizon = forecast.horizon_s ?? 30;
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-caption text-ink-muted">
      <span className="font-medium text-ink">{horizon}s forecast</span>
      <span>
        Pressure <span className="readout text-ink">{formatPct(forecast.pressure_score)}</span>
      </span>
      <span>
        KV <span className="readout text-ink">{formatPct(forecast.kv_cache_pct)}</span>
      </span>
      <span>
        VRAM <span className="readout text-ink">{formatPct(forecast.vram_pct)}</span>
      </span>
      <span>
        Util <span className="readout text-ink">{formatPct(forecast.util_pct)}</span>
      </span>
    </div>
  );
}

function TargetRow({ target }: { target: ThrottleTargetStatus }) {
  const pressurePct = toPercent(target.pressure_score) ?? 0;
  const tone = pressureTone(pressurePct);
  return (
    <div className="grid gap-3 rounded-control border border-hairline bg-inset/50 p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="readout truncate text-sm font-semibold text-ink">
              {target.backend}
            </span>
            <span className="text-ink-faint">/</span>
            <span className="readout truncate text-sm text-ink-muted">{target.model}</span>
            {target.throttled && <Badge tone={tone === "down" ? "down" : "warn"}>throttled</Badge>}
          </div>
          {target.reason && <p className="mt-0.5 text-caption text-ink-muted">{target.reason}</p>}
        </div>

        <div className="flex flex-wrap items-center gap-4 text-caption">
          <div>
            <span className="text-ink-faint">Limit </span>
            <span className="readout font-semibold text-ink">{target.adaptive_limit}</span>
          </div>
          <div>
            <span className="text-ink-faint">Inflight </span>
            <span className="readout font-semibold text-ink">{target.inflight}</span>
          </div>
          <div>
            <span className="text-ink-faint">Queued </span>
            <span
              className={cn("readout font-semibold", target.queued > 0 ? "text-warn" : "text-ink")}
            >
              {target.queued}
            </span>
          </div>
        </div>
      </div>

      <div className="grid gap-2 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center">
        <PressureBar
          value={target.pressure_score}
          label={`Pressure for ${target.backend} ${target.model}`}
        />
        <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-micro text-ink-muted">
          {target.kv_cache_pct != null && (
            <span>
              KV <span className="readout text-ink">{formatPct(target.kv_cache_pct)}</span>
            </span>
          )}
          {target.vram_pct != null && (
            <span>
              VRAM <span className="readout text-ink">{formatPct(target.vram_pct)}</span>
            </span>
          )}
          {target.util_pct != null && (
            <span>
              Util <span className="readout text-ink">{formatPct(target.util_pct)}</span>
            </span>
          )}
          {target.temp_c != null && (
            <span>
              Temp <span className="readout text-ink">{Math.round(target.temp_c)}°C</span>
            </span>
          )}
        </div>
      </div>

      {target.forecast && (
        <div className="border-t border-hairline pt-2">
          <ForecastMetrics forecast={target.forecast} />
          {target.forecast.seasonal_note && (
            <p className="mt-1 flex items-center gap-1.5 text-micro text-ink-faint">
              <Clock className="size-3 shrink-0" aria-hidden />
              <span>{target.forecast.seasonal_note}</span>
            </p>
          )}
        </div>
      )}
    </div>
  );
}

/**
 * Compact live observability view for adaptive throttling & pressure forecasting.
 * Refreshes every 10s via `throttleStatusQuery`.
 */
export function ThrottleStatusPanel({ embedded = false }: { embedded?: boolean }) {
  const statusQ = useQuery(throttleStatusQuery);
  const data = statusQ.data;
  const modeInfo = MODE_BADGE[data?.mode ?? "off"];
  const targets = data?.targets ?? [];

  const totalInflight =
    data?.total_inflight ?? targets.reduce((sum, t) => sum + (t.inflight ?? 0), 0);
  const totalQueued = data?.total_queued ?? targets.reduce((sum, t) => sum + (t.queued ?? 0), 0);
  const peakPressure =
    data?.overall_pressure ??
    (targets.length > 0 ? Math.max(...targets.map((t) => toPercent(t.pressure_score) ?? 0)) : null);

  const seasonalNote =
    data?.seasonal_note ??
    data?.forecast?.seasonal_note ??
    (data?.forecast?.seasonal_baseline != null
      ? `Seasonal baseline pressure: ${formatPct(data.forecast.seasonal_baseline)}${
          data.forecast.seasonal_samples != null
            ? ` (${data.forecast.seasonal_samples} samples)`
            : ""
        }.`
      : null);

  const body = statusQ.isPending ? (
    <div className="grid gap-2">
      <Skeleton className="h-10 w-full" />
      <Skeleton className="h-20 w-full" />
    </div>
  ) : statusQ.isError ? (
    <div className="flex items-start gap-2 rounded-control border border-hairline bg-inset/50 p-3 text-caption text-ink-muted">
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warn" aria-hidden />
      <div className="min-w-0">
        <p className="font-medium text-ink">Live throttling telemetry unavailable</p>
        <p className="mt-0.5">
          {statusQ.error instanceof Error
            ? statusQ.error.message
            : "Could not read /admin/throttle/status."}
        </p>
      </div>
    </div>
  ) : targets.length === 0 && !data?.forecast ? (
    <EmptyState icon={<Gauge aria-hidden />} title="No live throttling data yet">
      Active backend concurrency limits, pressure scores, and 30 s forecasts will appear here once
      requests flow through the gateway.
    </EmptyState>
  ) : (
    <div className="space-y-3">
      <div className="grid gap-3 rounded-control border border-hairline bg-inset/30 p-3 sm:grid-cols-4">
        <div>
          <p className="sign text-ink-faint">Mode</p>
          <div className="mt-1">
            <StatusBadge health={modeInfo.health} label={modeInfo.label} />
          </div>
        </div>
        <div>
          <p className="sign text-ink-faint">Inflight</p>
          <p className="readout mt-0.5 text-lg font-bold text-ink">{totalInflight}</p>
        </div>
        <div>
          <p className="sign text-ink-faint">Queued</p>
          <p
            className={cn(
              "readout mt-0.5 text-lg font-bold",
              totalQueued > 0 ? "text-warn" : "text-ink",
            )}
          >
            {totalQueued}
          </p>
        </div>
        <div>
          <p className="sign text-ink-faint">Pressure</p>
          <div className="mt-1.5">
            <PressureBar value={peakPressure} label="Overall pressure" />
          </div>
        </div>
      </div>

      {data?.forecast && (
        <div className="rounded-control border border-hairline bg-inset/30 px-3 py-2">
          <ForecastMetrics forecast={data.forecast} />
        </div>
      )}

      {targets.length > 0 && (
        <div className="grid gap-2">
          {targets.map((target) => (
            <TargetRow key={`${target.backend}::${target.model}`} target={target} />
          ))}
        </div>
      )}

      {seasonalNote && (
        <div className="flex items-start gap-2 rounded-control border border-hairline bg-inset/30 px-3 py-2 text-caption text-ink-muted">
          <Clock className="mt-0.5 size-3.5 shrink-0 text-accent-fg" aria-hidden />
          <span>{seasonalNote}</span>
        </div>
      )}
    </div>
  );

  if (embedded) {
    return (
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Activity className="size-4 text-accent-fg" aria-hidden />
            <span className="text-sm font-medium text-ink">Live status</span>
            {data && <StatusBadge health={modeInfo.health} label={modeInfo.label} />}
          </div>
          <Button
            variant="ghost"
            size="sm"
            loading={statusQ.isFetching}
            onClick={() => void statusQ.refetch()}
          >
            <RefreshCw className="size-3.5" aria-hidden />
            Refresh
          </Button>
        </div>
        {body}
      </div>
    );
  }

  return (
    <Panel>
      <PanelHeader
        icon={<Activity aria-hidden />}
        title="Adaptive throttling status"
        description="Live per-(backend, model) limits, queues, pressure scores, and 30 s forecasts (refreshes every 10 s)."
        actions={
          <>
            {data && <StatusBadge health={modeInfo.health} label={modeInfo.label} />}
            <Button
              variant="ghost"
              size="sm"
              aria-label="Refresh throttle status"
              loading={statusQ.isFetching}
              onClick={() => void statusQ.refetch()}
            >
              <RefreshCw className="size-3.5" aria-hidden />
            </Button>
          </>
        }
      />
      <div className="p-4">{body}</div>
    </Panel>
  );
}
