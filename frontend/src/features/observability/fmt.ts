/** Byte and duration formatting for the observability tables. */
const dash = "—";

export function fmtBytes(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return dash;
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let v = n;
  let i = 0;
  while (Math.abs(v) >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}

/** Input is MiB, as reported by the GPU agents. */
export const fmtMiB = (n: number | null | undefined) =>
  n == null ? dash : fmtBytes(n * 1024 * 1024);

export function fmtUptime(s: number | null | undefined): string {
  if (s == null || !Number.isFinite(s)) return dash;
  const d = Math.floor(s / 86_400);
  const h = Math.floor((s % 86_400) / 3_600);
  const m = Math.floor((s % 3_600) / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

export const fmtFixed = (n: number | null | undefined, digits = 1, unit = "") =>
  n == null || !Number.isFinite(n) ? dash : `${n.toFixed(digits)}${unit}`;

export const fmtPctOr = (n: number | null | undefined, digits = 0) =>
  n == null || !Number.isFinite(n) ? dash : `${n.toFixed(digits)}%`;

export const dashOr = (v: string | number | null | undefined) =>
  v == null || v === "" ? dash : String(v);
