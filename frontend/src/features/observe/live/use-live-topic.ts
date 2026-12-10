import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ObsPayload } from "@/features/observability/types";
import { api } from "@/lib/api";
import {
  applyPatch,
  applySnapshot,
  detectRevisionGap,
  type LivePatch,
  type LiveTopic,
  parseRevision,
} from "./live-reducer";
import { type LiveMode, LiveStatusBadge } from "./live-status-badge";

export { type LiveMode, LiveStatusBadge };

type BufferedFrame =
  | { type: "snapshot"; payload: Partial<ObsPayload>; revision: number | null }
  | { type: "patch"; payload: LivePatch; revision: number | null };

export interface UseLiveTopicOptions {
  enabled?: boolean;
  expectedIntervalMs?: number;
  connectTimeoutMs?: number;
}

export interface UseLiveTopicResult {
  data: ObsPayload | undefined;
  isLoading: boolean;
  isError: boolean;
  mode: LiveMode;
  ageSeconds: number | null;
  refetch: () => Promise<void>;
}

/**
 * Subscribes to `/admin/observability/stream?topics=...` via EventSource with:
 * - rAF batching (buffers incoming SSE events and applies at most once per animation frame)
 * - structural sharing via `applySnapshot` / `applyPatch`
 * - `Last-Event-ID` revision gap detection & automatic `/admin/observability/live` resync
 * - automatic 5 s polling fallback when SSE fails
 * - live `"Updated Ns ago"` age tracking
 */
