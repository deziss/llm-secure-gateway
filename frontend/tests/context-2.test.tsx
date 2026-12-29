import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ConfirmProvider } from "@/components/ui/confirm";
import type { ContextAgentProfile } from "@/features/observe/context/api";
import {
  AgentProfilesPanel,
  InheritancePreviewPanel,
  UserContextOverridePanel,
} from "@/features/observe/context/context-2-panels";

const apiMock = vi.fn();

vi.mock("@/lib/api", () => ({
  api: (...args: unknown[]) => apiMock(...args),
}));

function wrap(ui: ReactNode) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return (
    <QueryClientProvider client={qc}>
      <ConfirmProvider>{ui}</ConfirmProvider>
    </QueryClientProvider>
  );
}

const BASE_GLOBAL = {
  mode: "observe",
  isolate_agents: false,
  blob_min_bytes: 2048,
  keep_recent_tool_pairs: 4,
  keep_recent_turns: 8,
  bg_summary_pct: 55,
  compact_trigger_pct: 65,
  target_pct: 45,
  summary_model: "",
  embedding_model: "",
  tokenize_enabled: false,
};

describe("InheritancePreviewPanel", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders layer inheritance states and field-by-field source badges and refetches with selected filters", async () => {
    const user = userEvent.setup({ delay: null });
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/context/overrides") {
        return Promise.resolve({
          projects: [{ owner_id: "proj-1", project_name: "Alpha", config: { mode: "compact" } }],
          keys: [
            {
              prefix: "sk-gw-abc",
              owner_id: "proj-1",
              project_name: "Alpha",
              config: { target_pct: 40 },
            },
          ],
        });
      }
      if (path.startsWith("/admin/context/agents")) {
        return Promise.resolve({
          agents: [
            {
              id: "ag-1",
              owner_id: "proj-1",
              agent_name: "code-reviewer",
              context_config: { mode: "hybrid", keep_recent_turns: 12 },
              is_active: true,
            },
          ],
          count: 1,
        });
      }
      if (path.startsWith("/admin/context/effective")) {
        const hasFilters = path.includes("agent_id=code-reviewer");
        return Promise.resolve({
          global: BASE_GLOBAL,
          project: hasFilters ? { mode: "compact" } : {},
          api_key: hasFilters ? { target_pct: 40 } : {},
          key: hasFilters ? { target_pct: 40 } : {},
          user: hasFilters ? { mode: "off", compact_trigger_pct: 70 } : {},
          agent: hasFilters ? { mode: "hybrid", keep_recent_turns: 12 } : {},
          effective: hasFilters
            ? {
                ...BASE_GLOBAL,
                mode: "hybrid",
                compact_trigger_pct: 70,
                target_pct: 40,
                keep_recent_turns: 12,
              }
            : BASE_GLOBAL,
          sources: hasFilters
            ? {
                mode: "agent",
                compact_trigger_pct: "user",
                target_pct: "api_key",
                keep_recent_turns: "agent",
                bg_summary_pct: "global",
              }
            : {
                mode: "global",
                compact_trigger_pct: "global",
                target_pct: "global",
                keep_recent_turns: "global",
                bg_summary_pct: "global",
              },
          inheritance: hasFilters
            ? {
                global: "active",
                project: "partial",
                api_key: "partial",
                user: "partial",
                agent: "active",
              }
            : {
                global: "active",
                project: "inherit",
                api_key: "inherit",
                user: "inherit",
                agent: "inherit",
              },
        });
      }
      return Promise.resolve({});
    });

    render(
      wrap(
        <InheritancePreviewPanel
          projectOptions={[{ id: "proj-1", label: "Alpha" }]}
          userOptions={[{ id: "usr-42", label: "alice@example.com" }]}
        />,
      ),
    );

    expect(await screen.findByTestId("layer-state-global")).toHaveTextContent("Globalactive");
    expect(screen.getByTestId("layer-state-project")).toHaveTextContent("Projectinherit");
    expect(screen.getByTestId("effective-row-mode")).toHaveTextContent("observe");
    expect(screen.getByTestId("effective-row-mode")).toHaveTextContent("global");

    // Pick project, key prefix, user_id, and agent_name
    await user.click(screen.getByLabelText("Project / owner"));
    await user.click(await screen.findByRole("option", { name: "Alpha (proj-1)" }));
    await user.type(screen.getByLabelText("API key prefix"), "sk-gw-abc");
    await user.type(screen.getByLabelText("User ID"), "usr-42");
    await user.type(screen.getByLabelText("Agent name / ID"), "code-reviewer");

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith(
        "/admin/context/effective?owner_id=proj-1&key_prefix=sk-gw-abc&user_id=usr-42&agent_id=code-reviewer",
      );
    });

    expect(await screen.findByTestId("layer-state-project")).toHaveTextContent("Projectpartial");
    expect(screen.getByTestId("layer-state-api_key")).toHaveTextContent("API keypartial");
    expect(screen.getByTestId("layer-state-user")).toHaveTextContent("Userpartial");
    expect(screen.getByTestId("layer-state-agent")).toHaveTextContent("Agentactive");

    const modeRow = screen.getByTestId("effective-row-mode");
    expect(modeRow).toHaveTextContent("hybrid");
    expect(modeRow).toHaveTextContent("agent");
    expect(modeRow).toHaveTextContent("user: off (inherit)");

    expect(screen.getByTestId("effective-row-target_pct")).toHaveTextContent("40");
    expect(screen.getByTestId("effective-row-target_pct")).toHaveTextContent("api_key");

    expect(screen.getByTestId("effective-row-compact_trigger_pct")).toHaveTextContent("70");
    expect(screen.getByTestId("effective-row-compact_trigger_pct")).toHaveTextContent("user");

    expect(screen.getByTestId("effective-row-keep_recent_turns")).toHaveTextContent("12");
    expect(screen.getByTestId("effective-row-keep_recent_turns")).toHaveTextContent("agent");
  });
});

