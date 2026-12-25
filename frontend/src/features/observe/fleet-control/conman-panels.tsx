import { useQuery } from "@tanstack/react-query";
import { Box, Layers, Play, RefreshCw, RotateCw, Settings, Square, Terminal } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Dialog } from "@/components/ui/dialog";
import { Field, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status";
import { ApiError } from "@/lib/errors";
import {
  conmanConfigQuery,
  conmanContainerInspectQuery,
  conmanContainerLogsQuery,
  conmanScopeDetailQuery,
  conmanScopePodLogsQuery,
  conmanStacksQuery,
  type StackAction,
  useConmanK8sAction,
  useConmanStackAction,
  useTestConmanConfig,
  useUpdateConmanConfig,
} from "./api";

export function ConmanConfigDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const cfgQuery = useQuery({ ...conmanConfigQuery, enabled: open });
  const updateMut = useUpdateConmanConfig();
  const testMut = useTestConmanConfig();
  const confirm = useConfirm();

  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [masterKey, setMasterKey] = useState("");
  const [timeoutS, setTimeoutS] = useState("5");
  const [autoRemediate, setAutoRemediate] = useState(false);
  const [cooldownS, setCooldownS] = useState("300");

  useEffect(() => {
    const c = cfgQuery.data;
    if (!c || !open) return;
    setUrl(c.url ?? "");
    setApiKey(c.has_api_key ? "********" : "");
    setMasterKey(c.has_master_key ? "********" : "");
    setTimeoutS(String(c.timeout_s ?? 5));
    setAutoRemediate(Boolean(c.auto_remediate_enabled));
    setCooldownS(String(c.remediate_cooldown_s ?? 300));
  }, [cfgQuery.data, open]);

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    updateMut.mutate(
      {
        url: url.trim(),
        api_key: apiKey,
        master_key: masterKey,
        timeout_s: Number(timeoutS) || 5,
        auto_remediate_enabled: autoRemediate,
        remediate_cooldown_s: Math.max(60, Number(cooldownS) || 300),
      },
      { onSuccess: () => onOpenChange(false) },
    );
  };

  const handleClear = async () => {
    const ok = await confirm({
      title: "Clear stored Conman settings?",
      body: "Stored Conman URL and keys will be removed from the database, reverting to CONMAN_* environment variables.",
      confirmLabel: "Clear settings",
      danger: true,
    });
    if (!ok) return;
    updateMut.mutate({ clear: true }, { onSuccess: () => onOpenChange(false) });
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Conman orchestrator settings"
      description="Connect deziss/conman to manage Docker, Podman, containerd, Swarm, and Kubernetes infrastructure."
      size="md"
    >
      <form className="space-y-4 p-5" onSubmit={handleSave}>
        <Field label="Conman Base URL" hint="e.g. http://conman:8080 or http://10.7.10.25:8080">
          {(p) => (
            <Input
              {...p}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="http://conman:8080"
            />
          )}
        </Field>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="API Key (X-API-Key)" hint="Leave masked to keep saved key">
            {(p) => (
              <Input
                {...p}
                type="password"
                autoComplete="off"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder="cm_..."
              />
            )}
          </Field>
          <Field label="Master Key (X-Master-Key, optional)">
            {(p) => (
              <Input
                {...p}
                type="password"
                autoComplete="off"
                value={masterKey}
                onChange={(e) => setMasterKey(e.target.value)}
                placeholder="Optional cluster-wide key"
              />
            )}
          </Field>
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Request timeout (seconds)">
            {(p) => (
              <Input
                {...p}
                type="number"
                min={0.5}
                max={60}
                step={0.5}
                value={timeoutS}
                onChange={(e) => setTimeoutS(e.target.value)}
              />
            )}
          </Field>
          <Field label="Remediation cooldown (seconds)">
            {(p) => (
              <Input
                {...p}
                type="number"
                min={60}
                max={86400}
                value={cooldownS}
                onChange={(e) => setCooldownS(e.target.value)}
              />
            )}
          </Field>
        </div>
        <Switch
          label="Enable guarded remediation"
          description="Allow cooldown-gated container / K8s rollout restarts triggered via Conman."
          checked={autoRemediate}
          onCheckedChange={setAutoRemediate}
        />
        <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-hairline">
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="secondary"
              size="sm"
              loading={testMut.isPending}
              onClick={() => testMut.mutate()}
            >
              Test connection
            </Button>
            {cfgQuery.data?.source === "db" && (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                loading={updateMut.isPending}
                onClick={() => void handleClear()}
              >
                Reset to env
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" loading={updateMut.isPending}>
              Save settings
            </Button>
          </div>
        </div>
      </form>
    </Dialog>
  );
}

export function ConmanDataSourcePanel({ readOnly = false }: { readOnly?: boolean }) {
  const cfgQuery = useQuery(conmanConfigQuery);
  const testMut = useTestConmanConfig();
  const [configOpen, setConfigOpen] = useState(false);

  const cfg = cfgQuery.data;
  return (
    <Panel>
      <PanelHeader
        icon={<Box aria-hidden />}
        title="Conman container & Kubernetes orchestrator"
        description="Connect deziss/conman to control Docker/Podman/containerd containers, Compose stacks, and Kubernetes scopes."
        actions={
          <div className="flex items-center gap-2">
            {cfg?.configured ? (
              <Badge tone="ok">Configured ({cfg.source})</Badge>
            ) : (
              <Badge tone="neutral">Unconfigured</Badge>
            )}
            {cfg?.configured && (
              <Button
                size="sm"
                variant="secondary"
                loading={testMut.isPending}
                onClick={() => testMut.mutate()}
              >
                Test
              </Button>
            )}
            {!readOnly && (
              <Button size="sm" variant="secondary" onClick={() => setConfigOpen(true)}>
                <Settings className="size-3.5" aria-hidden /> Configure
              </Button>
            )}
          </div>
        }
      />
      <div className="p-4 text-sm text-ink-muted">
        {cfgQuery.isPending ? (
          <Skeleton className="h-10" />
        ) : cfg?.configured ? (
          <div className="flex flex-wrap items-center gap-4 text-caption">
            <span>
              Endpoint: <code className="readout text-ink">{cfg.url}</code>
            </span>
            <span>API key: {cfg.has_api_key ? "configured" : "none"}</span>
            <span>Master key: {cfg.has_master_key ? "configured" : "none"}</span>
            <span>
              Guarded remediation:{" "}
              {cfg.auto_remediate_enabled ? `on (${cfg.remediate_cooldown_s}s cooldown)` : "off"}
            </span>
          </div>
        ) : (
          <span>
            No Conman server configured. Click <strong>Configure</strong> or set{" "}
            <code className="readout text-ink">CONMAN_URL</code> to enable live Docker/K8s control.
          </span>
        )}
      </div>
      <ConmanConfigDialog open={configOpen} onOpenChange={setConfigOpen} />
    </Panel>
  );
}

export function ContainerLogsDialog({
  target,
  onClose,
}: {
  target: { agentId: string; containerId: string; label?: string } | null;
  onClose: () => void;
}) {
  const [filter, setFilter] = useState("");
  const q = useQuery({
    ...conmanContainerLogsQuery(target?.agentId ?? "", target?.containerId ?? "", 200),
    enabled: Boolean(target),
  });

  const filteredLines = useMemo(() => {
    const lines = q.data?.lines ?? [];
    const needle = filter.trim().toLowerCase();
    return needle ? lines.filter((l) => l.toLowerCase().includes(needle)) : lines;
  }, [q.data, filter]);

  return (
    <Dialog
      open={Boolean(target)}
      onOpenChange={(o) => !o && onClose()}
      title={`Container logs · ${target?.label ?? target?.containerId ?? ""}`}
      description={target ? `Agent ${target.agentId} · last 200 lines` : undefined}
      size="xl"
    >
      <div className="space-y-3 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Input
            aria-label="Filter container logs"
            placeholder="Filter log lines…"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            className="h-8 w-64 text-xs"
          />
          <Button
            size="sm"
            variant="secondary"
            loading={q.isFetching}
            onClick={() => void q.refetch()}
          >
            <RefreshCw className="size-3.5" aria-hidden /> Refresh
          </Button>
        </div>
        {q.isPending ? (
          <Skeleton className="h-64" />
        ) : q.isError ? (
          <p className="text-caption text-down">
            {q.error instanceof ApiError ? q.error.message : "Failed to load logs"}
          </p>
        ) : (
          <pre className="max-h-96 overflow-auto rounded-control border border-hairline bg-inset p-3 text-micro font-mono text-ink-muted whitespace-pre-wrap break-words">
            {filteredLines.length > 0 ? filteredLines.join("\n") : "(no log output returned)"}
          </pre>
        )}
      </div>
    </Dialog>
  );
}

export function ContainerInspectDialog({
  target,
  onClose,
}: {
  target: { agentId: string; containerId: string; label?: string } | null;
  onClose: () => void;
}) {
  const q = useQuery({
    ...conmanContainerInspectQuery(target?.agentId ?? "", target?.containerId ?? ""),
    enabled: Boolean(target),
  });

  return (
    <Dialog
      open={Boolean(target)}
      onOpenChange={(o) => !o && onClose()}
      title={`Inspect container · ${target?.label ?? target?.containerId ?? ""}`}
      size="lg"
    >
      <div className="p-5">
        {q.isPending ? (
          <Skeleton className="h-64" />
        ) : q.isError ? (
          <p className="text-caption text-down">
            {q.error instanceof ApiError ? q.error.message : "Failed to inspect container"}
          </p>
        ) : (
          <pre className="max-h-96 overflow-auto rounded-control border border-hairline bg-inset p-3 text-micro font-mono text-ink-muted whitespace-pre-wrap break-words">
            {JSON.stringify(q.data, null, 2)}
          </pre>
        )}
      </div>
    </Dialog>
  );
}

export function ScopeDetailModal({
  target,
  isAdmin,
  onClose,
}: {
  target: { key: string; workload?: string } | null;
  isAdmin: boolean;
  onClose: () => void;
}) {
  const confirm = useConfirm();
  const detailQ = useQuery({
    ...conmanScopeDetailQuery(target?.key ?? ""),
    enabled: Boolean(target),
  });
  const [selectedPod, setSelectedPod] = useState<string | null>(null);
  const [scaleVal, setScaleVal] = useState("1");
  const k8sMut = useConmanK8sAction();
  const podLogsQ = useQuery({
    ...conmanScopePodLogsQuery(target?.key ?? "", selectedPod ?? "", 200),
    enabled: Boolean(target && selectedPod),
  });

  const workloadName = target?.workload ?? target?.key ?? "";
  const pods = detailQ.data?.pods ?? [];

  const handleRestart = async () => {
    if (!target || !workloadName) return;
    const ok = await confirm({
      title: `Rollout restart ${workloadName}?`,
      body: `This requests a rolling restart on Kubernetes scope ${target.key} via Conman.`,
      confirmLabel: "Restart workload",
    });
    if (!ok) return;
    k8sMut.mutate({ action: "restart", key: target.key, workload: workloadName });
  };

  const handleScale = async () => {
    if (!target || !workloadName) return;
    const replicas = Math.max(0, Math.min(100, Math.trunc(Number(scaleVal) || 0)));
    const ok = await confirm({
      title: `Scale ${workloadName} to ${replicas}?`,
      body: `Changes desired replicas for Kubernetes workload ${workloadName}.`,
      confirmLabel: "Scale",
    });
    if (!ok) return;
    k8sMut.mutate({ action: "scale", key: target.key, workload: workloadName, replicas });
  };

  return (
    <Dialog
      open={Boolean(target)}
      onOpenChange={(o) => {
        if (!o) {
          setSelectedPod(null);
          onClose();
        }
      }}
      title={`Kubernetes scope · ${target?.key ?? ""}`}
      description={target?.workload ? `Workload: ${target.workload}` : undefined}
      size="xl"
    >
      <div className="space-y-4 p-5">
        {isAdmin && target && (
          <div className="flex flex-wrap items-center justify-between gap-3 rounded-control border border-hairline bg-inset/40 p-3">
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                loading={k8sMut.isPending}
                onClick={() => void handleRestart()}
              >
                <RotateCw className="size-3.5" aria-hidden /> Rollout restart
              </Button>
            </div>
            <div className="flex items-center gap-2">
              <Input
                aria-label="Kubernetes replicas"
                type="number"
                min={0}
                max={100}
                value={scaleVal}
                onChange={(e) => setScaleVal(e.target.value)}
                className="h-8 w-20 text-xs"
              />
              <Button
                size="sm"
                variant="secondary"
                loading={k8sMut.isPending}
                onClick={() => void handleScale()}
              >
                Scale replicas
              </Button>
            </div>
          </div>
        )}

        {detailQ.isPending ? (
          <Skeleton className="h-40" />
        ) : detailQ.isError ? (
          <p className="text-caption text-down">
            {detailQ.error instanceof ApiError ? detailQ.error.message : "Failed to load detail"}
          </p>
        ) : pods.length > 0 ? (
          <div className="divide-y divide-hairline rounded-control border border-hairline">
            {pods.map((pod, i) => {
              const podName = String(pod.name ?? `pod-${i}`);
              const status = String(pod.status ?? pod.phase ?? "unknown");
              return (
                <div
                  key={podName}
                  className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="readout font-medium text-ink">{podName}</span>
                    <StatusBadge
                      health={status.toLowerCase() === "running" ? "ok" : "warn"}
                      label={status}
                    />
                    {pod.restarts != null && (
                      <span className="readout text-caption text-ink-muted">
                        restarts {pod.restarts}
                      </span>
                    )}
                    {pod.node && (
                      <span className="text-caption text-ink-faint">node {pod.node}</span>
                    )}
                  </div>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setSelectedPod(selectedPod === podName ? null : podName)}
                  >
                    <Terminal className="size-3.5" aria-hidden />
                    {selectedPod === podName ? "Hide logs" : "Pod logs"}
                  </Button>
                </div>
              );
            })}
          </div>
        ) : (
          <pre className="max-h-64 overflow-auto rounded-control border border-hairline bg-inset p-3 text-micro font-mono text-ink-muted whitespace-pre-wrap break-words">
            {JSON.stringify(detailQ.data, null, 2)}
          </pre>
        )}

        {selectedPod && (
          <div className="space-y-2">
            <p className="sign text-ink-muted">Pod logs · {selectedPod}</p>
            {podLogsQ.isPending ? (
              <Skeleton className="h-32" />
            ) : podLogsQ.isError ? (
              <p className="text-caption text-down">
                {podLogsQ.error instanceof ApiError
                  ? podLogsQ.error.message
                  : "Failed to fetch pod logs"}
              </p>
            ) : (
              <pre className="max-h-64 overflow-auto rounded-control border border-hairline bg-inset p-3 text-micro font-mono text-ink-muted whitespace-pre-wrap break-words">
                {(podLogsQ.data?.lines ?? []).join("\n") || "(no pod log lines)"}
              </pre>
            )}
          </div>
        )}
      </div>
    </Dialog>
  );
}

