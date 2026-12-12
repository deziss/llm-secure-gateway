import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Boxes, Pencil, PlugZap, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Flap, type FlapTone } from "@/components/ui/flap";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { type Health, StatusBadge } from "@/components/ui/status";
import { obsLiveQuery, rayReplicaSummary } from "@/features/dashboard/fleet";
import { obsMode, useUIContext } from "@/features/session/api";
import { tierLabel } from "@/features/settings/logic";
import { api } from "@/lib/api";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import {
  type CircuitRow,
  circuitQuery,
  enc,
  type ModelServer,
  serversKeys,
  serversQuery,
} from "./api";
import { type HealthView, useHealth } from "./health";
import { circuitView, serverTypeLabel } from "./logic";
import { ManageModelsDialog, ModelListDialog } from "./models-dialog";
import { ServerFormDialog } from "./server-form";

interface SyncResult {
  count: number;
  skipped?: boolean;
}

type Dialog = { kind: "form"; name?: string } | { kind: "list" | "models"; name: string } | null;

const FLAP: Record<HealthView["phase"], { word: string; tone: FlapTone }> = {
  checking: { word: "Checking", tone: "idle" },
  online: { word: "Online", tone: "ok" },
  offline: { word: "Offline", tone: "down" },
};

function HealthCell({ view }: { view?: HealthView }) {
  const phase = view?.phase ?? "checking";
  const f = FLAP[phase];
  let detail: string | null = null;
  if (view?.phase === "online" && view.result.checked_path) {
    detail = `${view.result.checked_path} HTTP ${view.result.http_status}`;
  } else if (view?.phase === "offline") {
    detail = view.error ?? "No probe path answered";
  }
  return (
    <div className="grid gap-1">
      <Flap word={f.word} status={f.tone} label={`Health: ${f.word}`} />
      {detail && <span className="readout text-micro text-ink-muted">{detail}</span>}
    </div>
  );
}