describe("AgentProfilesPanel", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  function setupMock(initial: ContextAgentProfile[]) {
    let profiles = [...initial];
    apiMock.mockImplementation((path: string, opts?: { method?: string; body?: unknown }) => {
      if (path.startsWith("/admin/context/agents") && !opts?.method) {
        return Promise.resolve({ agents: [...profiles], count: profiles.length });
      }
      if (path === "/admin/context/agents" && opts?.method === "POST") {
        const body = opts.body as {
          owner_id: string;
          user_id?: string;
          agent_name: string;
          context_config: Record<string, unknown>;
          is_active?: boolean;
        };
        const created: ContextAgentProfile = {
          id: "ag-2",
          owner_id: body.owner_id,
          project_name: "Alpha",
          user_id: body.user_id ?? null,
          agent_name: body.agent_name,
          context_config: body.context_config,
          is_active: body.is_active ?? true,
        };
        profiles = [...profiles, created];
        return Promise.resolve(created);
      }
      if (path === "/admin/context/agents/ag-1" && opts?.method === "PATCH") {
        const body = opts.body as Partial<ContextAgentProfile>;
        profiles = profiles.map((p) => (p.id === "ag-1" ? { ...p, ...body } : p));
        return Promise.resolve(profiles.find((p) => p.id === "ag-1"));
      }
      if (path === "/admin/context/agents/ag-1" && opts?.method === "DELETE") {
        profiles = profiles.filter((p) => p.id !== "ag-1");
        return Promise.resolve({ deleted: true, id: "ag-1" });
      }
      return Promise.resolve({});
    });
  }

  const baseProfile: ContextAgentProfile = {
    id: "ag-1",
    owner_id: "proj-1",
    project_name: "Alpha",
    agent_name: "planner",
    user_id: null,
    context_config: { mode: "compact", compact_trigger_pct: 60 },
    is_active: true,
  };

  it("creates an agent profile with inherit hint", async () => {
    const user = userEvent.setup();
    setupMock([baseProfile]);

    render(
      wrap(
        <AgentProfilesPanel
          projectOptions={[{ id: "proj-1", label: "Alpha" }]}
          userOptions={[{ id: "usr-1", label: "dev@example.com" }]}
          isAdmin
        />,
      ),
    );

    expect(await screen.findByText("planner")).toBeInTheDocument();
    expect(screen.getByText("mode: compact")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "New agent profile" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(/only global "off" disables context management/i),
    ).toBeInTheDocument();

    await user.type(within(dialog).getByLabelText("Agent name"), "reviewer");
    await user.type(within(dialog).getByLabelText("User ID (optional)"), "usr-1");
    await user.click(within(dialog).getByLabelText("Mode"));
    await user.click(await screen.findByRole("option", { name: /Hybrid — compaction/i }));
    await user.type(within(dialog).getByLabelText("Keep recent turns on compact"), "14");
    await user.type(within(dialog).getByLabelText("Summary helper model"), "gpt-4o-mini");

    await user.click(within(dialog).getByRole("button", { name: "Create profile" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/context/agents", {
        method: "POST",
        body: {
          owner_id: "proj-1",
          user_id: "usr-1",
          agent_name: "reviewer",
          context_config: {
            mode: "hybrid",
            keep_recent_turns: 14,
            summary_model: "gpt-4o-mini",
          },
          is_active: true,
        },
      });
    });

    expect(await screen.findByText("reviewer")).toBeInTheDocument();
  });

  it("edits an existing agent profile", async () => {
    const user = userEvent.setup();
    setupMock([baseProfile]);

    render(
      wrap(
        <AgentProfilesPanel
          projectOptions={[{ id: "proj-1", label: "Alpha" }]}
          userOptions={[{ id: "usr-1", label: "dev@example.com" }]}
          isAdmin
        />,
      ),
    );

    expect(await screen.findByText("planner")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit planner" }));
    const editDialog = await screen.findByRole("dialog");
    await user.click(within(editDialog).getByRole("switch", { name: "Active" }));
    const triggerInput = within(editDialog).getByLabelText("Compaction trigger (%)");
    await user.clear(triggerInput);
    await user.type(triggerInput, "72");
    await user.click(within(editDialog).getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/context/agents/ag-1", {
        method: "PATCH",
        body: {
          agent_name: "planner",
          user_id: null,
          context_config: { mode: "compact", compact_trigger_pct: 72 },
          is_active: false,
        },
      });
    });
  });

  it("deletes an agent profile only after confirmation", async () => {
    const user = userEvent.setup();
    setupMock([baseProfile]);

    render(
      wrap(
        <AgentProfilesPanel
          projectOptions={[{ id: "proj-1", label: "Alpha" }]}
          userOptions={[{ id: "usr-1", label: "dev@example.com" }]}
          isAdmin
        />,
      ),
    );

    expect(await screen.findByText("planner")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Delete planner" }));
    expect(await screen.findByText("Delete agent profile planner?")).toBeInTheDocument();
    expect(apiMock).not.toHaveBeenCalledWith("/admin/context/agents/ag-1", { method: "DELETE" });

    await user.click(screen.getByRole("button", { name: "Delete profile" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/context/agents/ag-1", { method: "DELETE" });
    });
    await waitFor(() => {
      expect(screen.queryByText("planner")).not.toBeInTheDocument();
    });
  });
});

