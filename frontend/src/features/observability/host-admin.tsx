import { useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound, Pencil, PlugZap, Plus, Trash2 } from "lucide-react";
import { type FormEvent, useMemo, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { StatusBadge } from "@/components/ui/status";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { gpuHostsQuery, k8sClustersQuery, nodeHostsQuery, obsLiveQuery } from "./api";
import type { GpuHostRow, HostTokenResponse, K8sCluster, NodeHostRow, ProbeResult } from "./types";

const NAME = /^[A-Za-z0-9._-]{1,64}$/;

/** Probe a host or cluster and say what came back. Probes return 200 with ok:false on failure. */
function reportProbe(r: ProbeResult) {
  const detail =
    r.error ?? r.message ?? (r.latency_ms != null ? `${r.latency_ms} ms` : "no details");
  if (r.ok) toast.success(`Connection works${r.latency_ms != null ? ` (${r.latency_ms} ms)` : ""}`);
  else toast.error(`Connection failed: ${detail}`);
}

const invalidateLive = (qc: ReturnType<typeof useQueryClient>) =>
  qc.invalidateQueries({ queryKey: obsLiveQuery.queryKey });

// ---------------------------------------------------------------- GPU hosts ---

interface RevealedToken {
  kind: "gpu" | "node";
  hostName: string;
  token: string;
  pushUrl: string;
}

function TokenRevealDialog({
  revealed,
  onClose,
}: {
  revealed: RevealedToken | null;
  onClose: () => void;
}) {
  const snippet = revealed
    ? `GPU_AGENT_PUSH_URL=${revealed.pushUrl}\nGPU_AGENT_PUSH_TOKEN=${revealed.token}`
    : "";

  return (
    <Dialog
      open={revealed !== null}
      onOpenChange={(o) => !o && onClose()}
      title={revealed ? `Push token · ${revealed.hostName}` : "Push token"}
      description="Copy this token now. For security it is shown once."
      size="md"
      footer={
        <Button variant="primary" onClick={onClose}>
          Done
        </Button>
      }
    >
      {revealed && (
        <div className="grid gap-4">
          <div className="space-y-1.5">
            <p className="sign text-ink-muted">Agent push token</p>
            <div className="flex items-center gap-2 rounded-control border border-hairline bg-inset p-3">
              <code className="readout min-w-0 flex-1 break-all text-sm text-ink">
                {revealed.token}
              </code>
              <CopyButton value={revealed.token} label="Copy token" />
            </div>
          </div>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <p className="sign text-ink-muted">Agent environment snippet</p>
              <CopyButton value={snippet} label="Copy env" />
            </div>
            <pre className="readout overflow-x-auto rounded-control border border-hairline bg-inset p-3 text-caption text-ink">
              {snippet}
            </pre>
          </div>
        </div>
      )}
    </Dialog>
  );
}

/** GPU host allowance on the current plan; `max: null` is unlimited. */
export interface GpuHostQuota {
  used: number;
  max: number | null;
}

export function GpuHostAdmin({
  serverNames,
  readOnly = false,
  quota,
}: {
  serverNames: string[];
  readOnly?: boolean;
  quota?: GpuHostQuota;
}) {
  const q = useQueryClient();
  const confirm = useConfirm();
  const hosts = useGpuHosts();
  const [editing, setEditing] = useState<GpuHostRow | "new" | null>(null);
  const [linking, setLinking] = useState(false);
  const [revealed, setRevealed] = useState<RevealedToken | null>(null);
  const [stateFilter, setStateFilter] = useState<"all" | "enabled" | "disabled">("all");
  const [modeFilter, setModeFilter] = useState<"all" | "pull" | "push">("all");
  // The list is the live count (the UI context is cached for a minute); fall back to it while loading.
  const used = hosts.data?.length ?? quota?.used ?? 0;
  const limit = quota?.max ?? null;
  const atLimit = limit !== null && used >= limit;
  const filtered = useMemo(
    () =>
      hosts.data?.filter(
        (h) =>
          (stateFilter === "all" || (stateFilter === "enabled" ? h.enabled : !h.enabled)) &&
          (modeFilter === "all" || (h.mode ?? "pull") === modeFilter),
      ),
    [hosts.data, stateFilter, modeFilter],
  );
  const del = useApiMutation(
    (name: string) =>
      api(`/admin/observability/gpu-hosts/${encodeURIComponent(name)}`, { method: "DELETE" }),
    {
      success: "GPU host removed",
      invalidate: [gpuHostsQuery.queryKey],
      onSuccess: () => void invalidateLive(q),
    },
  );
  const test = useApiMutation(
    (name: string) =>
      api<ProbeResult>(`/admin/observability/gpu-hosts/${encodeURIComponent(name)}/test`, {
        method: "POST",
      }),
    {
      onSuccess: (r) => reportProbe(r),
    },
  );
  const genToken = useApiMutation(
    (name: string) =>
      api<HostTokenResponse>(`/admin/observability/gpu-hosts/${encodeURIComponent(name)}/token`, {
        method: "POST",
      }),
    {
      onSuccess: (res, name) => {
        const origin = typeof window !== "undefined" ? window.location.origin : "";
        setRevealed({
          kind: "gpu",
          hostName: name,
          token: res.token,
          pushUrl:
            res.push_url ??
            `${origin}/admin/observability/gpu-hosts/${encodeURIComponent(name)}/push`,
        });
      },
    },
  );
  const cols: Column<GpuHostRow>[] = [
    {
      id: "name",
      header: "Name",
      sortValue: (h) => h.name,
      cell: (h) => (
        <>
          <div className="flex flex-wrap items-center gap-1.5">
            <p className="readout font-semibold text-ink">{h.name}</p>
            <Badge>{h.mode === "push" ? "push" : "pull"}</Badge>
          </div>
          <p className="truncate text-caption text-ink-muted">
            {h.source} · {h.url || (h.mode === "push" ? "push agent" : "—")}
          </p>
        </>
      ),
    },
    {
      id: "state",
      header: "State",
      sortValue: (h) => (h.enabled ? 1 : 0),
      cell: (h) => (
        <StatusBadge
          health={h.enabled ? "ok" : "idle"}
          label={h.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    ...(readOnly
      ? []
      : [
          {
            id: "actions",
            header: <span className="sr-only">Actions</span>,
            align: "right" as const,
            cell: (h: GpuHostRow) => (
              <RowActions
                actions={[
                  {
                    icon: PlugZap,
                    label: `Test ${h.name}`,
                    loading: test.isPending && test.variables === h.name,
                    onClick: () => test.mutate(h.name),
                  },
                  {
                    icon: KeyRound,
                    label: `Generate token for ${h.name}`,
                    tone: "accent",
                    loading: genToken.isPending && genToken.variables === h.name,
                    onClick: () => genToken.mutate(h.name),
                  },
                  {
                    icon: Pencil,
                    label: `Edit ${h.name}`,
                    onClick: () => setEditing(h),
                  },
                  {
                    icon: Trash2,
                    label: `Delete ${h.name}`,
                    tone: "danger",
                    onClick: async () => {
                      if (
                        await confirm({
                          title: `Remove ${h.name}?`,
                          body: "The host stops reporting GPUs. Linked model servers keep their settings.",
                          confirmLabel: "Remove",
                          danger: true,
                        })
                      )
                        del.mutate(h.name);
                    },
                  },
                ]}
              />
            ),
          },
        ]),
  ];
  return (
    <Panel>
      <PanelHeader
        title="GPU hosts"
        description="Machines that report GPU utilisation, memory and processes."
        actions={
          <>
            {limit !== null && (
              <span className="text-caption text-ink-muted" role="status">
                {used} of {limit} GPU hosts{atLimit ? " · more need Pro" : ""}
              </span>
            )}
            {!readOnly && (
              <>
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => setLinking(true)}
                  disabled={!serverNames.length || !hosts.data?.length}
                >
                  Link a model server
                </Button>
                <Button size="sm" onClick={() => setEditing("new")} disabled={atLimit}>
                  <Plus className="size-4" aria-hidden /> Add host
                </Button>
              </>
            )}
          </>
        }
      />
      <DataTable<GpuHostRow>
        caption="GPU hosts"
        rows={filtered}
        columns={cols}
        rowKey={(h) => h.name}
        loading={hosts.isLoading}
        searchText={(h) => `${h.name} ${h.source} ${h.url} ${h.mode ?? "pull"}`}
        searchLabel="Filter GPU hosts"
        toolbar={
          <>
            <Select
              aria-label="Filter GPU hosts by mode"
              className="w-32"
              value={modeFilter}
              onChange={(e) => setModeFilter(e.target.value as typeof modeFilter)}
            >
              <option value="all">All modes</option>
              <option value="pull">Pull</option>
              <option value="push">Push</option>
            </Select>
            <Select
              aria-label="Filter GPU hosts by state"
              className="w-36"
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value as typeof stateFilter)}
            >
              <option value="all">All states</option>
              <option value="enabled">Enabled</option>
              <option value="disabled">Disabled</option>
            </Select>
          </>
        }
        empty={
          <EmptyState title="No GPU hosts yet">
            Add a host, then start its agent on the GPU machine.
          </EmptyState>
        }
      />
      {editing && (
        <GpuHostDialog
          target={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
      {linking && (
        <LinkServerDialog
          serverNames={serverNames}
          hosts={hosts.data ?? []}
          onClose={() => setLinking(false)}
        />
      )}
      <TokenRevealDialog revealed={revealed} onClose={() => setRevealed(null)} />
    </Panel>
  );
}

function useGpuHosts() {
  return useQuery(gpuHostsQuery);
}

function GpuHostDialog({ target, onClose }: { target?: GpuHostRow; onClose: () => void }) {
  const [name, setName] = useState(target?.name ?? "");
  const [mode, setMode] = useState<"pull" | "push">(target?.mode ?? "pull");
  const [url, setUrl] = useState(target?.url ?? "");
  const [source, setSource] = useState<GpuHostRow["source"]>(target?.source ?? "agent");
  const [enabled, setEnabled] = useState(target?.enabled ?? true);
  const [nameErr, setNameErr] = useState<string>();
  const [urlErr, setUrlErr] = useState<string>();
  const save = useApiMutation(
    () => {
      const trimmedUrl = url.trim();
      const body = { url: trimmedUrl, source, mode, enabled };
      return target
        ? api(`/admin/observability/gpu-hosts/${encodeURIComponent(target.name)}`, {
            method: "PUT",
            body,
          })
        : api("/admin/observability/gpu-hosts", {
            method: "POST",
            body: { name, ...body },
          });
    },
    {
      success: target ? "GPU host saved" : "GPU host added",
      invalidate: [gpuHostsQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const nameBad = !target && !NAME.test(name);
    const trimmedUrl = url.trim();
    const urlBad =
      mode === "pull"
        ? !/^https?:\/\//.test(trimmedUrl)
        : trimmedUrl !== "" && !/^(https?|push):\/\//.test(trimmedUrl);
    setNameErr(nameBad ? "Use 1 to 64 letters, digits, dots, dashes or underscores." : undefined);
    setUrlErr(urlBad ? "The URL must start with http:// or https://." : undefined);
    if (nameBad || urlBad) return;
    save.mutate(undefined);
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={target ? `Edit ${target.name}` : "Add GPU host"}
      size="sm"
    >
      <form onSubmit={submit} className="grid gap-4">
        {!target && (
          <Field label="Name" error={nameErr}>
            {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
        )}
        <Field label="Collection mode">
          {(p) => (
            <Select
              {...p}
              value={mode}
              onChange={(e) => setMode(e.target.value as "pull" | "push")}
            >
              <option value="pull">Pull (gateway scrapes host)</option>
              <option value="push">Push (agent pushes to gateway)</option>
            </Select>
          )}
        </Field>
        <Field label="Source">
          {(p) => (
            <Select {...p} value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="agent">Gateway agent</option>
              <option value="dcgm">NVIDIA DCGM exporter</option>
              <option value="nvidia_smi_exporter">nvidia-smi exporter</option>
              <option value="amd_exporter">AMD exporter</option>
            </Select>
          )}
        </Field>
        <Field
          label="URL"
          hint={
            mode === "push"
              ? "Optional in push mode; the agent pushes directly to the gateway."
              : "Where the gateway reaches the agent or exporter."
          }
          error={urlErr}
        >
          {(p) => (
            <Input
              {...p}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder={mode === "push" ? "Optional" : "http://gpu-1:9400"}
            />
          )}
        </Field>
        <Switch
          checked={enabled}
          onCheckedChange={setEnabled}
          label="Enabled"
          description="Disabled hosts are not polled."
        />
        {save.isError && (
          <p className="text-sm text-down">Could not save. Check the values and try again.</p>
        )}
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            {target ? "Save" : "Add host"}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

function LinkServerDialog({
  serverNames,
  hosts,
  onClose,
}: {
  serverNames: string[];
  hosts: GpuHostRow[];
  onClose: () => void;
}) {
  const [server, setServer] = useState(serverNames[0] ?? "");
  const [host, setHost] = useState(hosts[0]?.name ?? "");
  const [indices, setIndices] = useState("");
  const save = useApiMutation(
    () => {
      const list = indices
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
        .map(Number);
      if (list.some((n) => !Number.isInteger(n) || n < 0))
        throw new Error("GPU indices must be whole numbers, like 0,1");
      return api(`/admin/observability/servers/${encodeURIComponent(server)}/gpu`, {
        method: "PUT",
        body: { gpu_host: host || null, gpu_indices: host && list.length ? list : null },
      });
    },
    {
      success: "Model server linked",
      invalidate: [obsLiveQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title="Link a model server to GPUs"
      description="Choose which GPUs a model server runs on. Leave indices blank to link the whole host."
      size="sm"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          save.mutate(undefined);
        }}
        className="grid gap-4"
      >
        <Field label="Model server">
          {(p) => (
            <Select {...p} value={server} onChange={(e) => setServer(e.target.value)}>
              {serverNames.map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="GPU host">
          {(p) => (
            <Select {...p} value={host} onChange={(e) => setHost(e.target.value)}>
              <option value="">None</option>
              {hosts.map((h) => (
                <option key={h.name} value={h.name}>
                  {h.name}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field
          label="GPU indices"
          hint="Comma-separated, for example 0,1. Blank means every GPU on the host."
        >
          {(p) => <Input {...p} value={indices} onChange={(e) => setIndices(e.target.value)} />}
        </Field>
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            Link
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

// --------------------------------------------------------------- Node hosts ---

export function NodeHostAdmin({ readOnly = false }: { readOnly?: boolean }) {
  const q = useQueryClient();
  const confirm = useConfirm();
  const nodes = useQuery(nodeHostsQuery);
  const [editing, setEditing] = useState<NodeHostRow | "new" | null>(null);
  const [revealed, setRevealed] = useState<RevealedToken | null>(null);
  const [stateFilter, setStateFilter] = useState<"all" | "enabled" | "disabled">("all");
  const [modeFilter, setModeFilter] = useState<"all" | "pull" | "push">("all");
  const filtered = useMemo(
    () =>
      nodes.data?.filter(
        (n) =>
          (stateFilter === "all" || (stateFilter === "enabled" ? n.enabled : !n.enabled)) &&
          (modeFilter === "all" || (n.mode ?? "pull") === modeFilter),
      ),
    [nodes.data, stateFilter, modeFilter],
  );
  const del = useApiMutation(
    (name: string) =>
      api(`/admin/observability/node-hosts/${encodeURIComponent(name)}`, { method: "DELETE" }),
    {
      success: "Node removed",
      invalidate: [nodeHostsQuery.queryKey],
      onSuccess: () => void invalidateLive(q),
    },
  );
  const test = useApiMutation(
    (name: string) =>
      api<ProbeResult>(`/admin/observability/node-hosts/${encodeURIComponent(name)}/test`, {
        method: "POST",
      }),
    {
      onSuccess: (r) => reportProbe(r),
    },
  );
  const genToken = useApiMutation(
    (name: string) =>
      api<HostTokenResponse>(`/admin/observability/node-hosts/${encodeURIComponent(name)}/token`, {
        method: "POST",
      }),
    {
      onSuccess: (res, name) => {
        const origin = typeof window !== "undefined" ? window.location.origin : "";
        setRevealed({
          kind: "node",
          hostName: name,
          token: res.token,
          pushUrl:
            res.push_url ??
            `${origin}/admin/observability/node-hosts/${encodeURIComponent(name)}/push`,
        });
      },
    },
  );
  const cols: Column<NodeHostRow>[] = [
    {
      id: "name",
      header: "Name",
      sortValue: (n) => n.name,
      cell: (n) => (
        <>
          <div className="flex flex-wrap items-center gap-1.5">
            <p className="readout font-semibold text-ink">{n.name}</p>
            <Badge>{n.mode === "push" ? "push" : "pull"}</Badge>
          </div>
          <p className="truncate text-caption text-ink-muted">
            {n.source} · {n.url || (n.mode === "push" ? "push agent" : "—")}
          </p>
        </>
      ),
    },
    {
      id: "state",
      header: "State",
      sortValue: (n) => (n.enabled ? 1 : 0),
      cell: (n) => (
        <StatusBadge
          health={n.enabled ? "ok" : "idle"}
          label={n.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    ...(readOnly
      ? []
      : [
          {
            id: "actions",
            header: <span className="sr-only">Actions</span>,
            align: "right" as const,
            cell: (n: NodeHostRow) => (
              <RowActions
                actions={[
                  {
                    icon: PlugZap,
                    label: `Test ${n.name}`,
                    loading: test.isPending && test.variables === n.name,
                    onClick: () => test.mutate(n.name),
                  },
                  {
                    icon: KeyRound,
                    label: `Generate token for ${n.name}`,
                    tone: "accent",
                    loading: genToken.isPending && genToken.variables === n.name,
                    onClick: () => genToken.mutate(n.name),
                  },
                  {
                    icon: Pencil,
                    label: `Edit ${n.name}`,
                    onClick: () => setEditing(n),
                  },
                  {
                    icon: Trash2,
                    label: `Delete ${n.name}`,
                    tone: "danger",
                    onClick: async () => {
                      if (
                        await confirm({
                          title: `Remove ${n.name}?`,
                          body: "The node stops reporting CPU, memory and containers.",
                          confirmLabel: "Remove",
                          danger: true,
                        })
                      )
                        del.mutate(n.name);
                    },
                  },
                ]}
              />
            ),
          },
        ]),
  ];
  return (
    <Panel>
      <PanelHeader
        title="Node hosts"
        description="Machines reporting CPU, memory, disk and containers."
        actions={
          !readOnly && (
            <Button size="sm" onClick={() => setEditing("new")}>
              <Plus className="size-4" aria-hidden /> Add node
            </Button>
          )
        }
      />
      <DataTable<NodeHostRow>
        caption="Node hosts"
        rows={filtered}
        columns={cols}
        rowKey={(n) => n.name}
        loading={nodes.isLoading}
        searchText={(n) => `${n.name} ${n.source} ${n.url} ${n.mode ?? "pull"}`}
        searchLabel="Filter node hosts"
        toolbar={
          <>
            <Select
              aria-label="Filter node hosts by mode"
              className="w-32"
              value={modeFilter}
              onChange={(e) => setModeFilter(e.target.value as typeof modeFilter)}
            >
              <option value="all">All modes</option>
              <option value="pull">Pull</option>
              <option value="push">Push</option>
            </Select>
            <Select
              aria-label="Filter node hosts by state"
              className="w-36"
              value={stateFilter}
              onChange={(e) => setStateFilter(e.target.value as typeof stateFilter)}
            >
              <option value="all">All states</option>
              <option value="enabled">Enabled</option>
              <option value="disabled">Disabled</option>
            </Select>
          </>
        }
        empty={
          <EmptyState title="No nodes yet">Add a node_exporter or cAdvisor endpoint.</EmptyState>
        }
      />
      {editing && (
        <NodeHostDialog
          target={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
      <TokenRevealDialog revealed={revealed} onClose={() => setRevealed(null)} />
    </Panel>
  );
}

function NodeHostDialog({ target, onClose }: { target?: NodeHostRow; onClose: () => void }) {
  const [nameErr, setNameErr] = useState<string>();
  const [urlErr, setUrlErr] = useState<string>();
  const [name, setName] = useState(target?.name ?? "");
  const [mode, setMode] = useState<"pull" | "push">(target?.mode ?? "pull");
  const [url, setUrl] = useState(target?.url ?? "");
  const [source, setSource] = useState<NodeHostRow["source"]>(target?.source ?? "node_exporter");
  const [enabled, setEnabled] = useState(target?.enabled ?? true);
  const save = useApiMutation(
    () => {
      const body = { url: url.trim(), source, mode, enabled };
      return target
        ? api(`/admin/observability/node-hosts/${encodeURIComponent(target.name)}`, {
            method: "PUT",
            body,
          })
        : api("/admin/observability/node-hosts", {
            method: "POST",
            body: { name, ...body },
          });
    },
    {
      success: target ? "Node saved" : "Node added",
      invalidate: [nodeHostsQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={target ? `Edit ${target.name}` : "Add node"}
      size="sm"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const nameBad = !target && !NAME.test(name);
          const trimmedUrl = url.trim();
          const urlBad =
            mode === "pull"
              ? !/^https?:\/\//.test(trimmedUrl)
              : trimmedUrl !== "" && !/^(https?|push):\/\//.test(trimmedUrl);
          setNameErr(
            nameBad ? "Use 1 to 64 letters, digits, dots, dashes or underscores." : undefined,
          );
          setUrlErr(urlBad ? "The URL must start with http:// or https://." : undefined);
          if (nameBad || urlBad) return;
          save.mutate(undefined);
        }}
        className="grid gap-4"
      >
        {!target && (
          <Field label="Name" error={nameErr}>
            {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
        )}
        <Field label="Collection mode">
          {(p) => (
            <Select
              {...p}
              value={mode}
              onChange={(e) => setMode(e.target.value as "pull" | "push")}
            >
              <option value="pull">Pull (gateway scrapes host)</option>
              <option value="push">Push (agent pushes to gateway)</option>
            </Select>
          )}
        </Field>
        <Field label="Source">
          {(p) => (
            <Select {...p} value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="node_exporter">node_exporter</option>
              <option value="cadvisor">cAdvisor</option>
              <option value="linux_agent">Linux agent</option>
            </Select>
          )}
        </Field>
        <Field
          label="URL"
          hint={
            mode === "push"
              ? "Optional in push mode; the agent pushes directly to the gateway."
              : undefined
          }
          error={urlErr}
        >
          {(p) => (
            <Input
              {...p}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder={mode === "push" ? "Optional" : "http://node-1:9100/metrics"}
            />
          )}
        </Field>
        <Switch checked={enabled} onCheckedChange={setEnabled} label="Enabled" />
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            {target ? "Save" : "Add node"}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

// -------------------------------------------------------------- Kubernetes ---

export function K8sAdmin({ readOnly = false }: { readOnly?: boolean }) {
  const q = useQueryClient();
  const confirm = useConfirm();
  const clusters = useQuery(k8sClustersQuery);
  const [editing, setEditing] = useState<K8sCluster | "new" | null>(null);
  const [stateFilter, setStateFilter] = useState<"all" | "enabled" | "disabled">("all");
  const filtered = useMemo(
    () =>
      clusters.data?.filter(
        (c) => stateFilter === "all" || (stateFilter === "enabled" ? c.enabled : !c.enabled),
      ),
    [clusters.data, stateFilter],
  );
  const del = useApiMutation(
    (name: string) =>
      api(`/admin/observability/k8s-clusters/${encodeURIComponent(name)}`, { method: "DELETE" }),
    {
      success: "Cluster removed",
      invalidate: [k8sClustersQuery.queryKey],
      onSuccess: () => void invalidateLive(q),
    },
  );
  const test = useApiMutation(
    (name: string) =>
      api<ProbeResult>(`/admin/observability/k8s-clusters/${encodeURIComponent(name)}/test`, {
        method: "POST",
      }),
    {
      onSuccess: (r) => reportProbe(r),
    },
  );
  const cols: Column<K8sCluster>[] = [
    {
      id: "name",
      header: "Cluster",
      sortValue: (c) => c.name,
      cell: (c) => (
        <>
          <p className="readout font-semibold text-ink">{c.name}</p>
          <p className="truncate text-caption text-ink-muted">{c.api_url}</p>
        </>
      ),
    },
    {
      id: "ns",
      header: "Namespaces",
      className: "hidden md:table-cell",
      sortValue: (c) => c.namespaces.join(", "),
      cell: (c) => c.namespaces.join(", ") || "All",
    },
    {
      id: "state",
      header: "State",
      sortValue: (c) => (c.enabled ? 1 : 0),
      cell: (c) => (
        <StatusBadge
          health={c.enabled ? "ok" : "idle"}
          label={c.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    ...(readOnly
      ? []
      : [
          {
            id: "actions",
            header: <span className="sr-only">Actions</span>,
            align: "right" as const,
            cell: (c: K8sCluster) => (
              <RowActions
                actions={[
                  {
                    icon: PlugZap,
                    label: `Test ${c.name}`,
                    loading: test.isPending && test.variables === c.name,
                    onClick: () => test.mutate(c.name),
                  },
                  {
                    icon: Pencil,
                    label: `Edit ${c.name}`,
                    onClick: () => setEditing(c),
                  },
                  {
                    icon: Trash2,
                    label: `Delete ${c.name}`,
                    tone: "danger",
                    onClick: async () => {
                      if (
                        await confirm({
                          title: `Remove ${c.name}?`,
                          body: "Workloads from this cluster leave the deployments view. The cluster itself is not changed.",
                          confirmLabel: "Remove",
                          danger: true,
                        })
                      )
                        del.mutate(c.name);
                    },
                  },
                ]}
              />
            ),
          },
        ]),
  ];
  return (
    <Panel>
      <PanelHeader
        title="Kubernetes clusters"
        description="Clusters whose inference workloads are listed above."
        actions={
          !readOnly && (
            <Button size="sm" onClick={() => setEditing("new")}>
              <Plus className="size-4" aria-hidden /> Add cluster
            </Button>
          )
        }
      />
      <DataTable<K8sCluster>
        caption="Kubernetes clusters"
        rows={filtered}
        columns={cols}
        rowKey={(c) => c.name}
        loading={clusters.isLoading}
        searchText={(c) => `${c.name} ${c.api_url} ${c.namespaces.join(" ")}`}
        searchLabel="Filter clusters"
        toolbar={
          <Select
            aria-label="Filter clusters by state"
            className="w-36"
            value={stateFilter}
            onChange={(e) => setStateFilter(e.target.value as typeof stateFilter)}
          >
            <option value="all">All states</option>
            <option value="enabled">Enabled</option>
            <option value="disabled">Disabled</option>
          </Select>
        }
        empty={
          <EmptyState title="No clusters registered">
            Add a cluster with an API URL and a read-only service-account token.
          </EmptyState>
        }
      />
      {editing && (
        <K8sDialog
          target={editing === "new" ? undefined : editing}
          onClose={() => setEditing(null)}
        />
      )}
    </Panel>
  );
}

function K8sDialog({ target, onClose }: { target?: K8sCluster; onClose: () => void }) {
  const [nameErr, setNameErr] = useState<string>();
  const [name, setName] = useState(target?.name ?? "");
  const [apiUrl, setApiUrl] = useState(target?.api_url ?? "");
  const [token, setToken] = useState("");
  const [ca, setCa] = useState("");
  const [namespaces, setNamespaces] = useState((target?.namespaces ?? []).join(", "));
  const [verify, setVerify] = useState(target?.verify_tls ?? true);
  const [scrape, setScrape] = useState(target?.scrape_metrics ?? true);
  const [enabled, setEnabled] = useState(target?.enabled ?? true);
  const save = useApiMutation(
    () => {
      const body: Record<string, unknown> = {
        api_url: apiUrl,
        verify_tls: verify,
        namespaces: namespaces
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean),
        scrape_metrics: scrape,
        enabled,
      };
      // An empty token keeps the stored one on edit (the API returns it masked).
      if (token) body.token = token;
      if (ca) body.ca_cert = ca;
      if (target)
        return api(`/admin/observability/k8s-clusters/${encodeURIComponent(target.name)}`, {
          method: "PUT",
          body,
        });
      return api("/admin/observability/k8s-clusters", { method: "POST", body: { name, ...body } });
    },
    {
      success: target ? "Cluster saved" : "Cluster added",
      invalidate: [k8sClustersQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={target ? `Edit ${target.name}` : "Add Kubernetes cluster"}
      size="md"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const nameBad = !target && !NAME.test(name);
          setNameErr(
            nameBad ? "Use 1 to 64 letters, digits, dots, dashes or underscores." : undefined,
          );
          if (nameBad) return;
          save.mutate(undefined);
        }}
        className="grid gap-4 md:grid-cols-2"
      >
        {!target && (
          <Field label="Name" hint="Letters, digits, dots, dashes, underscores." error={nameErr}>
            {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
        )}
        <Field label="API URL" hint="https://… or in-cluster">
          {(p) => <Input {...p} value={apiUrl} onChange={(e) => setApiUrl(e.target.value)} />}
        </Field>
        <Field
          label="Token"
          hint={
            target?.token
              ? `Stored (${target.token}). Leave blank to keep it.`
              : "Read-only service-account token."
          }
        >
          {(p) => (
            <Input
              {...p}
              type="password"
              autoComplete="off"
              value={token}
              onChange={(e) => setToken(e.target.value)}
            />
          )}
        </Field>
        <Field label="Namespaces" hint="Comma-separated. Blank watches all namespaces.">
          {(p) => (
            <Input {...p} value={namespaces} onChange={(e) => setNamespaces(e.target.value)} />
          )}
        </Field>
        <Field
          label={
            target?.has_ca_cert
              ? "CA certificate (stored; paste to replace)"
              : "CA certificate (PEM)"
          }
          className="md:col-span-2"
        >
          {(p) => <Textarea {...p} rows={3} value={ca} onChange={(e) => setCa(e.target.value)} />}
        </Field>
        <div className="flex flex-wrap gap-x-6 gap-y-2 md:col-span-2">
          <Checkbox
            label="Verify TLS"
            checked={verify}
            onChange={(e) => setVerify(e.target.checked)}
          />
          <Checkbox
            label="Read engine metrics"
            checked={scrape}
            onChange={(e) => setScrape(e.target.checked)}
          />
          <Checkbox
            label="Enabled"
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
          />
        </div>
        <div className="flex justify-end gap-2 md:col-span-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            {target ? "Save" : "Add cluster"}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}
