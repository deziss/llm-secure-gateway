import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useLiveTopic } from "@/features/observe/live/use-live-topic";

vi.mock("@/lib/api", () => ({
  api: vi.fn().mockResolvedValue({
    instance: "inst-1",
    scope: "replica",
    replicas: [],
    models: [],
    servers: [],
    groups: [],
    generated_at: "2026-12-09T00:00:00Z",
    rev: 1,
  }),
}));

class StallingEventSource {
  static instances: StallingEventSource[] = [];
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  private listeners = new Map<string, Array<(e: Event) => void>>();

  constructor(public url: string) {
    StallingEventSource.instances.push(this);
  }

  addEventListener(type: string, cb: (e: Event) => void) {
    const list = this.listeners.get(type) ?? [];
    list.push(cb);
    this.listeners.set(type, list);
  }

  removeEventListener(type: string, cb: (e: Event) => void) {
    const list = this.listeners.get(type) ?? [];
    this.listeners.set(
      type,
      list.filter((x) => x !== cb),
    );
  }

  close() {
    this.closed = true;
  }

  triggerOpen() {
    this.onopen?.();
  }
}

function Probe({ connectTimeoutMs = 1500 }: { connectTimeoutMs?: number }) {
  const { mode } = useLiveTopic(["models"], { connectTimeoutMs });
  return <span data-testid="mode">{mode}</span>;
}

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

describe("useLiveTopic connection timeout", () => {
  const origEs = globalThis.EventSource;

  beforeEach(() => {
    vi.useFakeTimers();
    StallingEventSource.instances = [];
    globalThis.EventSource = StallingEventSource as unknown as typeof EventSource;
  });

  afterEach(() => {
    globalThis.EventSource = origEs;
    vi.useRealTimers();
  });

  it("falls back to polling when EventSource stalls past connectTimeoutMs", async () => {
    render(<Probe connectTimeoutMs={1500} />, { wrapper });
    expect(screen.getByTestId("mode").textContent).toBe("connecting");
    expect(StallingEventSource.instances).toHaveLength(1);

    await act(async () => {
      vi.advanceTimersByTime(1501);
    });

    expect(screen.getByTestId("mode").textContent).toBe("polling");
    expect(StallingEventSource.instances[0]?.closed).toBe(true);
  });

  it("switches to sse when EventSource opens before connectTimeoutMs", async () => {
    render(<Probe connectTimeoutMs={1500} />, { wrapper });
    expect(screen.getByTestId("mode").textContent).toBe("connecting");

    await act(async () => {
      StallingEventSource.instances[0]?.triggerOpen();
      vi.advanceTimersByTime(2000);
    });

    expect(screen.getByTestId("mode").textContent).toBe("sse");
    expect(StallingEventSource.instances[0]?.closed).toBe(false);
  });
});
