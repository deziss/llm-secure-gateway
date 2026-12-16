import { useMemo } from "react";
import type { AlignedData } from "uplot";
import { axis, barsPath, smoothPath, token, UPlotChart } from "@/components/chart/uplot-chart";
import { parseUtc } from "@/lib/format";
import type { LiveTrafficPoint, Spend, Traffic } from "./api";

const ts = (iso: string) => (parseUtc(iso)?.getTime() ?? 0) / 1000;

/** Requests as bars (left axis) and p90 TTFT as a line (right axis). */
export function TelemetryChart({ traffic, height = 240 }: { traffic: Traffic; height?: number }) {
  const data = useMemo<AlignedData>(
    () => [
      traffic.hourly.map((b) => ts(b.timestamp)),
      traffic.hourly.map((b) => b.requests),
      traffic.hourly.map((b) => b.errors),
      traffic.hourly.map((b) => b.ttft_p90_ms),
    ],
    [traffic],
  );
  return (
    <UPlotChart
      data={data}
      height={height}
      label={`Requests, errors and p90 time to first token over the last ${traffic.range}`}
      build={() => ({
        legend: { show: true, live: true },
        cursor: { points: { show: false } },
        scales: { x: { time: true }, ms: { range: (_u, _min, max) => [0, Math.max(max ?? 0, 1)] } },
        axes: [
          axis(),
          axis({ size: 48 }),
          axis({
            scale: "ms",
            side: 1,
            size: 56,
            grid: { show: false },
            values: (_u, v) => v.map((n) => `${n} ms`),
          }),
        ],
        series: [
          {},
          {
            label: "Requests",
            fill: token("chart-1"),
            stroke: token("chart-1"),
            paths: barsPath,
            points: { show: false },
          },
          {
            label: "Errors",
            fill: token("down"),
            stroke: token("down"),
            paths: barsPath,
            points: { show: false },
          },
          {
            label: "p90 TTFT",
            scale: "ms",
            stroke: token("ink-muted"),
            width: 2,
            paths: smoothPath,
            points: { show: false },
            spanGaps: true,
            value: (_u, v) => (v == null ? "—" : `${Math.round(v)} ms`),
          },
        ],
      })}
    />
  );
}

// h23 keeps the compact "06:20" form of the old labels, now read off the
// viewer's clock instead of the container's.
const minuteFmt = new Intl.DateTimeFormat(undefined, {
  hourCycle: "h23",
  hour: "2-digit",
  minute: "2-digit",
});

/**
 * Axis label for one live-traffic minute bucket. `minute` is epoch seconds, so
 * `toLocaleString` lands in the viewer's zone; the UTC `label` is only used if
 * an older backend frame has no `minute`.
 */
export function liveTrafficLabel(p: LiveTrafficPoint | undefined): string {
  if (!p) return "";
  return p.minute ? minuteFmt.format(new Date(p.minute * 1000)) : (p.label ?? "");
}

export function LiveTrafficChart({
  points,
  height = 180,
}: {
  points: LiveTrafficPoint[];
  height?: number;
}) {
  const data = useMemo<AlignedData>(
    () => [points.map((_, i) => i), points.map((p) => p.count)],
    [points],
  );
  return (
    <UPlotChart
      data={data}
      height={height}
      label={`Requests per minute, last 15 minutes. Latest: ${points.at(-1)?.count ?? 0}`}
      build={() => ({
        legend: { show: false },
        cursor: { points: { show: false } },
        scales: { x: { time: false } },
        axes: [
          // Fixed index spacing (not a time scale) keeps empty minutes visible;
          // the label itself comes from each bucket's own timestamp.
          axis({ values: (_u, v) => v.map((i) => liveTrafficLabel(points[i])) }),
          axis({ size: 36 }),
        ],
        series: [
          {},
          {
            label: "Requests / min",
            stroke: token("chart-1"),
            width: 2,
            fill: `color-mix(in oklab, ${token("chart-1")} 18%, transparent)`,
            paths: smoothPath,
            points: { show: false },
          },
        ],
      })}
    />
  );
}

export function SpendChart({ daily }: { daily: Spend["daily"] }) {
  const data = useMemo<AlignedData>(
    () => [daily.map((d) => ts(`${d.date}T12:00:00Z`)), daily.map((d) => d.cost_usd)],
    [daily],
  );
  return (
    <UPlotChart
      data={data}
      height={200}
      label="Daily spend over the last 14 days"
      build={() => ({
        legend: { show: true, live: true },
        cursor: { points: { show: false } },
        scales: { x: { time: true } },
        axes: [axis(), axis({ size: 56, values: (_u, v) => v.map((n) => `$${n.toFixed(2)}`) })],
        series: [
          {},
          {
            label: "Spend",
            fill: token("chart-1"),
            stroke: token("chart-1"),
            paths: barsPath,
            points: { show: false },
            value: (_u, v) => (v == null ? "—" : `$${v.toFixed(2)}`),
          },
        ],
      })}
    />
  );
}
