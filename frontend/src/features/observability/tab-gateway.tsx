import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import type { AlignedData } from "uplot";
import { axis, smoothPath, token, UPlotChart } from "@/components/chart/uplot-chart";
import { Button } from "@/components/ui/button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Field, Textarea } from "@/components/ui/field";
import { EmptyState, Stat } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import { atLeast, obsMode, useUIContext } from "@/features/session/api";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { groupsQuery, obsLiveQuery } from "./api";
import { dashOr, fmtBytes, fmtFixed, fmtPctOr } from "./fmt";
import type { ObsPayload } from "./types";

const SAMPLE_LIMIT = 300;

interface Sample {
  t: number;
  rss: number;
  inflight: number;
}

/** Ring buffer of RSS and in-flight bytes, one sample per live frame. Lives as long as the tab is open. */
function useMemorySamples(live: ObsPayload): Sample[] {
  const [samples, setSamples] = useState<Sample[]>([]);
  const last = useRef<string>("");
  useEffect(() => {
    if (last.current === live.generated_at) return;
    last.current = live.generated_at;
    const inflight = live.models.reduce(
      (a, m) => a + ((m as { inflight_bytes?: number | null }).inflight_bytes ?? 0),
      0,
    );
    const rss = live.process?.rss_bytes ?? NaN;
    setSamples((prev) => [
      ...prev.slice(-(SAMPLE_LIMIT - 1)),
      { t: Date.now() / 1000, rss, inflight },
    ]);
  }, [live]);
  return samples;
}