export function useLiveTopic(
  topics: readonly LiveTopic[],
  options: UseLiveTopicOptions = {},
): UseLiveTopicResult {
  const { enabled = true, expectedIntervalMs = 5_000, connectTimeoutMs = 3_500 } = options;
  const qc = useQueryClient();
  const topicsParam = useMemo(() => [...new Set(topics)].sort().join(","), [topics]);

  const [mode, setMode] = useState<LiveMode>("connecting");
  const [lastUpdatedAt, setLastUpdatedAt] = useState<number | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const bufferRef = useRef<BufferedFrame[]>([]);
  const rafRef = useRef<number | null>(null);
  const lastRevRef = useRef<number | null>(null);
  const resyncingRef = useRef(false);

  const queryKey = useMemo(
    () => ["observability", "live", topicsParam || "all"] as const,
    [topicsParam],
  );
  const liveUrl = useMemo(
    () =>
      topicsParam
        ? `/admin/observability/live?topics=${encodeURIComponent(topicsParam)}`
        : "/admin/observability/live",
    [topicsParam],
  );

  const streamUrl = useMemo(
    () =>
      topicsParam
        ? `/admin/observability/stream?topics=${encodeURIComponent(topicsParam)}`
        : "/admin/observability/stream",
    [topicsParam],
  );

  const resync = useCallback(async () => {
    if (!enabled || resyncingRef.current) return;
    resyncingRef.current = true;
    try {
      const snap = await api<Partial<ObsPayload>>(liveUrl);
      const rev = parseRevision(
        (snap as { rev?: number; revision?: number }).rev ??
          (snap as { revision?: number }).revision,
      );
      if (rev !== null) lastRevRef.current = rev;
      qc.setQueryData<ObsPayload>(queryKey, (prev) => applySnapshot(prev, snap));
      setLastUpdatedAt(Date.now());
    } catch {
      /* keep last cached snapshot; next tick/event will retry */
    } finally {
      resyncingRef.current = false;
    }
  }, [enabled, liveUrl, qc, queryKey]);

  const query = useQuery({
    queryKey,
    queryFn: async () => {
      const snap = await api<Partial<ObsPayload>>(liveUrl);
      const rev = parseRevision(
        (snap as { rev?: number; revision?: number }).rev ??
          (snap as { revision?: number }).revision,
      );
      if (rev !== null) lastRevRef.current = rev;
      const merged = applySnapshot(qc.getQueryData<ObsPayload>(queryKey), snap);
      setLastUpdatedAt(Date.now());
      return merged;
    },
    enabled,
    refetchInterval: mode === "polling" ? 5_000 : false,
    staleTime: 2_000,
  });

  useEffect(() => {
    if (!enabled) return;

    let es: EventSource | null = null;
    let errors = 0;
    let wasOpen = false;
    let connectTimer: number | null = null;

    const clearConnectTimer = () => {
      if (connectTimer !== null) {
        window.clearTimeout(connectTimer);
        connectTimer = null;
      }
    };

    const flush = () => {
      rafRef.current = null;
      const batch = bufferRef.current;
      if (batch.length === 0) return;
      bufferRef.current = [];

      let needsResync = false;
      qc.setQueryData<ObsPayload>(queryKey, (prev) => {
        let next = prev;
        for (const frame of batch) {
          if (frame.type === "snapshot") {
            next = applySnapshot(next, frame.payload);
            if (frame.revision !== null) lastRevRef.current = frame.revision;
          } else {
            if (detectRevisionGap(lastRevRef.current, frame.revision)) {
              needsResync = true;
              break;
            }
            const patched = applyPatch(next, frame.payload);
            if (!patched) {
              needsResync = true;
              break;
            }
            next = patched;
            if (frame.revision !== null) lastRevRef.current = frame.revision;
          }
        }
        return next;
      });
      setLastUpdatedAt(Date.now());
      if (needsResync) void resync();
    };

    const scheduleFlush = () => {
      if (rafRef.current !== null) return;
      rafRef.current = window.requestAnimationFrame(flush);
    };

    const enqueue = (type: "snapshot" | "patch", raw: MessageEvent<string>) => {
      try {
        const parsed = JSON.parse(raw.data) as Partial<ObsPayload> & LivePatch;
        const rev = parseRevision(raw.lastEventId || parsed.rev || parsed.revision);
        bufferRef.current.push(
          type === "snapshot"
            ? { type: "snapshot", payload: parsed, revision: rev }
            : { type: "patch", payload: parsed, revision: rev },
        );
        scheduleFlush();
      } catch {
        /* ignore keep-alive or malformed SSE frames */
      }
    };

    const onSnapshot = (e: Event) => {
      clearConnectTimer();
      errors = 0;
      setMode("sse");
      enqueue("snapshot", e as MessageEvent<string>);
    };
    const onPatch = (e: Event) => {
      clearConnectTimer();
      errors = 0;
      setMode("sse");
      enqueue("patch", e as MessageEvent<string>);
    };
    const onMessage = (e: Event) => {
      clearConnectTimer();
      errors = 0;
      setMode("sse");
      enqueue("snapshot", e as MessageEvent<string>);
    };

    const stopStream = () => {
      clearConnectTimer();
      if (!es) return;
      es.removeEventListener("snapshot", onSnapshot);
      es.removeEventListener("patch", onPatch);
      es.removeEventListener("message", onMessage);
      es.close();
      es = null;
    };

    const startStream = () => {
      if (document.hidden) {
        setMode("paused");
        return;
      }
      if (typeof EventSource === "undefined") {
        setMode("polling");
        return;
      }
      errors = 0;
      wasOpen = false;
      setMode("connecting");
      es = new EventSource(streamUrl, { withCredentials: true });
      connectTimer = window.setTimeout(() => {
        connectTimer = null;
        if (!wasOpen) {
          stopStream();
          setMode("polling");
        }
      }, connectTimeoutMs);
      es.addEventListener("snapshot", onSnapshot);
      es.addEventListener("patch", onPatch);
      es.addEventListener("message", onMessage);
      es.onopen = () => {
        clearConnectTimer();
        errors = 0;
        setMode("sse");
        if (wasOpen) void resync();
        wasOpen = true;
      };
      es.onerror = () => {
        errors += 1;
        if (wasOpen) void resync();
        if (errors >= 2) {
          stopStream();
          setMode("polling");
        }
      };
    };

    const onVisibility = () => {
      stopStream();
      if (rafRef.current !== null) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      bufferRef.current = [];
      startStream();
      if (!document.hidden) void resync();
    };

    startStream();
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      stopStream();
      if (rafRef.current !== null) {
        window.cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      bufferRef.current = [];
    };
  }, [connectTimeoutMs, enabled, qc, queryKey, resync, streamUrl]);

  useEffect(() => {
    if (!enabled || lastUpdatedAt === null) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 1_000);
    return () => window.clearInterval(id);
  }, [enabled, lastUpdatedAt]);

  const ageSeconds =
    lastUpdatedAt === null ? null : Math.max(0, Math.floor((nowMs - lastUpdatedAt) / 1000));

  return {
    data: query.data as ObsPayload | undefined,
    isLoading: query.isLoading,
    isError: query.isError,
    mode,
    ageSeconds: ageSeconds !== null && expectedIntervalMs >= 0 ? ageSeconds : null,
    refetch: resync,
  };
}
