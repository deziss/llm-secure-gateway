import { decisionHealth, hoursFor, metaSummary, rangeLabel } from "@/features/audit/audit-logic";

describe("audit logic", () => {
  it("maps the time filter to hours, with all-time as no limit", () => {
    expect(hoursFor("1h")).toBe(1);
    expect(hoursFor("30d")).toBe(720);
    expect(hoursFor("all")).toBeNull();
    expect(hoursFor("bogus")).toBe(24);
  });

  it("labels the footer range", () => {
    expect(rangeLabel(0, 50, 120)).toBe("1–50 of 120 events");
    expect(rangeLabel(50, 20, 70)).toBe("51–70 of 70 events");
    expect(rangeLabel(0, 0, 0)).toBe("");
  });

  it("summarises the first two metadata keys", () => {
    expect(metaSummary({})).toEqual({ head: "", more: false });
    expect(metaSummary({ a: 1, b: "x" })).toEqual({ head: "a: 1 · b: x", more: false });
    expect(metaSummary({ a: 1, b: 2, c: 3 }).more).toBe(true);
  });

  it("maps decisions to health", () => {
    expect(decisionHealth("allow")).toBe("ok");
    expect(decisionHealth("deny")).toBe("down");
    expect(decisionHealth("error")).toBe("warn");
  });
});
