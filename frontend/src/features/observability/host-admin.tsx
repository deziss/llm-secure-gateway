import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Pencil, Plus, Trash2, Zap } from "lucide-react";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { gpuHostsQuery, k8sClustersQuery, nodeHostsQuery, obsLiveQuery } from "./api";
import type { GpuHostRow, K8sCluster, NodeHostRow, ProbeResult } from "./types";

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

export function GpuHostAdmin({ serverNames }: { serverNames: string[] }) {
  const q = useQueryClient();
  const confirm = useConfirm();
  const hosts = useGpuHosts();
  const [editing, setEditing] = useState<GpuHostRow | "new" | null>(null);
  const [linking, setLinking] = useState(false);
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
  const cols: Column<GpuHostRow>[] = [
    {
      id: "name",
      header: "Name",
      sortValue: (h) => h.name,
      cell: (h) => (
        <>
          <p className="readout font-semibold text-ink">{h.name}</p>
          <p className="truncate text-caption text-ink-muted">
            {h.source} · {h.url}
          </p>
        </>
      ),
    },
    {
      id: "state",
      header: "State",
      cell: (h) => (
        <StatusBadge
          health={h.enabled ? "ok" : "idle"}
          label={h.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (h) => (
        <div className="flex justify-end gap-1">
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Test ${h.name}`}
            loading={test.isPending && test.variables === h.name}
            onClick={() => test.mutate(h.name)}
          >
            <Zap className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Edit ${h.name}`}
            onClick={() => setEditing(h)}
          >
            <Pencil className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Delete ${h.name}`}
            onClick={async () => {
              if (
                await confirm({
                  title: `Remove ${h.name}?`,
                  body: "The host stops reporting GPUs. Linked model servers keep their settings.",
                  confirmLabel: "Remove",
                  danger: true,
                })
              )
                del.mutate(h.name);
            }}
          >
            <Trash2 className="size-4" aria-hidden />
          </Button>
        </div>
      ),
    },
  ];
  return (
    <Panel>
      <PanelHeader
        title="GPU hosts"
        description="Machines that report GPU utilisation, memory and processes."
        actions={
          <>
            <Button
              size="sm"
              variant="secondary"
              onClick={() => setLinking(true)}
              disabled={!serverNames.length || !hosts.data?.length}
            >
              Link a model server
            </Button>
            <Button size="sm" onClick={() => setEditing("new")}>
              <Plus className="size-4" aria-hidden /> Add host
            </Button>
          </>
        }
      />
      <DataTable<GpuHostRow>
        caption="GPU hosts"
        rows={hosts.data}
        columns={cols}
        rowKey={(h) => h.name}
        loading={hosts.isLoading}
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
    </Panel>
  );
}

function useGpuHosts() {
  return useQuery(gpuHostsQuery);
}

function GpuHostDialog({ target, onClose }: { target?: GpuHostRow; onClose: () => void }) {
  const [name, setName] = useState(target?.name ?? "");
  const [url, setUrl] = useState(target?.url ?? "");
  const [source, setSource] = useState<GpuHostRow["source"]>(target?.source ?? "agent");
  const [enabled, setEnabled] = useState(target?.enabled ?? true);
  const [nameErr, setNameErr] = useState<string>();
  const [urlErr, setUrlErr] = useState<string>();
  const save = useApiMutation(
    () =>
      target
        ? api(`/admin/observability/gpu-hosts/${encodeURIComponent(target.name)}`, {
            method: "PUT",
            body: { url, source, enabled },
          })
        : api("/admin/observability/gpu-hosts", {
            method: "POST",
            body: { name, url, source, enabled },
          }),
    {
      success: target ? "GPU host saved" : "GPU host added",
      invalidate: [gpuHostsQuery.queryKey],
      onSuccess: () => onClose(),
    },
  );
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const nameBad = !target && !NAME.test(name);
    const urlBad = !/^https?:\/\//.test(url);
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
        <Field label="URL" hint="Where the gateway reaches the agent or exporter." error={urlErr}>
          {(p) => (
            <Input
              {...p}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="http://gpu-1:9400"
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

export function NodeHostAdmin() {
  const q = useQueryClient();
  const confirm = useConfirm();
  const nodes = useQuery(nodeHostsQuery);
  const [editing, setEditing] = useState<NodeHostRow | "new" | null>(null);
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
  const cols: Column<NodeHostRow>[] = [
    {
      id: "name",
      header: "Name",
      sortValue: (n) => n.name,
      cell: (n) => (
        <>
          <p className="readout font-semibold text-ink">{n.name}</p>
          <p className="truncate text-caption text-ink-muted">
            {n.source} · {n.url}
          </p>
        </>
      ),
    },
    {
      id: "state",
      header: "State",
      cell: (n) => (
        <StatusBadge
          health={n.enabled ? "ok" : "idle"}
          label={n.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (n) => (
        <div className="flex justify-end gap-1">
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Test ${n.name}`}
            loading={test.isPending && test.variables === n.name}
            onClick={() => test.mutate(n.name)}
          >
            <Zap className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Edit ${n.name}`}
            onClick={() => setEditing(n)}
          >
            <Pencil className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Delete ${n.name}`}
            onClick={async () => {
              if (
                await confirm({
                  title: `Remove ${n.name}?`,
                  body: "The node stops reporting CPU, memory and containers.",
                  confirmLabel: "Remove",
                  danger: true,
                })
              )
                del.mutate(n.name);
            }}
          >
            <Trash2 className="size-4" aria-hidden />
          </Button>
        </div>
      ),
    },
  ];
  return (
    <Panel>
      <PanelHeader
        title="Node hosts"
        description="Machines reporting CPU, memory, disk and containers."
        actions={
          <Button size="sm" onClick={() => setEditing("new")}>
            <Plus className="size-4" aria-hidden /> Add node
          </Button>
        }
      />
      <DataTable<NodeHostRow>
        caption="Node hosts"
        rows={nodes.data}
        columns={cols}
        rowKey={(n) => n.name}
        loading={nodes.isLoading}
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
    </Panel>
  );
}

