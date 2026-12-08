import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import type { ObsCluster, ObsContainer, ObsEngine, ObsWorkload } from "@/features/dashboard/fleet";
import { atLeast, useUIContext } from "@/features/session/api";
import { fmtAge } from "@/lib/format";
import { dashOr, fmtFixed, fmtPctOr } from "./fmt";
import { K8sAdmin } from "./host-admin";
import { containerHealth, engineHealth, workloadHealth } from "./logic";
import type { ObsPayload } from "./types";

const num = (v: number | null | undefined) => (v == null ? "—" : v.toLocaleString());

const healthLabel = (h: string) => h.charAt(0).toUpperCase() + h.slice(1);

export function DeploymentsTab({ live }: { live: ObsPayload }) {
  const isAdmin = atLeast(useUIContext(), "admin");
  const d = live.deployments;
  if (!d) {
    return (
      <EmptyState title="Deployments are not reported yet">Wait for the next scrape.</EmptyState>
    );
  }
  const workloads = d.clusters.flatMap((c) => c.workloads);
  const unhealthy =
    workloads.filter(
      (w) => workloadHealth(w.status) === "down" || workloadHealth(w.status) === "warn",
    ).length +
    d.containers.filter((c) => containerHealth(c) === "down").length +
    d.engines.filter((e) => engineHealth(e.status) === "down").length;

  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-2 gap-4 md:grid-cols-4">
        <Stat label="Model servers" value={num(d.engines.length)} />
        <Stat label="Docker containers" value={num(d.containers.length)} />
        <Stat label="Kubernetes workloads" value={num(workloads.length)} />
        <Stat label="Unhealthy" value={num(unhealthy)} />
      </dl>

      <Panel>
        <PanelHeader
          title="Inference engines"
          description="Model servers the gateway scrapes directly."
        />
        {d.engines.length === 0 ? (
          <EmptyState title="No model servers configured">
            Add a model server on the Model servers page.
          </EmptyState>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[44rem] text-sm">
              <caption className="sr-only">Inference engines</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-4 [&>th]:py-2.5">
                  <th scope="col">Server</th>
                  <th scope="col">Engine</th>
                  <th scope="col">Status</th>
                  <th scope="col" className="text-right">
                    Running / waiting
                  </th>
                  <th scope="col" className="text-right">
                    KV cache
                  </th>
                  <th scope="col" className="text-right">
                    Gen tok/s
                  </th>
                  <th scope="col">Kubernetes</th>
                </tr>
              </thead>
              <tbody>
                {d.engines.map((e) => (
                  <EngineRow key={e.server} e={e} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel>
        <PanelHeader
          title="Docker containers"
          description="Inference containers the GPU agents found on their hosts."
        />
        {d.docker_errors.length > 0 && (
          <p className="border-b border-hairline px-4 py-2 text-caption text-warn">
            Docker discovery: {d.docker_errors.map((x) => `${x.host}: ${x.error}`).join(" · ")}
          </p>
        )}
        {d.containers.length === 0 ? (
          <EmptyState title="No inference containers found">
            Containers appear when a GPU agent with Docker access reports them.
          </EmptyState>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[60rem] text-sm">
              <caption className="sr-only">Docker containers</caption>
              <thead>
                <tr className="sign text-left text-ink-muted [&>th]:px-4 [&>th]:py-2.5">
                  <th scope="col">Host</th>
                  <th scope="col">Container</th>
                  <th scope="col">Engine</th>
                  <th scope="col">Model</th>
                  <th scope="col">Image</th>
                  <th scope="col">State</th>
                  <th scope="col" className="text-right">
                    Restarts
                  </th>
                  <th scope="col">Compose</th>
                </tr>
              </thead>
              <tbody>
                {d.containers.map((c) => (
                  <ContainerRow key={`${c.host}/${c.name}`} c={c} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel>
        <PanelHeader title="Kubernetes" description="Workloads on the registered clusters." />
        {d.clusters.length === 0 ? (
          <EmptyState title="No Kubernetes clusters registered">
            Register a cluster on the observability settings to see its inference workloads.
          </EmptyState>
        ) : (
          <div className="divide-y divide-hairline">
            {d.clusters.map((c) => (
              <ClusterBlock key={c.name} c={c} />
            ))}
          </div>
        )}
      </Panel>
      {isAdmin && <K8sAdmin />}
    </div>
  );
}

function EngineRow({ e }: { e: ObsEngine }) {
  const errs = [
    e.error,
    e.ray_metrics_error && `metrics: ${e.ray_metrics_error}`,
    e.ray_dashboard_error && `dashboard: ${e.ray_dashboard_error}`,
  ].filter(Boolean);
  const apps = (e.ray_apps ?? []) as {
    name: string;
    status?: string;
    deployments?: { name: string; status?: string }[];
  }[];
  return (
    <>
      <tr className="border-t border-hairline [&>td]:px-4 [&>td]:py-2.5">
        <td>
          <p className="font-semibold text-ink">{e.server}</p>
          {errs.length > 0 && (
            <p className="text-caption text-down break-all">{errs.join(" · ")}</p>
          )}
        </td>
        <td>{e.kind ?? e.server_type ?? "—"}</td>
        <td>
          <StatusBadge health={engineHealth(e.status)} label={healthLabel(e.status ?? "unknown")} />
        </td>
        <td className="readout text-right">
          {e.running == null && e.waiting == null ? "—" : `${num(e.running)} / ${num(e.waiting)}`}
        </td>
        <td className="readout text-right">{fmtPctOr(e.kv_cache_pct)}</td>
        <td className="readout text-right">{fmtFixed(e.gen_tok_s, 1)}</td>
        <td className="text-caption">
          {e.k8s ? `${e.k8s.cluster}/${e.k8s.namespace}/${e.k8s.name} (${e.k8s.status})` : "—"}
        </td>
      </tr>
      {apps.map((app) => (
        <tr
          key={`${e.server}-${app.name}`}
          className="[&>td]:px-4 [&>td]:py-1.5 text-caption text-ink-muted"
        >
          <td className="pl-8" colSpan={2}>
            Ray app {app.name}
          </td>
          <td>{app.status ?? "—"}</td>
          <td colSpan={4}>
            {(app.deployments ?? [])
              .map((dep) => `${dep.name}: ${dep.status ?? "unknown"}`)
              .join(" · ") || "No deployments"}
          </td>
        </tr>
      ))}
    </>
  );
}

function ContainerRow({ c }: { c: ObsContainer }) {
  const health = containerHealth(c);
  const label = c.health ? `${c.state ?? "unknown"} · ${c.health}` : (c.state ?? "unknown");
  return (
    <tr className="border-t border-hairline [&>td]:px-4 [&>td]:py-2.5">
      <td>{c.host}</td>
      <td className="readout truncate">{c.name}</td>
      <td>{c.engine ?? "—"}</td>
      <td className="readout truncate">{dashOr(c.model)}</td>
      <td className="readout max-w-60 truncate text-caption">
        {c.image ? `${c.image}${c.image_tag ? `:${c.image_tag}` : ""}` : "—"}
      </td>
      <td>
        <div className="flex flex-wrap items-center gap-1">
          <StatusBadge health={health} label={label} />
          {c.oom_killed && <StatusBadge health="down" label="OOM killed" />}
        </div>
      </td>
      <td className="readout text-right">{num(c.restart_count)}</td>
      <td className="text-caption">
        {c.compose_project ? `${c.compose_project}/${c.compose_service ?? ""}` : "—"}
      </td>
    </tr>
  );
}

function ClusterBlock({ c }: { c: ObsCluster }) {
  return (
    <div className="space-y-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0">
          <p className="font-semibold text-ink">{c.name}</p>
          <p className="truncate text-caption text-ink-muted">
            {c.api_url ?? "in-cluster"} ·{" "}
            {c.namespaces.length ? c.namespaces.join(", ") : "all namespaces"}
            {c.fetched_at ? ` · ${fmtAge(c.fetched_at)}` : ""}
          </p>
        </div>
        <StatusBadge
          health={
            c.status === "ok"
              ? "ok"
              : c.status === "disabled"
                ? "idle"
                : c.status === "degraded"
                  ? "warn"
                  : c.status === "unsupported"
                    ? "idle"
                    : c.status === "unreachable"
                      ? "down"
                      : "unknown"
          }
          label={c.status}
        />
      </div>
      {c.error && <p className="text-caption text-down break-all">{c.error}</p>}
      {c.workloads.length === 0 ? (
        <p className="text-caption text-ink-muted">No inference workloads found in this cluster.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[52rem] text-sm">
            <caption className="sr-only">Workloads in {c.name}</caption>
            <thead>
              <tr className="sign text-left text-ink-muted [&>th]:px-3 [&>th]:py-2">
                <th scope="col">Workload</th>
                <th scope="col">Status</th>
                <th scope="col" className="text-right">
                  Ready / desired
                </th>
                <th scope="col" className="text-right">
                  Restarts
                </th>
                <th scope="col">Image</th>
                <th scope="col">Nodes</th>
                <th scope="col">Problems</th>
              </tr>
            </thead>
            <tbody>
              {c.workloads.map((w) => (
                <WorkloadRow key={`${w.namespace ?? ""}/${w.name}`} w={w} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function WorkloadRow({ w }: { w: ObsWorkload }) {
  return (
    <tr className="border-t border-hairline [&>td]:px-3 [&>td]:py-2">
      <td>
        <p className="readout font-semibold text-ink">{w.name}</p>
        {w.namespace && <p className="text-caption text-ink-muted">{w.namespace}</p>}
      </td>
      <td>
        <StatusBadge health={workloadHealth(w.status)} label={healthLabel(w.status)} />
      </td>
      <td className="readout text-right">
        {num(w.replicas_ready)} / {num(w.replicas_desired)}
      </td>
      <td className="readout text-right">{num(w.restarts)}</td>
      <td className="readout max-w-52 truncate text-caption">
        {w.image ? `${w.image}${w.image_tag ? `:${w.image_tag}` : ""}` : "—"}
      </td>
      <td className="text-caption">{w.nodes.join(", ") || "—"}</td>
      <td className="text-caption text-warn">{(w.problems ?? []).join("; ") || "—"}</td>
    </tr>
  );
}