export function GatewayTab({ live }: { live: ObsPayload }) {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const p = live.process ?? {};
  const samples = useMemorySamples(live);
  const data = useMemo<AlignedData>(
    () => [
      samples.map((s) => s.t),
      samples.map((s) => (Number.isFinite(s.rss) ? s.rss : null)),
      samples.map((s) => s.inflight),
    ],
    [samples],
  );
  const threads = [...(p.threads ?? [])].sort(
    (a, b) => b.user_s + b.system_s - (a.user_s + a.system_s),
  );
  const inflightRows = live.models
    .map((m) => ({
      key: `${m.server}/${m.model}`,
      label: `${m.model} @ ${m.server}`,
      bytes: (m as { inflight_bytes?: number | null }).inflight_bytes ?? 0,
    }))
    .filter((r) => r.bytes > 0)
    .sort((a, b) => b.bytes - a.bytes);

  const threadCols: Column<{ id: number; user_s: number; system_s: number }>[] = [
    {
      id: "thread",
      header: "Thread",
      sortValue: (t) => t.id,
      cell: (t) => <span className="readout">{t.id}</span>,
    },
    {
      id: "user",
      header: "User s",
      align: "right",
      sortValue: (t) => t.user_s,
      cell: (t) => <span className="readout">{fmtFixed(t.user_s, 2)}</span>,
    },
    {
      id: "system",
      header: "System s",
      align: "right",
      sortValue: (t) => t.system_s,
      cell: (t) => <span className="readout">{fmtFixed(t.system_s, 2)}</span>,
    },
  ];
  const inflightCols: Column<{ key: string; label: string; bytes: number }>[] = [
    {
      id: "model",
      header: "Model",
      sortValue: (r) => r.label,
      cell: (r) => <span className="block truncate">{r.label}</span>,
    },
    {
      id: "bytes",
      header: "Bytes",
      align: "right",
      sortValue: (r) => r.bytes,
      cell: (r) => <span className="readout">{fmtBytes(r.bytes)}</span>,
    },
  ];

  return (
    <div className="space-y-4">
      <Panel>
        <PanelHeader title="Gateway process" description={`Instance ${live.instance}`} />
        <dl className="grid grid-cols-2 gap-4 p-4 md:grid-cols-4">
          <Stat label="PID" value={dashOr(p.pid)} />
          <Stat label="Resident memory" value={fmtBytes(p.rss_bytes)} />
          <Stat label="CPU" value={fmtPctOr(p.cpu_percent)} />
          <Stat label="Threads" value={dashOr(p.num_threads)} />
          <Stat label="Open files" value={dashOr(p.num_fds)} />
          <Stat label="Async tasks" value={dashOr(p.asyncio_tasks)} />
          <Stat label="GC counts" value={p.gc_counts ? p.gc_counts.join(" / ") : "—"} />
        </dl>
      </Panel>

      <Panel>
        <PanelHeader
          title="Memory history"
          description={`Resident memory and buffered in-flight bytes over the last ${samples.length} live updates.`}
        />
        <div className="p-4">
          {samples.length < 2 ? (
            <p className="text-sm text-ink-muted">Samples appear as the live feed updates.</p>
          ) : (
            <UPlotChart
              data={data}
              height={220}
              label="Resident memory and in-flight bytes over time"
              build={() => ({
                legend: { show: true, live: true },
                cursor: { points: { show: false } },
                scales: { x: { time: true } },
                axes: [axis(), axis({ size: 64, values: (_u, v) => v.map((n) => fmtBytes(n)) })],
                series: [
                  {},
                  {
                    label: "Resident",
                    stroke: token("chart-1"),
                    width: 2,
                    paths: smoothPath,
                    points: { show: false },
                    spanGaps: true,
                    value: (_u, v) => fmtBytes(v),
                  },
                  {
                    label: "In flight",
                    stroke: token("ink-muted"),
                    width: 2,
                    paths: smoothPath,
                    points: { show: false },
                    value: (_u, v) => fmtBytes(v),
                  },
                ],
              })}
            />
          )}
        </div>
      </Panel>

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel>
          <PanelHeader title="Threads" description="CPU seconds per thread since start." />
          {threads.length === 0 ? (
            <p className="p-4 text-sm text-ink-muted">
              Thread details are not available on this platform.
            </p>
          ) : (
            <DataTable
              compact
              pageSize={15}
              caption="Threads"
              rows={threads}
              columns={threadCols}
              rowKey={(t) => String(t.id)}
              searchText={(t) => String(t.id)}
              searchLabel="Filter threads"
            />
          )}
        </Panel>
        <Panel>
          <PanelHeader
            title="In-flight bytes per model"
            description="Response bytes buffered right now."
          />
          {inflightRows.length === 0 ? (
            <p className="p-4 text-sm text-ink-muted">No responses are being buffered.</p>
          ) : (
            <DataTable
              compact
              pageSize={15}
              caption="In-flight bytes per model"
              rows={inflightRows}
              columns={inflightCols}
              rowKey={(r) => r.key}
              searchText={(r) => r.label}
              searchLabel="Filter models"
            />
          )}
        </Panel>
      </div>

      {/* Toggling allocation tracing is a full-plan action; a live-only plan still sees its state. */}
      <TracemallocPanel process={p} isAdmin={isAdmin && obsMode(ctx) === "full"} />
      <GroupOverrides isAdmin={isAdmin} />
    </div>
  );
}