describe("UserContextOverridePanel", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("loads, saves, and resets a user context override", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string, opts?: { method?: string; body?: unknown }) => {
      if (path === "/admin/context/users/usr-99" && !opts?.method) {
        return Promise.resolve({
          user_id: "usr-99",
          context_config: { compact_trigger_pct: 68 },
        });
      }
      if (path === "/admin/context/users/usr-99" && opts?.method === "PUT") {
        const body = opts.body as { context_config: Record<string, unknown> | null };
        return Promise.resolve({ user_id: "usr-99", context_config: body.context_config });
      }
      return Promise.resolve({});
    });

    render(
      wrap(
        <UserContextOverridePanel
          userOptions={[{ id: "usr-99", label: "bob@example.com" }]}
          isAdmin
        />,
      ),
    );

    await user.type(screen.getByLabelText("User ID"), "usr-99");
    await user.click(screen.getByRole("button", { name: "Load user" }));

    expect(await screen.findByDisplayValue("68")).toBeInTheDocument();
    expect(screen.getByText("override active")).toBeInTheDocument();

    await user.click(screen.getByLabelText("User mode"));
    await user.click(
      await screen.findByRole("option", { name: /Off — inherit from lower layers/i }),
    );
    await user.click(screen.getByRole("button", { name: "Save user override" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/context/users/usr-99", {
        method: "PUT",
        body: { context_config: { mode: "off", compact_trigger_pct: 68 } },
      });
    });

    await user.click(screen.getByRole("button", { name: "Reset to inherit" }));
    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/context/users/usr-99", {
        method: "PUT",
        body: { context_config: null },
      });
    });
  });
});