function NodeHostDialog({ target, onClose }: { target?: NodeHostRow; onClose: () => void }) {
  const [name, setName] = useState(target?.name ?? "");
  const [url, setUrl] = useState(target?.url ?? "");
  const [source, setSource] = useState(target?.source ?? "node_exporter");
  const [enabled, setEnabled] = useState(target?.enabled ?? true);
  const save = useApiMutation(
    () =>
      target
        ? api(`/admin/observability/node-hosts/${encodeURIComponent(target.name)}`, {
            method: "PUT",
            body: { url, source, enabled },
          })
        : api("/admin/observability/node-hosts", {
            method: "POST",
            body: { name, url, source, enabled },
          }),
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
          if (!target && !NAME.test(name)) return;
          save.mutate(undefined);
        }}
        className="grid gap-4"
      >
        {!target && (
          <Field label="Name">
            {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
          </Field>
        )}
        <Field label="Source">
          {(p) => (
            <Select {...p} value={source} onChange={(e) => setSource(e.target.value)}>
              <option value="node_exporter">node_exporter</option>
              <option value="cadvisor">cAdvisor</option>
              <option value="linux_agent" disabled>
                Linux agent (not available yet)
              </option>
            </Select>
          )}
        </Field>
        <Field label="URL">
          {(p) => (
            <Input
              {...p}
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="http://node-1:9100/metrics"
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

export function K8sAdmin() {
  const q = useQueryClient();
  const confirm = useConfirm();
  const clusters = useQuery(k8sClustersQuery);
  const [editing, setEditing] = useState<K8sCluster | "new" | null>(null);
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
      cell: (c) => c.namespaces.join(", ") || "All",
    },
    {
      id: "state",
      header: "State",
      cell: (c) => (
        <StatusBadge
          health={c.enabled ? "ok" : "idle"}
          label={c.enabled ? "Enabled" : "Disabled"}
        />
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (c) => (
        <div className="flex justify-end gap-1">
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Test ${c.name}`}
            loading={test.isPending && test.variables === c.name}
            onClick={() => test.mutate(c.name)}
          >
            <Zap className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Edit ${c.name}`}
            onClick={() => setEditing(c)}
          >
            <Pencil className="size-4" aria-hidden />
          </Button>
          <Button
            size="sm"
            variant="ghost"
            aria-label={`Delete ${c.name}`}
            onClick={async () => {
              if (
                await confirm({
                  title: `Remove ${c.name}?`,
                  body: "Workloads from this cluster leave the deployments view. The cluster itself is not changed.",
                  confirmLabel: "Remove",
                  danger: true,
                })
              )
                del.mutate(c.name);
            }}
          >
            <Trash2 className="size-4" aria-hidden />
          </Button>
        </div>
      ),
    },
  ];
  return (
    <Panel>
      <PanelHeader
        title="Kubernetes clusters"
        description="Clusters whose inference workloads are listed above."
        actions={
          <Button size="sm" onClick={() => setEditing("new")}>
            <Plus className="size-4" aria-hidden /> Add cluster
          </Button>
        }
      />
      <DataTable<K8sCluster>
        caption="Kubernetes clusters"
        rows={clusters.data}
        columns={cols}
        rowKey={(c) => c.name}
        loading={clusters.isLoading}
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
          if (!target && !NAME.test(name)) return;
          save.mutate(undefined);
        }}
        className="grid gap-4 md:grid-cols-2"
      >
        {!target && (
          <Field label="Name" hint="Letters, digits, dots, dashes, underscores.">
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
