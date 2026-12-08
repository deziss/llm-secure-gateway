import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Download, Plus, Upload } from "lucide-react";
import { type FormEvent, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Dialog } from "@/components/ui/dialog";
import { Checkbox, Field, Select, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { alertMetricsQuery, alertRulesQuery, alertSummaryQuery } from "./api";
import type { AlertRule } from "./types";

const csv = (s: string) =>
  s
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);

const invalidateAlerts = (qc: ReturnType<typeof useQueryClient>) => {
  void qc.invalidateQueries({ queryKey: alertRulesQuery.queryKey });
  void qc.invalidateQueries({ queryKey: alertSummaryQuery.queryKey });
};

/** Rules table actions: test, enable/disable, edit, delete (custom rules only). */
export function useRuleActions() {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const test = useApiMutation(
    (id: string) =>
      api<{ ok: boolean; would_fire?: boolean; fired_now?: boolean }>(
        `/admin/alerts/rules/${encodeURIComponent(id)}/test`,
        { method: "POST", body: { send: false } },
      ),
    {
      onSuccess: (r) =>
        r.would_fire
          ? toast.warning("The rule would fire now against current data.")
          : toast.success("The rule would not fire right now."),
    },
  );
  const toggle = useApiMutation(
    ({ id, enabled }: { id: string; enabled: boolean }) =>
      api(`/admin/alerts/rules/${encodeURIComponent(id)}`, { method: "PATCH", body: { enabled } }),
    {
      success: (_r, v) => (v.enabled ? "Rule turned on" : "Rule turned off"),
      onSuccess: () => invalidateAlerts(qc),
    },
  );
  const remove = useApiMutation(
    (id: string) => api(`/admin/alerts/rules/${encodeURIComponent(id)}`, { method: "DELETE" }),
    {
      success: "Rule deleted",
      onSuccess: () => invalidateAlerts(qc),
    },
  );
  const removeWithConfirm = async (r: AlertRule) => {
    if (
      await confirm({
        title: `Delete ${r.name}?`,
        body: "The rule stops firing. Past incidents stay in the history.",
        confirmLabel: "Delete",
        danger: true,
      })
    )
      remove.mutate(r.id);
  };
  return { test, toggle, removeWithConfirm };
}

