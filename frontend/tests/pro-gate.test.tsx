import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { NAV } from "@/app/shell/nav";
import { visibleTabs } from "@/features/observability/logic";
import {
  effectiveRange,
  LIVE_RANGE,
  LockedInline,
  ProRangePicker,
  rangeLocked,
} from "@/features/observability/pro-gate";
import { type ObsMode, obsMode, type UIContext } from "@/features/session/api";

let mockCtx: UIContext;
const mockPath = "/observe/models";

vi.mock("@/features/session/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/session/api")>();
  return { ...actual, useUIContext: () => mockCtx };
});

vi.mock("@tanstack/react-router", () => ({
  Link: ({
    to,
    children,
    className,
    ...rest
  }: {
    to: string;
    children: ReactNode;
    className?: string;
    [k: string]: unknown;
  }) => (
    <a href={to} className={className} {...rest}>
      {children}
    </a>
  ),
  useMatchRoute:
    () =>
    ({ to, fuzzy }: { to: string; fuzzy?: boolean }) =>
      fuzzy ? mockPath.startsWith(to) : mockPath === to,
  useNavigate: () => vi.fn(),
}));

import { AppShell } from "@/app/shell/app-shell";

const makeCtx = (caps: Record<string, boolean> = {}, role = "manager"): UIContext => ({
  version: "2.3.0",
  user: { id: "u1", email: "op@example.com", role, is_superuser: role === "admin" },
  caps,
  tier: "community",
  registration: false,
  remember_days: 7,
  allow_insecure_http: false,
  scope_options: [],
});

const COMMUNITY = { observability: false, observability_live: true };

describe("obsMode", () => {
  it("is full with the observability capability, live with only the live boards, else off", () => {
    expect(obsMode(makeCtx({ observability: true, observability_live: true }))).toBe("full");
    expect(obsMode(makeCtx(COMMUNITY))).toBe("live");
    expect(obsMode(makeCtx({ observability: false, observability_live: false }))).toBe("off");
  });

  it("treats a missing capability as open, like hasCap", () => {
    expect(obsMode(makeCtx({}))).toBe("full");
    expect(obsMode(makeCtx({ observability: false }))).toBe("live");
  });
});

describe("range lock", () => {
  const modes: ObsMode[] = ["live", "off"];

  it("only the 1s window is readable off the full plan", () => {
    for (const mode of modes) {
      expect(rangeLocked(mode, LIVE_RANGE)).toBe(false);
      for (const r of ["1m", "1h", "6h", "24h", "7d", "30d"])
        expect(rangeLocked(mode, r)).toBe(true);
    }
    for (const r of ["1s", "1h", "30d"]) expect(rangeLocked("full", r)).toBe(false);
  });

  it("effectiveRange falls back to 1s for a locked range and leaves the full plan alone", () => {
    expect(effectiveRange("live", "7d")).toBe("1s");
    expect(effectiveRange("live", "1s")).toBe("1s");
    expect(effectiveRange("full", "7d")).toBe("7d");
  });

  const OPTIONS = [
    { value: "1s", label: "1s" },
    { value: "1h", label: "1h" },
    { value: "7d", label: "7d" },
  ] as const;

  it("live mode: other ranges are disabled, ignore clicks and carry a Pro badge", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ProRangePicker
        label="Time range"
        value="1s"
        options={OPTIONS}
        mode="live"
        onChange={onChange}
      />,
    );

    const first = screen.getByRole("button", { name: "1s" });
    expect(first).toBeEnabled();
    expect(first).toHaveAttribute("aria-pressed", "true");
    for (const name of ["1h", "7d"]) {
      const btn = screen.getByRole("button", { name });
      expect(btn).toBeDisabled();
      expect(btn).toHaveAttribute("title", "Part of the Pro plan");
      await user.click(btn);
    }
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText("Pro")).toBeInTheDocument();

    await user.click(first);
    expect(onChange).toHaveBeenCalledWith("1s");
  });

  it("full mode: every range works and there is no Pro badge", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ProRangePicker
        label="Time range"
        value="1h"
        options={OPTIONS}
        mode="full"
        onChange={onChange}
      />,
    );

    for (const name of ["1s", "1h", "7d"])
      expect(screen.getByRole("button", { name })).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "7d" }));
    expect(onChange).toHaveBeenCalledWith("7d");
    expect(screen.queryByText("Pro")).not.toBeInTheDocument();
  });
});

describe("LockedInline", () => {
  it("names the locked section, tags it Pro and links to the license tab", () => {
    render(<LockedInline title="GPU history">Needs the Pro plan.</LockedInline>);
    expect(screen.getByRole("note")).toHaveTextContent("GPU history");
    expect(screen.getByRole("note")).toHaveTextContent("Needs the Pro plan.");
    expect(screen.getByText("Pro")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "See plans" })).toHaveAttribute("href", "/settings");
  });
});

describe("live-only navigation and tabs", () => {
  it("Models and Infrastructure need only the live boards; Traces stays visible but tagged Pro", () => {
    const observe = NAV.find((g) => g.label === "Observe");
    const byLabel = (l: string) => observe?.items.find((i) => i.label === l);
    expect(byLabel("Models")?.cap).toBe("observability_live");
    expect(byLabel("Infrastructure")?.cap).toBe("observability_live");
    expect(byLabel("Traces")?.cap).toBe("observability_live");
    expect(byLabel("Traces")?.proCap).toBe("observability");
  });

  const wrap = (ui: ReactNode) => (
    <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
  );

  it("shows the Pro pill on Traces only without the full capability", () => {
    mockCtx = makeCtx(COMMUNITY);
    const { unmount } = render(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );
    expect(screen.getByRole("link", { name: "Models" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Infrastructure" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /^Traces/ })).toHaveTextContent("Pro");
    expect(screen.getByRole("link", { name: "Models" })).not.toHaveTextContent("Pro");
    unmount();

    mockCtx = makeCtx({ observability: true, observability_live: true });
    render(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );
    expect(screen.getByRole("link", { name: "Traces" })).not.toHaveTextContent("Pro");
  });

  it("hides every observability nav entry when the plan has none", () => {
    mockCtx = makeCtx({ observability: false, observability_live: false });
    render(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );
    for (const name of ["Models", "Infrastructure", "Traces"])
      expect(screen.queryByRole("link", { name: new RegExp(`^${name}`) })).not.toBeInTheDocument();
  });

  it("the legacy tab strip keeps only the live boards on a live-only plan", () => {
    expect(visibleTabs(makeCtx(COMMUNITY))).toEqual([
      "models",
      "groups",
      "gpus",
      "gateway",
      "port-access",
    ]);
    expect(visibleTabs(makeCtx({ observability: true }))).toContain("traces");
  });
});
