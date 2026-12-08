import { useCallback, useEffect, useState } from "react";
import { type HealthResult, probeHealth } from "./api";

export type HealthView =
  | { phase: "checking" }
  | { phase: "online"; result: HealthResult }
  | { phase: "offline"; result?: HealthResult; error?: string };

/** Legacy page probed at most three servers at a time. */
const CONCURRENCY = 3;

async function probe(name: string): Promise<HealthView> {
  try {
    const result = await probeHealth(name);
    return result.status === "healthy" ? { phase: "online", result } : { phase: "offline", result };
  } catch (err) {
    const timedOut =
      err instanceof DOMException && (err.name === "TimeoutError" || err.name === "AbortError");
    return {
      phase: "offline",
      error: timedOut
        ? "No answer within 8 seconds."
        : err instanceof Error
          ? err.message
          : "Unreachable",
    };
  }
}

/**
 * Health for every listed server, probed on load with a small worker pool.
 * `recheck(name)` probes one server again (the Test connection action).
 */
export function useHealth(names: string[]) {
  const [views, setViews] = useState<Record<string, HealthView>>({});
  // Stable string key so the effect only re-runs when the set of names changes.
  const key = names.join("\n");

  useEffect(() => {
    const list = key ? key.split("\n") : [];
    let cancelled = false;
    setViews((prev) => {
      const next: Record<string, HealthView> = {};
      for (const n of list) next[n] = prev[n] ?? { phase: "checking" };
      return next;
    });
    let i = 0;
    const worker = async () => {
      while (!cancelled && i < list.length) {
        const name = list[i++];
        if (name === undefined) return;
        const view = await probe(name);
        if (!cancelled) setViews((prev) => ({ ...prev, [name]: view }));
      }
    };
    void Promise.all(Array.from({ length: Math.min(CONCURRENCY, list.length) }, worker));
    return () => {
      cancelled = true;
    };
  }, [key]);

  const recheck = useCallback(async (name: string) => {
    setViews((prev) => ({ ...prev, [name]: { phase: "checking" } }));
    const view = await probe(name);
    setViews((prev) => ({ ...prev, [name]: view }));
    return view;
  }, []);

  return { views, recheck };
}
