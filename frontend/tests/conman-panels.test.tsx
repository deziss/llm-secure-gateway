import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ConfirmProvider } from "@/components/ui/confirm";
import {
  ConmanDataSourcePanel,
  ContainerLogsDialog,
  ScopeDetailModal,
} from "@/features/observe/fleet-control/conman-panels";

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

describe("ConmanDataSourcePanel", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders unconfigured state and opens ConmanConfigDialog when Configure is clicked", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/conman/config") {
        return Promise.resolve({
          configured: false,
          url: "",
          has_api_key: false,
          has_master_key: false,
          timeout_s: 5,
          auto_remediate_enabled: false,
          remediate_cooldown_s: 300,
          source: "unset",
        });
      }
      return Promise.resolve({});
    });

    render(wrap(<ConmanDataSourcePanel />));

    expect(await screen.findByText(/No Conman server configured/)).toBeInTheDocument();
    expect(screen.getByText("Unconfigured")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Configure" }));

    expect(await screen.findByText("Conman orchestrator settings")).toBeInTheDocument();
    expect(screen.getByLabelText("Conman Base URL")).toBeInTheDocument();
    expect(screen.getByRole("switch", { name: "Enable guarded remediation" })).toBeInTheDocument();
  });

  it("renders configured state with endpoint details and populates ConmanConfigDialog", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/conman/config") {
        return Promise.resolve({
          configured: true,
          url: "http://conman.internal:8080",
          has_api_key: true,
          has_master_key: false,
          timeout_s: 10,
          auto_remediate_enabled: true,
          remediate_cooldown_s: 600,
          source: "db",
        });
      }
      return Promise.resolve({});
    });

    render(wrap(<ConmanDataSourcePanel />));

    expect(await screen.findByText("Configured (db)")).toBeInTheDocument();
    expect(screen.getByText("http://conman.internal:8080")).toBeInTheDocument();
    expect(screen.getByText("API key: configured")).toBeInTheDocument();
    expect(screen.getByText(/on \(600s cooldown\)/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Test" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Configure" }));

    expect(await screen.findByDisplayValue("http://conman.internal:8080")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Reset to env" })).toBeInTheDocument();
  });
});

describe("ContainerLogsDialog", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders tailed logs from /admin/conman/agents/{id}/containers/{cid}/logs and filters lines", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/conman/agents/agent-1/containers/cid-99/logs?tail=200") {
        return Promise.resolve({
          agent_id: "agent-1",
          container_id: "cid-99",
          tail: 200,
          lines: [
            "2026-12-24T12:00:00Z INFO vLLM engine started",
            "2026-12-24T12:00:05Z WARN KV cache at 85%",
          ],
        });
      }
      return Promise.resolve({});
    });

    render(
      wrap(
        <ContainerLogsDialog
          target={{ agentId: "agent-1", containerId: "cid-99", label: "vllm-qwen" }}
          onClose={vi.fn()}
        />,
      ),
    );

    expect(await screen.findByText(/vLLM engine started/)).toBeInTheDocument();
    expect(screen.getByText(/KV cache at 85%/)).toBeInTheDocument();
    expect(apiMock).toHaveBeenCalledWith(
      "/admin/conman/agents/agent-1/containers/cid-99/logs?tail=200",
    );

    await user.type(screen.getByLabelText("Filter container logs"), "WARN");
    expect(screen.queryByText(/vLLM engine started/)).not.toBeInTheDocument();
    expect(screen.getByText(/KV cache at 85%/)).toBeInTheDocument();
  });
});

describe("ScopeDetailModal", () => {
  beforeEach(() => {
    apiMock.mockReset();
  });

  it("renders pods from /admin/conman/scopes/detail and triggers rollout restart and scale with confirmation", async () => {
    const user = userEvent.setup();
    apiMock.mockImplementation((path: string) => {
      if (path === "/admin/conman/scopes/detail?key=prod%2Fllm%2Fvllm-qwen") {
        return Promise.resolve({
          key: "prod/llm/vllm-qwen",
          pods: [
            {
              name: "vllm-qwen-0",
              status: "Running",
              restarts: 1,
              node: "gpu-node-01",
            },
            {
              name: "vllm-qwen-1",
              status: "Pending",
              restarts: 0,
              node: "gpu-node-02",
            },
          ],
        });
      }
      return Promise.resolve({ ok: true });
    });

    render(
      wrap(
        <ScopeDetailModal
          target={{ key: "prod/llm/vllm-qwen", workload: "deployment/vllm-qwen" }}
          isAdmin
          onClose={vi.fn()}
        />,
      ),
    );

    expect(await screen.findByText("vllm-qwen-0")).toBeInTheDocument();
    expect(screen.getByText("vllm-qwen-1")).toBeInTheDocument();
    expect(screen.getByText("restarts 1")).toBeInTheDocument();
    expect(screen.getByText("node gpu-node-01")).toBeInTheDocument();
    expect(apiMock).toHaveBeenCalledWith("/admin/conman/scopes/detail?key=prod%2Fllm%2Fvllm-qwen");

    // Rollout restart requires confirmation
    await user.click(screen.getByRole("button", { name: "Rollout restart" }));
    expect(await screen.findByText("Rollout restart deployment/vllm-qwen?")).toBeInTheDocument();
    expect(apiMock).not.toHaveBeenCalledWith(
      "/admin/conman/scopes/workloads/restart",
      expect.anything(),
    );

    await user.click(screen.getByRole("button", { name: "Restart workload" }));
    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/conman/scopes/workloads/restart", {
        method: "POST",
        body: {
          key: "prod/llm/vllm-qwen",
          workload: "deployment/vllm-qwen",
          replicas: undefined,
        },
      });
    });

    // Scale replicas requires confirmation
    const replicasInput = screen.getByLabelText("Kubernetes replicas");
    await user.clear(replicasInput);
    await user.type(replicasInput, "3");
    await user.click(screen.getByRole("button", { name: "Scale replicas" }));

    expect(await screen.findByText("Scale deployment/vllm-qwen to 3?")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Scale" }));

    await waitFor(() => {
      expect(apiMock).toHaveBeenCalledWith("/admin/conman/scopes/workloads/scale", {
        method: "POST",
        body: {
          key: "prod/llm/vllm-qwen",
          workload: "deployment/vllm-qwen",
          replicas: 3,
        },
      });
    });
  });
});
