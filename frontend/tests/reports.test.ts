import { describe, expect, it } from "vitest";
import {
  customReady,
  fmtPeriod,
  fmtRate,
  fmtToks,
  memToUnit,
  pinTime,
  reportParams,
} from "@/features/reports/logic";
import type { ReportMem } from "@/features/reports/types";

const mem = (mib: number | null): ReportMem => ({
  mib,
  gib: mib == null ? null : mib / 1024,
  label: mib == null ? "—" : `${mib} MiB`,
});

describe("reports logic", () => {
  it("sends start/end only for the custom range", () => {
    const preset = reportParams({ range: "7d", start: "2026-01-01", end: "2026-01-02" });
    expect(preset.toString()).toBe("range=7d");
    const custom = reportParams({ range: "custom", start: "2026-01-01T08:00", end: "2026-01-02" });
    expect(custom.get("start")).toBe("2026-01-01T08:00");
    expect(custom.get("end")).toBe("2026-01-02");
  });

  it("pinTime joins date and clock, date-only stays date-only", () => {
    expect(pinTime("2026-05-01")).toBe("2026-05-01");
    expect(pinTime("")).toBeUndefined();
    expect(pinTime("", "09:30")).toBeUndefined();
  });

  // The clock inputs hold local wall time; the backend only understands naive
  // UTC, so a half-hour/5.5-hour zone used to shift every custom range. Asserted
  // against the runner's own zone so the suite passes wherever it runs.
  const utcBound = (year: number, month: number, day: number, hh: number, mm: number) => {
    const d = new Date(year, month - 1, day, hh, mm);
    const p = (n: number) => String(n).padStart(2, "0");
    return `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())}T${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`;
  };

  it("pinTime converts the local clock into the naive-UTC bound", () => {
    expect(pinTime("2026-05-01", "09:30")).toBe(utcBound(2026, 5, 1, 9, 30));
    expect(pinTime("2026-12-16", "23:45")).toBe(utcBound(2026, 12, 16, 23, 45));
  });

  it("custom range is ready only with two different bounds", () => {
    expect(customReady("2026-05-01", "", "00:00", "00:00").ready).toBe(false);
    const ok = customReady("2026-05-01", "2026-05-02", "08:00", "09:00");
    expect(ok).toEqual({
      start: utcBound(2026, 5, 1, 8, 0),
      end: utcBound(2026, 5, 2, 9, 0),
      ready: true,
    });
    expect(customReady("2026-05-01", "2026-05-01", "08:00", "08:00").ready).toBe(false);
  });

  it("converts stored MiB into every memory unit", () => {
    expect(memToUnit(mem(4096), "mib")).toBe("4,096 MiB");
    expect(memToUnit(mem(4096), "gib")).toBe("4.00 GiB");
    expect(memToUnit(mem(1024), "gb")).toBe("1.07 GB");
    expect(memToUnit(mem(null), "gb")).toBe("—");
  });

  it("formats fraction error rates as percents", () => {
    expect(fmtRate(0.0234)).toBe("2.34%");
    expect(fmtRate(0.5)).toBe("50.0%");
    expect(fmtRate(null)).toBe("—");
  });

  it("compacts token counts", () => {
    expect(fmtToks(999)).toBe("999");
    expect(fmtToks(1_500)).toBe("1.5k");
    expect(fmtToks(2_400_000)).toBe("2.40M");
    expect(fmtToks(3_200_000_000)).toBe("3.20B");
  });

  it("renders naive-UTC period stamps", () => {
    expect(fmtPeriod("2026-05-01T09:30:00")).toContain("2026");
    expect(fmtPeriod(null)).toBe("—");
  });
});