export function ConmanStacksSection({ isAdmin }: { isAdmin: boolean }) {
  const stacksQ = useQuery(conmanStacksQuery);
  const stackMut = useConmanStackAction();
  const confirm = useConfirm();

  if (stacksQ.isPending || stacksQ.isError || !stacksQ.data?.supported) return null;
  const stacks = stacksQ.data.stacks ?? [];
  if (stacks.length === 0) return null;

  const act = async (agentId: string, stackName: string, action: StackAction) => {
    if (action === "down" || action === "stop") {
      const ok = await confirm({
        title: `${action === "down" ? "Tear down" : "Stop"} stack ${stackName}?`,
        body: `This will ${action} stack ${stackName} on agent ${agentId}.`,
        confirmLabel: action,
        danger: action === "down",
      });
      if (!ok) return;
    }
    stackMut.mutate({ agentId, stackName, action });
  };

  return (
    <div className="p-4 space-y-3">
      <h3 className="sign text-ink-muted inline-flex items-center gap-1.5">
        <Layers className="size-3.5" aria-hidden /> Compose / container stacks ({stacks.length})
      </h3>
      <div className="grid gap-2 md:grid-cols-2">
        {stacks.map((s, idx) => {
          const name = String(s.name ?? `stack-${idx}`);
          const agentId = String(s.agent_id ?? "default");
          const state = String(s.status ?? s.state ?? "unknown");
          return (
            <div
              key={`${agentId}-${name}`}
              className="flex flex-wrap items-center justify-between gap-2 rounded-control border border-hairline bg-inset/30 p-3"
            >
              <div>
                <p className="font-semibold text-ink">{name}</p>
                <p className="text-caption text-ink-muted">
                  agent {agentId} · {state}
                  {s.services != null ? ` · ${s.services} services` : ""}
                </p>
              </div>
              {isAdmin && (
                <div className="flex items-center gap-1">
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={stackMut.isPending}
                    onClick={() => void act(agentId, name, "start")}
                  >
                    <Play className="size-3.5" aria-hidden /> Start
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={stackMut.isPending}
                    onClick={() => void act(agentId, name, "restart")}
                  >
                    <RotateCw className="size-3.5" aria-hidden /> Restart
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={stackMut.isPending}
                    onClick={() => void act(agentId, name, "stop")}
                  >
                    <Square className="size-3.5" aria-hidden /> Stop
                  </Button>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
