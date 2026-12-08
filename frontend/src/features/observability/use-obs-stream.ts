import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { obsLiveQuery } from "@/features/dashboard/fleet";
import { subscribe } from "@/lib/sse";
import type { ObsPayload } from "./types";

export type ObsTransport = "connecting" | "sse" | "polling" | "paused";

/**
 * Pushes /admin/observability/stream frames into the live query cache.
 * After two stream errors it gives up on SSE and reports "polling"; the page then
 * the page's live query then refetches /admin/observability/live every 5 s.
 * Pauses while the tab is hidden.
 */
export function useObsStream(enabled: boolean): ObsTransport {
  const qc = useQueryClient();
  const [transport, setTransport] = useState<ObsTransport>("connecting");

  useEffect(() => {
    if (!enabled) return;
    let stop = () => {};
    let errors = 0;

    const start = () => {
      if (document.hidden) {
        setTransport("paused");
        return;
      }
      errors = 0;
      setTransport("connecting");
      stop = subscribe<ObsPayload>(
        "/admin/observability/stream",
        (d) => {
          errors = 0;
          setTransport("sse");
          qc.setQueryData(obsLiveQuery.queryKey, d);
        },
        (status) => {
          if (status !== "reconnecting") return;
          errors += 1;
          if (errors >= 2) {
            stop();
            setTransport("polling");
          }
        },
      );
    };
    const onVisibility = () => {
      stop();
      start();
    };
    start();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      stop();
    };
  }, [enabled, qc]);

  return transport;
}
