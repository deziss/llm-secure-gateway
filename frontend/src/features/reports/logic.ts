import type { ReportFilters, ReportMem, ReportRange } from "./types";

const pad2 = (n: number) => String(n).padStart(2, "0");

/** Local-time YYYY-MM-DD, for prefilling the custom date inputs. */
export function toDateInput(d: Date): string {
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}

/** Local-time HH:MM, for prefilling the custom clock inputs. */
export function toTimeInput(d: Date): string {
  return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

/**
 * Combine a date and optional clock input into the naive-UTC string the backend
 * parses. Date-only stays date-only (the backend reads an end date as end-of-day).
 */
export function pinTime(date: string, time?: string): string | undefined {
  if (!date) return undefined;
  const day = date.slice(0, 10);
  if (!time) return day;
  return `${day}T${time.slice(0, 5)}`;
}

/** What the query client / requests actually send for a filter set. */
export function reportParams(f: ReportFilters): URLSearchParams {
  const p = new URLSearchParams({ range: f.range });
  if (f.range === "custom") {
    if (f.start) p.set("start", f.start);
    if (f.end) p.set("end", f.end);
  }
  return p;
}

/** Custom is only queried once both bounds exist and differ. */
export function customReady(start: string, end: string, startClock: string, endClock: string) {
  const s = pinTime(start, startClock);
  const e = pinTime(end, endClock);
  return { start: s, end: e, ready: Boolean(s && e && s !== e) };
}

export const RANGE_OPTIONS: readonly { value: ReportRange; label: string }[] = [
  { value: "1h", label: "1 h" },
  { value: "24h", label: "24 h" },
  { value: "7d", label: "7 d" },
  { value: "30d", label: "30 d" },
  { value: "custom", label: "Custom" },
];

/** Memory in MB (SI) from the MiB the rollups store — the user asked for mb|gb. */
export function memToUnit(m: ReportMem, unit: "mib" | "gb" | "gib"): string {
  if (m.mib == null) return "—";
  if (unit === "mib") return `${Math.round(m.mib).toLocaleString()} MiB`;
  if (unit === "gb") return `${((m.mib * 1.048576) / 1000).toFixed(2)} GB`;
  return `${(m.mib / 1024).toFixed(2)} GiB`;
}

/** error_rate arrives as a 0..1 fraction. */
export const fmtRate = (v: number | null | undefined) =>
  v == null ? "—" : `${(v * 100).toFixed(v >= 0.1 ? 1 : 2)}%`;

export function fmtToks(n: number | null | undefined): string {
  if (n == null) return "—";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(Math.round(n));
}

/** "2026-05-01T09:30:00" (naive UTC) -> short local datetime for the header. */
export function fmtPeriod(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
