import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { subscribe } from "@/lib/sse";
import type { LiveMetrics } from "./api";

export type Transport = "connecting" | "sse" | "polling" | "paused";

/** One frame per second over SSE; after two stream errors, poll /admin/metrics/live every 5s.
 * Pauses while the tab is hidden (the old dashboard did the same). */
export function useLiveMetrics() {
  const [data, setData] = useState<LiveMetrics>();
  const [transport, setTransport] = useState<Transport>("connecting");
  const [updatedAt, setUpdatedAt] = useState<number>();

  useEffect(() => {
    let stop = () => {};
    let errors = 0;
    let pollTimer: number | undefined;

    const accept = (d: LiveMetrics) => {
      setData(d);
      setUpdatedAt(Date.now());
    };
    const poll = async () => {
      try {
        accept(await api<LiveMetrics>("/admin/metrics/live"));
      } catch {
        /* keep the last frame; next tick retries */
      }
      pollTimer = window.setTimeout(poll, 5000);
    };
    const start = () => {
      if (document.hidden) {
        setTransport("paused");
        return;
      }
      setTransport("connecting");
      stop = subscribe<LiveMetrics>(
        "/admin/metrics/stream",
        (d) => {
          errors = 0;
          setTransport("sse");
          accept(d);
        },
        (status) => {
          if (status !== "reconnecting") return;
          errors += 1;
          if (errors >= 2) {
            stop();
            setTransport("polling");
            void poll();
          }
        },
      );
    };
    const onVisibility = () => {
      stop();
      window.clearTimeout(pollTimer);
      start();
    };
    start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      stop();
      window.clearTimeout(pollTimer);
    };
  }, []);

  return { data, transport, updatedAt };
}
