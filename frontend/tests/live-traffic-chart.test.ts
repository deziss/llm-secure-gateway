import { describe, expect, it } from "vitest";
import type { LiveTrafficPoint } from "@/features/dashboard/api";
import { liveTrafficLabel } from "@/features/dashboard/charts";

const minute = 1_765_890_000; // 2025-12-16T06:20:00Z
const point = (over: Partial<LiveTrafficPoint> = {}): LiveTrafficPoint => ({
  minute,
  label: "06:20",
  count: 3,
  ...over,
});

describe("live traffic axis labels", () => {
  // The label must be the operator's own clock: the backend used to stamp
  // container-local (UTC) times, so an IST dashboard read 06:20 at 11:50.
  it("renders the bucket minute in the viewer's own time zone", () => {
    const expect_ = new Intl.DateTimeFormat(undefined, {
      hourCycle: "h23",
      hour: "2-digit",
      minute: "2-digit",
    }).format(new Date(minute * 1000));
    expect(liveTrafficLabel(point())).toBe(expect_);
  });

  it("falls back to the UTC label only when a frame has no minute", () => {
    expect(liveTrafficLabel(point({ minute: 0 }))).toBe("06:20");
    expect(liveTrafficLabel(undefined)).toBe("");
  });
});