export function ServersPage() {
  const ctx = useUIContext();
  const isAdmin = ctx.user?.role === "admin";
  const qc = useQueryClient();
  const servers = useQuery(serversQuery);
  const circuit = useQuery(circuitQuery);
  // Live-only plans still get the in-memory server rows; engine details (deployments) need the full plan.
  const live = useQuery({ ...obsLiveQuery, enabled: obsMode(ctx) !== "off" });
  const engineByName = useMemo(
    () => new Map((live.data?.deployments?.engines ?? []).map((e) => [e.server, e])),
    [live.data],
  );
  const rows = servers.data;
  const names = useMemo(() => (rows ?? []).map((s) => s.name), [rows]);
  const { views, recheck } = useHealth(names);
  const [dialog, setDialog] = useState<Dialog>(null);
  const [typeFilter, setTypeFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");

  const circuitByName = useMemo(() => {
    const m = new Map<string, CircuitRow>();
    for (const c of circuit.data ?? []) m.set(c.name, c);
    return m;
  }, [circuit.data]);

  const backendTypes = useMemo(
    () => Array.from(new Set((rows ?? []).map((s) => s.backend_type))).sort(),
    [rows],
  );

  const filteredRows = useMemo(
    () =>
      rows?.filter((s) => {
        if (typeFilter && s.backend_type !== typeFilter) return false;
        if (statusFilter) {
          if (
            statusFilter === "online" ||
            statusFilter === "offline" ||
            statusFilter === "checking"
          ) {
            if ((views[s.name]?.phase ?? "checking") !== statusFilter) return false;
          } else if (circuitByName.get(s.name)?.state !== statusFilter) {
            return false;
          }
        }
        return true;
      }),
    [rows, typeFilter, statusFilter, views, circuitByName],
  );

  const byName = (name?: string): ModelServer | undefined =>
    name ? rows?.find((s) => s.name === name) : undefined;

  const syncOne = useApiMutation(
    (name: string) =>
      api<SyncResult>(`/admin/servers/${enc(name)}/sync-models`, { method: "POST" }),
    {
      success: (r, name) =>
        r.skipped
          ? `${name}: no model list to sync (endpoint server); ${r.count} configured models kept`
          : `${name}: ${r.count} models synced`,
      invalidate: [serversKeys.list, serversKeys.circuit],
    },
  );

  const syncAll = useApiMutation(
    async (list: string[]) => {
      const results = await Promise.allSettled(
        list.map((n) =>
          api<SyncResult>(`/admin/servers/${enc(n)}/sync-models`, { method: "POST" }),
        ),
      );
      const failed = list.filter((_, i) => results[i]?.status === "rejected");
      const skipped = list.filter((_, i) => {
        const r = results[i];
        return r?.status === "fulfilled" && r.value.skipped === true;
      });
      return { failed, skipped };
    },
    {
      onSuccess: ({ failed, skipped }, list) => {
        if (failed.length === 0)
          toast.success(
            skipped.length
              ? `${list.length - skipped.length} servers synced; ${skipped.join(", ")} kept configured models (no model list)`
              : `All ${list.length} servers synced`,
          );
        else
          toast.warning(
            `Sync incomplete: ${failed.join(", ")} did not return a model list. Check the base URL and API key.`,
          );
      },
      invalidate: [serversKeys.list, serversKeys.circuit],
    },
  );

  const removeServer = useApiMutation(
    (name: string) => api(`/admin/servers/${enc(name)}`, { method: "DELETE" }),
    {
      success: (_r, name) => `Server '${name}' removed`,
      invalidate: [serversKeys.list, serversKeys.circuit, ["ui-context"]],
    },
  );

  const confirm = useConfirm();
  const onDelete = async (s: ModelServer) => {
    const ok = await confirm({
      title: `Revoke ${s.name}?`,
      body: "Requests routed to this server stop at once. If an alias still points here, the gateway refuses the delete and says which one.",
      confirmLabel: "Revoke server",
      danger: true,
    });
    if (ok) removeServer.mutate(s.name);
  };

  const onTest = async (s: ModelServer) => {
    const view = await recheck(s.name);
    if (view.phase === "online") toast.success(`${s.name} is reachable`);
    else toast.error(`${s.name} is unreachable. No probe path answered in time.`);
  };

  const columns: Column<ModelServer>[] = [
    {
      id: "name",
      header: "Server",
      sortValue: (s) => s.name,
      cell: (s) => (
        <div className="min-w-0">
          <div className="font-semibold text-ink">{s.name}</div>
          <div className="readout truncate text-caption text-ink-muted">{s.base_url}</div>
        </div>
      ),
    },
    {
      id: "type",
      header: "Type and health",
      sortValue: (s) => `${views[s.name]?.phase ?? "checking"}-${s.backend_type}`,
      cell: (s) => (
        <div className="grid justify-items-start gap-2">
          <Badge>{serverTypeLabel(s.backend_type)}</Badge>
          <HealthCell view={views[s.name]} />
        </div>
      ),
    },
    {
      id: "circuit",
      header: "Circuit",
      sortValue: (s) => circuitByName.get(s.name)?.state ?? "",
      cell: (s) => {
        const c = circuitByName.get(s.name);
        if (!c) return <span className="text-caption text-ink-faint">No traffic yet</span>;
        const v = circuitView(c.state);
        return (
          <div className="grid justify-items-start gap-1">
            <StatusBadge health={v.tone as Health} label={v.label} />
            <span className="readout text-micro text-ink-muted">
              {c.avg_latency_ms != null
                ? `${Math.round(c.avg_latency_ms)} ms avg`
                : "no latency yet"}
            </span>
          </div>
        );
      },
    },
    {
      id: "models",
      header: "Models",
      align: "right",
      sortValue: (s) => s.models.length,
      cell: (s) => (
        <button
          type="button"
          className="readout rounded-control px-2 py-1 text-sm font-semibold text-ink underline-offset-4 hover:underline"
          onClick={() => setDialog({ kind: "list", name: s.name })}
          aria-label={`${s.models.length} models on ${s.name}. Show list.`}
        >
          {s.models.length}
        </button>
      ),
    },
    {
      id: "replicas",
      header: "Replicas",
      align: "right",
      className: "hidden md:table-cell",
      sortValue: (s) => rayReplicaSummary(engineByName.get(s.name))?.running ?? -1,
      cell: (s) => {
        const r = rayReplicaSummary(engineByName.get(s.name));
        if (!r) return <span className="text-caption text-ink-faint">—</span>;
        const other = Object.entries(r.states)
          .filter(([k]) => k !== "RUNNING")
          .map(([k, v]) => `${v} ${k.toLowerCase()}`)
          .join(", ");
        return (
          <span className="grid justify-items-end">
            <span className="readout text-sm font-semibold text-ink">
              {r.target != null ? `${r.running}/${r.target}` : r.running}
            </span>
            {other && <span className="text-micro text-warn">{other}</span>}
          </span>
        );
      },
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (s) => (
        <RowActions
          actions={[
            {
              icon: PlugZap,
              label: `Test ${s.name}`,
              onClick: () => void onTest(s),
              loading: views[s.name]?.phase === "checking",
            },
            {
              icon: RefreshCw,
              label: `Sync ${s.name} models`,
              onClick: () => syncOne.mutate(s.name),
              loading: syncOne.isPending && syncOne.variables === s.name,
            },
            {
              icon: Boxes,
              label: `Manage models on ${s.name}`,
              hidden: !(s.backend_type === "ollama" && isAdmin),
              onClick: () => setDialog({ kind: "models", name: s.name }),
            },
            {
              icon: Pencil,
              label: `Edit ${s.name}`,
              onClick: () => setDialog({ kind: "form", name: s.name }),
            },
            {
              icon: Trash2,
              label: `Delete ${s.name}`,
              tone: "danger",
              onClick: () => void onDelete(s),
            },
          ]}
        />
      ),
    },
  ];

  const listDialogServer = dialog && dialog.kind !== "form" ? byName(dialog.name) : undefined;
  const formServer = dialog?.kind === "form" ? byName(dialog.name) : undefined;
  const maxBackends = ctx.limits?.max_backends ?? null;
  const usedBackends = rows ? rows.length : (ctx.usage?.backends ?? 0);
  const atServerLimit = maxBackends !== null && usedBackends >= maxBackends;

  return (
    <Page>
      <PageHeader
        title="Model servers"
        description={
          maxBackends !== null ? (
            <span>
              Upstreams the gateway routes to ·{" "}
              <span className="readout">
                {usedBackends} of {maxBackends}
              </span>{" "}
              servers ({tierLabel(ctx.tier)})
              {atServerLimit && (
                <>
                  {" "}
                  ·{" "}
                  <Link
                    to="/settings"
                    search={{ tab: "license" }}
                    className="font-medium text-accent-fg underline"
                  >
                    Upgrade
                  </Link>
                </>
              )}
            </span>
          ) : (
            "Upstreams the gateway routes to. Health is probed on load; circuit state is the live breaker."
          )
        }
        actions={
          <>
            <Button
              variant="secondary"
              onClick={() => syncAll.mutate(names)}
              loading={syncAll.isPending}
              disabled={names.length === 0}
            >
              <RefreshCw aria-hidden />
              Sync all models
            </Button>
            <Button
              variant="primary"
              disabled={atServerLimit}
              title={
                atServerLimit
                  ? `Server limit reached (${maxBackends} on ${tierLabel(ctx.tier)}). Upgrade under Settings › License.`
                  : undefined
              }
              onClick={() => setDialog({ kind: "form" })}
            >
              <Plus aria-hidden />
              Add server
            </Button>
          </>
        }
      />

      {servers.isError ? (
        <Panel className="grid place-items-center gap-3 p-8 text-center">
          <p className="text-sm text-ink">
            Couldn't load model servers.{" "}
            {servers.error instanceof Error ? servers.error.message : ""}
          </p>
          <Button onClick={() => servers.refetch()}>Try again</Button>
        </Panel>
      ) : (
        <Panel>
          {servers.isPending ? (
            <div className="grid gap-2 p-4">
              <Skeleton className="h-10" />
              <Skeleton className="h-10" />
            </div>
          ) : (
            <DataTable
              caption="Model servers"
              rows={filteredRows}
              columns={columns}
              rowKey={(s) => s.name}
              searchText={(s) => `${s.name} ${s.base_url} ${s.backend_type}`}
              searchLabel="Filter servers"
              toolbar={
                <>
                  <Select
                    aria-label="Filter by backend type"
                    className="h-8 w-auto text-xs"
                    value={typeFilter}
                    onChange={(e) => setTypeFilter(e.target.value)}
                  >
                    <option value="">All types</option>
                    {backendTypes.map((t) => (
                      <option key={t} value={t}>
                        {serverTypeLabel(t)}
                      </option>
                    ))}
                  </Select>
                  <Select
                    aria-label="Filter by status or circuit"
                    className="h-8 w-auto text-xs"
                    value={statusFilter}
                    onChange={(e) => setStatusFilter(e.target.value)}
                  >
                    <option value="">All statuses</option>
                    <option value="online">Online</option>
                    <option value="offline">Offline</option>
                    <option value="checking">Checking</option>
                    <option value="closed">Circuit: Closed</option>
                    <option value="open">Circuit: Open</option>
                    <option value="half_open">Circuit: Half-open</option>
                    <option value="idle">Circuit: Idle</option>
                  </Select>
                </>
              }
              initialSort={{ id: "name" }}
              pageSize={25}
              empty={
                typeFilter || statusFilter ? (
                  "No servers match the selected filters."
                ) : (
                  <EmptyState
                    title="No model servers yet"
                    action={
                      <Button variant="primary" onClick={() => setDialog({ kind: "form" })}>
                        Add server
                      </Button>
                    }
                  >
                    Add an Ollama, vLLM or OpenAI-compatible server. Models appear here after the
                    first sync.
                  </EmptyState>
                )
              }
            />
          )}
        </Panel>
      )}

      {circuit.isError && (
        <p className="text-caption text-ink-muted">
          Circuit state is unavailable right now. Health above is still live.
        </p>
      )}
      {servers.dataUpdatedAt > 0 && (
        <p className="readout text-micro text-ink-faint">Listed {fmtAge(servers.dataUpdatedAt)}</p>
      )}

      <ServerFormDialog
        key={dialog?.kind === "form" ? `form-${dialog.name ?? "new"}` : "form-closed"}
        open={dialog?.kind === "form"}
        onOpenChange={(o) => !o && setDialog(null)}
        server={formServer}
      />
      <ModelListDialog server={listDialogServer} onOpenChange={(o) => !o && setDialog(null)} />
      <ManageModelsDialog
        server={dialog?.kind === "models" ? byName(dialog.name) : undefined}
        onOpenChange={(o) => {
          if (!o) {
            setDialog(null);
            void qc.invalidateQueries({ queryKey: serversKeys.list });
          }
        }}
      />
    </Page>
  );
}