function TracemallocPanel({
  process: p,
  isAdmin,
}: {
  process: ObsPayload["process"];
  isAdmin: boolean;
}) {
  const qc = useQueryClient();
  const tm = p.tracemalloc;
  const toggle = useApiMutation(
    (enable: boolean) =>
      api("/admin/observability/tracemalloc", { method: "POST", body: { enable } }),
    {
      success: (_r, enable) => (enable ? "Allocation tracing on" : "Allocation tracing off"),
      onSuccess: () => void qc.invalidateQueries({ queryKey: obsLiveQuery.queryKey }),
    },
  );
  return (
    <Panel>
      <PanelHeader
        title="Allocation tracing"
        description="Where memory is allocated. Tracing slows the gateway, so leave it off unless you are hunting a leak."
        actions={
          <>
            <StatusBadge
              health={tm?.enabled ? "warn" : "idle"}
              label={tm?.enabled ? "On" : "Off"}
            />
            {isAdmin && (
              <Button
                size="sm"
                variant="secondary"
                loading={toggle.isPending}
                onClick={() => toggle.mutate(!tm?.enabled)}
              >
                {tm?.enabled ? "Turn off" : "Turn on"}
              </Button>
            )}
          </>
        }
      />
      {tm?.enabled && tm.top.length > 0 ? (
        <DataTable
          compact
          pageSize={15}
          caption="Top allocation sites"
          rows={tm.top}
          rowKey={(t) => t.site}
          searchText={(t) => t.site}
          searchLabel="Filter allocation sites"
          columns={[
            {
              id: "site",
              header: "Site",
              sortValue: (t) => t.site,
              cell: (t) => <span className="readout block truncate">{t.site}</span>,
            },
            {
              id: "size",
              header: "Size",
              align: "right",
              sortValue: (t) => t.size_bytes,
              cell: (t) => <span className="readout">{fmtBytes(t.size_bytes)}</span>,
            },
            {
              id: "blocks",
              header: "Blocks",
              align: "right",
              sortValue: (t) => t.count,
              cell: (t) => <span className="readout">{t.count.toLocaleString()}</span>,
            },
          ]}
        />
      ) : (
        <p className="p-4 text-sm text-ink-muted">
          {tm?.enabled ? "Collecting the first snapshot." : "Allocation tracing is off."}
        </p>
      )}
    </Panel>
  );
}

/** Model group overrides, one per line: `group name = model-a, model-b`. Saved as a map of group to models. */
function GroupOverrides({ isAdmin }: { isAdmin: boolean }) {
  const g = useQuery(groupsQuery);
  const [text, setText] = useState<string>();
  const [err, setErr] = useState<string>();
  const current =
    text ??
    Object.entries(g.data?.overrides ?? {})
      .map(([k, v]) => `${k} = ${v.join(", ")}`)
      .join("\n");
  const save = useApiMutation(
    () => {
      const overrides: Record<string, string[]> = {};
      for (const raw of current.split("\n")) {
        const line = raw.trim();
        if (!line) continue;
        const idx = line.indexOf("=");
        if (idx < 1) throw new Error(`Line "${line}" needs the form group = model, model`);
        const name = line.slice(0, idx).trim();
        const models = line
          .slice(idx + 1)
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean);
        overrides[name] = models;
      }
      return api("/admin/observability/groups", { method: "PUT", body: { overrides } });
    },
    {
      success: "Group overrides saved",
      invalidate: [groupsQuery.queryKey, obsLiveQuery.queryKey],
      onSuccess: () => setText(undefined),
    },
  );
  return (
    <Panel>
      <PanelHeader
        title="Model group overrides"
        description="Put models that share a family into one group. Names are matched as written."
      />
      <form
        className="grid gap-3 p-4"
        onSubmit={(e) => {
          e.preventDefault();
          setErr(undefined);
          try {
            save.mutate(undefined);
          } catch (x) {
            setErr(x instanceof Error ? x.message : "Check the lines.");
          }
        }}
      >
        {g.isError && <p className="text-sm text-down">Overrides could not be loaded.</p>}
        <Field
          label="Overrides"
          hint={isAdmin ? "One group per line." : "Only admins can change overrides."}
          error={err}
        >
          {(p) => (
            <Textarea
              {...p}
              rows={6}
              readOnly={!isAdmin}
              value={current}
              onChange={(e) => setText(e.target.value)}
            />
          )}
        </Field>
        {isAdmin && (
          <div className="flex justify-end">
            <Button type="submit" loading={save.isPending}>
              Save overrides
            </Button>
          </div>
        )}
        {!g.data && !g.isError && (
          <EmptyState title="Loading overrides">Hang on a moment.</EmptyState>
        )}
      </form>
    </Panel>
  );
}
