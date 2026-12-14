import { act, renderHook } from "@testing-library/react";
import { LIVE_WINDOW_S, mergeLiveWindow, useLiveSeries } from "@/features/observability/api";

interface Pt {
  timestamp: string;
  requests: number;
  errors: number;
  tokens: number;
  rps: number;
  tok_s: number;
  ttft_p50_ms: number | null;
  itl_ms: number | null;
  server_running: number | null;
  server_waiting: number | null;
  kv_cache_pct: number | null;
}

const T0 = Date.parse("2026-01-01T00:00:00Z") / 1000;
const ts = (iso: string) => Date.parse(iso) / 1000;
const only = <T>(a: readonly T[], i: number): T => {
  const v = a[i];
  if (v === undefined) throw new Error(`missing point ${i}`);
  return v;
};
const at = (sec: number) => new Date((T0 + sec) * 1000).toISOString().replace(/\.\d+Z$/, "");

const pt = (sec: number, over: Partial<Pt> = {}): Pt => ({
  timestamp: at(sec),
  requests: 0,
  errors: 0,
  tokens: 0,
  rps: 0,
  tok_s: 0,
  ttft_p50_ms: null,
  itl_ms: null,
  server_running: null,
  server_waiting: null,
  kv_cache_pct: null,
  ...over,
});

describe("mergeLiveWindow", () => {
  test("an emptier reply cannot blank seconds already drawn", () => {
    const seen = [pt(10, { requests: 1, rps: 1 }), pt(11, { requests: 2, rps: 2 })];
    const empty = [pt(10), pt(11), pt(12)];
    const out = mergeLiveWindow(seen, empty, ts);
    expect(out.map((p) => p.requests)).toEqual([1, 2, 0]);
    expect(only(out, out.length - 1).timestamp).toBe(at(12));
  });

  test("counts keep their maximum, a live second only ever grows", () => {
    const first = [pt(10, { requests: 1, tokens: 40, tok_s: 40 })];
    const restated = [pt(10, { requests: 1, tokens: 10, tok_s: 10 })];
    const grown = [pt(10, { requests: 2, tokens: 55, tok_s: 55 })];
    let acc = mergeLiveWindow([], first, ts);
    acc = mergeLiveWindow(acc, restated, ts);
    expect(only(acc, 0).tokens).toBe(40);
    acc = mergeLiveWindow(acc, grown, ts);
    expect(only(acc, 0).requests).toBe(2);
    expect(only(acc, 0).tokens).toBe(55);
  });

  test("null latencies and gauges keep the last non-null value", () => {
    const a = [pt(5, { ttft_p50_ms: 100, itl_ms: 9, server_running: 2, kv_cache_pct: 33 })];
    const b = [pt(5)];
    const out = mergeLiveWindow(a, b, ts);
    expect(only(out, 0).ttft_p50_ms).toBe(100);
    expect(only(out, 0).itl_ms).toBe(9);
    expect(only(out, 0).server_running).toBe(2);
    expect(only(out, 0).kv_cache_pct).toBe(33);
  });

  test("non-null values from the new reply win", () => {
    const a = [pt(5, { ttft_p50_ms: 100, kv_cache_pct: 33 })];
    const b = [pt(5, { ttft_p50_ms: 250, kv_cache_pct: 41 })];
    const out = mergeLiveWindow(a, b, ts);
    expect(only(out, 0).ttft_p50_ms).toBe(250);
    expect(only(out, 0).kv_cache_pct).toBe(41);
  });

  test("the window is trimmed to LIVE_WINDOW_S around the newest point", () => {
    const prev = [pt(1)];
    const next = Array.from({ length: 60 }, (_, i) => pt(30 + i));
    const out = mergeLiveWindow(prev, next, ts);
    // Newest is 89, so only seconds newer than 89 - LIVE_WINDOW_S survive; second 1 is gone.
    expect(only(out, 0).timestamp).toBe(at(60));
    expect(only(out, out.length - 1).timestamp).toBe(at(89));
    expect(out.length).toBe(LIVE_WINDOW_S);
  });
});

describe("useLiveSeries", () => {
  test("merges across polls and never blanks", () => {
    const r1 = renderHook(({ pts }: { pts: Pt[] }) => useLiveSeries(pts, true, "s/m/1s", ts), {
      initialProps: { pts: [pt(1, { requests: 1, rps: 1 }), pt(2, { requests: 1, rps: 1 })] },
    });
    expect(r1.result.current.map((p) => p.requests)).toEqual([1, 1]);

    r1.rerender({ pts: [pt(1), pt(2), pt(3)] });
    expect(r1.result.current.map((p) => p.requests)).toEqual([1, 1, 0]);
  });

  test("a double invocation with the same input does not inflate counts", () => {
    const pts = [pt(1, { requests: 3, rps: 3, tokens: 9 })];
    const r = renderHook(({ p }: { p: Pt[] }) => useLiveSeries(p, true, "s/m/1s", ts), {
      initialProps: { p: pts },
    });
    const first = r.result.current;
    act(() => r.rerender({ p: [...pts] })); // new array object, same values
    expect(r.result.current.map((p) => p.requests)).toEqual([3]);
    expect(r.result.current.map((p) => p.tokens)).toEqual([9]);
    expect(first).toHaveLength(1);
  });

  test("switching identity (server/model/timeframe) resets the window", () => {
    const r = renderHook(
      ({ pts, id }: { pts: Pt[]; id: string }) => useLiveSeries(pts, true, id, ts),
      { initialProps: { pts: [pt(1, { requests: 5 })], id: "a/m/1s" } },
    );
    r.rerender({ pts: [pt(2)], id: "b/m/1s" });
    expect(r.result.current.map((p) => p.requests)).toEqual([0]); // second 1 dropped: new window
    expect(r.result.current.map((p) => p.timestamp)).toEqual([at(2)]);
  });

  test("inactive (stored ranges) passes the series through untouched", () => {
    const many = Array.from({ length: 120 }, (_, i) => pt(i, { requests: 1 }));
    const r = renderHook(({ p }: { p: Pt[] }) => useLiveSeries(p, false, "s/m/1h", ts), {
      initialProps: { p: many },
    });
    expect(r.result.current).toHaveLength(120);
  });
});
