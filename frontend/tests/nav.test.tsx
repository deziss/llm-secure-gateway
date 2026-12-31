import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { NAV } from "@/app/shell/nav";
import type { UIContext } from "@/features/session/api";

let mockCtx: UIContext;
let mockPath = "/observe/models";

vi.mock("@/features/session/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/session/api")>();
  return {
    ...actual,
    useUIContext: () => mockCtx,
  };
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

const makeCtx = (role: string, caps: Record<string, boolean> = {}): UIContext => ({
  version: "2.1.0",
  user: { id: "u1", email: "op@example.com", role, is_superuser: role === "admin" },
  caps,
  tier: "pro",
  registration: false,
  remember_days: 7,
  allow_insecure_http: false,
  scope_options: [],
});

describe("Navigation IA & AppShell", () => {
  it("defines the Observe group and System Data sources item", () => {
    const observe = NAV.find((g) => g.label === "Observe");
    expect(observe?.items.map((i) => i.to)).toEqual([
      "/observe/models",
      "/observe/infrastructure",
      "/observe/traces",
      "/observe/context",
      "/reports",
      "/observe/alerts",
    ]);

    const system = NAV.find((g) => g.label === "System");
    const tos = system?.items.map((i) => i.to) ?? [];
    expect(tos).toContain("/conman");
    expect(tos).toContain("/data-sources");
    expect(tos).not.toContain("/observability");
  });

  it("gates Observe items by role and capability and merges active classes", () => {
    const qc = new QueryClient();
    const wrap = (ui: ReactNode) => <QueryClientProvider client={qc}>{ui}</QueryClientProvider>;
    mockCtx = makeCtx("manager", { observability: true, alert_center: true });
    mockPath = "/observe/models";

    const { rerender } = render(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );

    const modelsLink = screen.getByRole("link", { name: "Models" });
    expect(modelsLink).toHaveAttribute("aria-current", "page");
    expect(modelsLink.className).toContain("bg-accent");
    expect(modelsLink.className).toContain("text-accent-ink");

    expect(screen.getByRole("link", { name: "Infrastructure" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Traces" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Data sources" })).toBeInTheDocument();
    // Alerts is admin-only
    expect(screen.queryByRole("link", { name: "Alerts" })).not.toBeInTheDocument();

    // Admin with alert_center cap sees Alerts
    mockCtx = makeCtx("admin", { observability: true, alert_center: true });
    mockPath = "/observe/alerts";
    rerender(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );
    const alertsLink = screen.getByRole("link", { name: "Alerts" });
    expect(alertsLink).toHaveAttribute("aria-current", "page");
    expect(alertsLink.className).toContain("bg-accent");

    // Developer sees neither Observe nor Data sources
    mockCtx = makeCtx("developer", { projects: true, observability: true });
    mockPath = "/projects";
    rerender(
      wrap(
        <AppShell>
          <div>body</div>
        </AppShell>,
      ),
    );
    expect(screen.queryByRole("link", { name: "Models" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Data sources" })).not.toBeInTheDocument();
  });

  describe("mobile drawer", () => {
    beforeEach(() => {
      mockCtx = makeCtx("viewer");
      mockPath = "/";
      vi.stubGlobal("matchMedia", () => ({
        matches: false,
        addEventListener: () => {},
        removeEventListener: () => {},
      }));
    });
    afterEach(() => {
      vi.unstubAllGlobals();
      localStorage.clear();
    });
    const renderShell = () =>
      render(
        <QueryClientProvider client={new QueryClient()}>
          <AppShell>
            <div>body</div>
          </AppShell>
        </QueryClientProvider>,
      );

    it("lists Docs & guides, with labels even when the desktop rail is collapsed", () => {
      localStorage.setItem("nav.collapsed", "1");
      renderShell();
      fireEvent.click(screen.getByRole("button", { name: "Open menu" }));
      const nav = screen.getByRole("navigation", { name: "Main" });
      const docs = nav.querySelector('a[href="/guides"]');
      expect(docs).toHaveTextContent("Docs & guides");
      expect(docs?.closest(".hidden")).toBeNull();
      expect(screen.getByText("Resources")).toBeInTheDocument();
    });

    it("is inert while closed, and Escape closes it and returns focus", () => {
      renderShell();
      const aside = document.querySelector("aside");
      const open = screen.getByRole("button", { name: "Open menu" });
      expect(aside).toHaveAttribute("inert");
      fireEvent.click(open);
      expect(aside).not.toHaveAttribute("inert");
      expect(document.body.style.overflow).toBe("hidden");
      fireEvent.keyDown(window, { key: "Escape" });
      expect(aside).toHaveAttribute("inert");
      expect(document.body.style.overflow).toBe("");
      expect(open).toHaveFocus();
    });
  });
});