export function RuleDialog({ target, onClose }: { target?: AlertRule; onClose: () => void }) {
  const qc = useQueryClient();
  const metrics = useQuery(alertMetricsQuery);
  const [name, setName] = useState(target?.name ?? "");
  const [metric, setMetric] = useState(target?.metric ?? "");
  const [comparator, setComparator] = useState(target?.comparator ?? ">=");
  const [threshold, setThreshold] = useState(String(target?.threshold ?? ""));
  const [windowS, setWindowS] = useState(String(target?.window_s ?? 60));
  const [severity, setSeverity] = useState(target?.severity ?? "warning");
  const [cooldown, setCooldown] = useState(String(target?.cooldown_s ?? 300));
  const [channels, setChannels] = useState<string[]>(target?.channels ?? ["webhook"]);
  const [advanced, setAdvanced] = useState(
    (target?.channels ?? []).filter((c) => !["webhook", "email", "com0"].includes(c)).join(", "),
  );
  const [targets, setTargets] = useState((target?.target_filter ?? []).join(", "));
  const [description, setDescription] = useState(target?.description ?? "");
  const [err, setErr] = useState<string>();

  const save = useApiMutation(
    () => {
      const num = Number(threshold);
      const allChannels = [...channels, ...csv(advanced)];
      const common = {
        name: name.trim(),
        comparator,
        threshold: num,
        window_s: Number(windowS) || 0,
        severity,
        cooldown_s: Number(cooldown) || 0,
        channels: allChannels,
        target_filter: csv(targets),
        description: description.trim() || null,
      };
      if (target)
        return api(`/admin/alerts/rules/${encodeURIComponent(target.id)}`, {
          method: "PATCH",
          body: common,
        });
      return api("/admin/alerts/rules", { method: "POST", body: { ...common, metric } });
    },
    {
      success: target ? "Rule saved" : "Rule created",
      onSuccess: () => {
        invalidateAlerts(qc);
        onClose();
      },
    },
  );
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!name.trim()) return setErr("Give the rule a name.");
    if (!Number.isFinite(Number(threshold)) || threshold.trim() === "")
      return setErr("Threshold must be a number.");
    setErr(undefined);
    save.mutate(undefined);
  };
  const toggleChannel = (c: string, on: boolean) =>
    setChannels(on ? [...channels, c] : channels.filter((x) => x !== c));
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={target ? `Edit ${target.name}` : "New alert rule"}
      size="lg"
    >
      <form onSubmit={submit} className="grid gap-4 md:grid-cols-2">
        <Field label="Name" className="md:col-span-2">
          {(p) => <Input {...p} value={name} onChange={(e) => setName(e.target.value)} />}
        </Field>
        <Field
          label="Metric"
          hint={target ? "Metric cannot change on an existing rule." : undefined}
        >
          {(p) => (
            <Select
              {...p}
              value={metric}
              disabled={!!target}
              onChange={(e) => setMetric(e.target.value)}
            >
              <option value="">Choose a metric</option>
              {metrics.data?.metrics.map((m) => (
                <option key={m.metric} value={m.metric}>
                  {m.metric} ({m.unit})
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Condition">
          {(p) => (
            <Select {...p} value={comparator} onChange={(e) => setComparator(e.target.value)}>
              {(metrics.data?.comparators ?? [">=", "<=", "drop_pct"]).map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Threshold">
          {(p) => (
            <Input
              {...p}
              type="number"
              step="any"
              value={threshold}
              onChange={(e) => setThreshold(e.target.value)}
            />
          )}
        </Field>
        <Field label="Window (seconds)" hint="0 means instant.">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={0}
              value={windowS}
              onChange={(e) => setWindowS(e.target.value)}
            />
          )}
        </Field>
        <Field label="Severity">
          {(p) => (
            <Select {...p} value={severity} onChange={(e) => setSeverity(e.target.value)}>
              {(metrics.data?.severities ?? ["info", "warning", "critical"]).map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Cooldown (seconds)">
          {(p) => (
            <Input
              {...p}
              type="number"
              min={0}
              value={cooldown}
              onChange={(e) => setCooldown(e.target.value)}
            />
          )}
        </Field>
        <fieldset className="grid gap-2 md:col-span-2">
          <legend className="text-sm font-medium text-ink">Channels</legend>
          <div className="flex flex-wrap gap-x-6 gap-y-2">
            {["webhook", "email", "com0"].map((c) => (
              <Checkbox
                key={c}
                label={c}
                checked={channels.includes(c)}
                onChange={(e) => toggleChannel(c, e.target.checked)}
              />
            ))}
          </div>
          <Field label="Other channels" hint="Comma-separated webhook URLs (https://…).">
            {(p) => <Input {...p} value={advanced} onChange={(e) => setAdvanced(e.target.value)} />}
          </Field>
        </fieldset>
        <Field
          label="Targets"
          hint="Comma-separated globs. Blank matches all."
          className="md:col-span-2"
        >
          {(p) => <Input {...p} value={targets} onChange={(e) => setTargets(e.target.value)} />}
        </Field>
        <Field label="Description" className="md:col-span-2">
          {(p) => (
            <Textarea
              {...p}
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          )}
        </Field>
        {err && (
          <p className="text-sm text-down md:col-span-2" role="alert">
            {err}
          </p>
        )}
        <div className="flex justify-end gap-2 md:col-span-2">
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" loading={save.isPending}>
            {target ? "Save rule" : "Create rule"}
          </Button>
        </div>
      </form>
    </Dialog>
  );
}

/** Export the rules document as a download, import one from a file, and send a test alert. */
export function RuleTools() {
  const qc = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [channel, setChannel] = useState("webhook");
  const exportRules = async () => {
    try {
      const doc = await api<unknown>("/admin/alerts/rules/export");
      const url = URL.createObjectURL(
        new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" }),
      );
      const a = Object.assign(document.createElement("a"), {
        href: url,
        download: "alert-rules.json",
      });
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      toast.error("Could not export the rules. Try again.");
    }
  };
  const importRules = useApiMutation(
    async (file: File) => {
      const doc = JSON.parse(await file.text()) as {
        format?: string;
        format_version?: number;
        rules?: unknown[];
      };
      if (!Array.isArray(doc.rules)) throw new Error("This file has no rules list.");
      return api<{ created?: number; updated?: number }>("/admin/alerts/rules/import", {
        method: "POST",
        body: {
          format: doc.format,
          format_version: doc.format_version ?? 1,
          rules: doc.rules,
          update_existing: true,
        },
      });
    },
    {
      success: "Rules imported",
      invalidate: [alertRulesQuery.queryKey],
      onSuccess: () => invalidateAlerts(qc),
    },
  );
  const sendTest = useApiMutation(
    () =>
      api<{ ok: boolean; message?: string }>("/admin/alerts/test-alert", {
        method: "POST",
        body: { channel },
      }),
    {
      onSuccess: (r) =>
        r.ok
          ? toast.success(r.message ?? "Test alert sent")
          : toast.error(r.message ?? "Delivery failed"),
    },
  );
  return (
    <div className="flex flex-wrap items-end gap-2">
      <Button variant="secondary" size="sm" onClick={() => void exportRules()}>
        <Download className="size-4" aria-hidden /> Export rules
      </Button>
      <Button variant="secondary" size="sm" onClick={() => fileRef.current?.click()}>
        <Upload className="size-4" aria-hidden /> Import rules
      </Button>
      <input
        ref={fileRef}
        type="file"
        accept="application/json,.json"
        className="sr-only"
        aria-label="Import rules file"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = "";
          if (f) importRules.mutate(f);
        }}
      />
      <Field label="Test channel" className="w-40">
        {(p) => (
          <Select {...p} value={channel} onChange={(e) => setChannel(e.target.value)}>
            <option value="webhook">Webhook</option>
            <option value="email">Email</option>
            <option value="com0">Com0</option>
          </Select>
        )}
      </Field>
      <Button
        variant="secondary"
        size="sm"
        loading={sendTest.isPending}
        onClick={() => sendTest.mutate(undefined)}
      >
        Send test alert
      </Button>
    </div>
  );
}

export function RuleAddButton({ onOpen }: { onOpen: () => void }) {
  return (
    <Button size="sm" onClick={onOpen}>
      <Plus className="size-4" aria-hidden /> New rule
    </Button>
  );
}
