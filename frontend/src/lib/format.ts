const nf = new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 });
const money = new Intl.NumberFormat(undefined, { style: "currency", currency: "USD" });

export const fmtNumber = (n: number | null | undefined) => (n == null ? "—" : nf.format(n));
export const fmtMoney = (n: number | null | undefined) => (n == null ? "—" : money.format(n));
export const fmtMs = (n: number | null | undefined) => (n == null ? "—" : `${nf.format(n)} ms`);
export const fmtPct = (n: number | null | undefined) => (n == null ? "—" : `${nf.format(n)}%`);

/** Backend timestamps are UTC, sometimes without a zone suffix. */
export function parseUtc(value: string | number | Date | null | undefined): Date | null {
  if (value == null || value === "") return null;
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  if (typeof value === "number") return new Date(value < 1e12 ? value * 1000 : value);
  const iso = /[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto", style: "short" });

/** "4 min ago" style age, used for every live readout. */
export function fmtAge(value: Parameters<typeof parseUtc>[0], now = Date.now()): string {
  const d = parseUtc(value);
  if (!d) return "—";
  const s = Math.round((d.getTime() - now) / 1000);
  const abs = Math.abs(s);
  if (abs < 60) return rtf.format(s, "second");
  if (abs < 3600) return rtf.format(Math.round(s / 60), "minute");
  if (abs < 86400) return rtf.format(Math.round(s / 3600), "hour");
  return rtf.format(Math.round(s / 86400), "day");
}
