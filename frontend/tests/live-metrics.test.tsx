import { act, renderHook } from "@testing-library/react";
import { useLiveMetrics } from "@/features/dashboard/use-live-metrics";

const mocks = vi.hoisted(() => ({ api: vi.fn(), subscribe: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: mocks.api }));
vi.mock("@/lib/sse", () => ({ subscribe: mocks.subscribe }));

test("a poll still in flight at unmount does not restart the loop", async () => {
  vi.useFakeTimers();
  let finish: (v: unknown) => void = () => {};
  mocks.api.mockImplementation(
    () =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  let status: (s: string) => void = () => {};
  mocks.subscribe.mockImplementation((_url, _onData, onStatus) => {
    status = onStatus;
    return () => {};
  });
  const { unmount } = renderHook(() => useLiveMetrics());
  act(() => {
    status("reconnecting");
    status("reconnecting");
  });
  expect(mocks.api).toHaveBeenCalledTimes(1);
  unmount();
  finish({});
  await vi.advanceTimersByTimeAsync(20_000);
  expect(mocks.api).toHaveBeenCalledTimes(1);
  vi.useRealTimers();
});
