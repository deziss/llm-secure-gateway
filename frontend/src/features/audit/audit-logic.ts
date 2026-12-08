export const PAGE_SIZE = 50;

export const HOUR_OPTIONS = [
  { value: "1h", label: "Last hour", hours: 1 },
  { value: "24h", label: "Last 24 hours", hours: 24 },
  { value: "7d", label: "Last 7 days", hours: 168 },
  { value: "30d", label: "Last 30 days", hours: 720 },
  { value: "all", label: "All time", hours: null },
] as const;

export const DECISION_OPTIONS = [
  { value: "", label: "Any decision" },
  { value: "allow", label: "Allowed" },
  { value: "deny", label: "Denied" },
  { value: "error", label: "Error" },
] as const;

/** Hours for the API, or null for "all time". Unknown values fall back to 24 h. */
export function hoursFor(value: string): number | null {
  const opt = HOUR_OPTIONS.find((h) => h.value === value);
  return opt ? opt.hours : 24;
}

/** "1–50 of 1,204 events" for the footer. Empty when there is nothing. */
export function rangeLabel(skip: number, shown: number, total: number): string {
  if (total === 0 || shown === 0) return "";
  const nf = new Intl.NumberFormat();
  return `${nf.format(skip + 1)}–${nf.format(skip + shown)} of ${nf.format(total)} events`;
}

/** First two metadata keys as a one-line summary, the rest behind a disclosure. */
export function metaSummary(meta: Record<string, unknown>): { head: string; more: boolean } {
  const keys = Object.keys(meta);
  if (keys.length === 0) return { head: "", more: false };
  const head = keys
    .slice(0, 2)
    .map((k) => `${k}: ${String(meta[k]).slice(0, 40)}`)
    .join(" · ");
  return { head, more: keys.length > 2 };
}

export function decisionHealth(d: string): "ok" | "down" | "warn" | "unknown" {
  if (d === "allow") return "ok";
  if (d === "deny") return "down";
  if (d === "error") return "warn";
  return "unknown";
}

export function decisionLabel(d: string): string {
  if (d === "allow") return "Allowed";
  if (d === "deny") return "Denied";
  if (d === "error") return "Error";
  return d || "Unknown";
}
