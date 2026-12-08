import { useQuery, useQueryClient } from "@tanstack/react-query";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox, Field, Select, Switch } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { StatusBadge } from "@/components/ui/status";
import { api } from "@/lib/api";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { com0Query, inboxQuery } from "./api";
import type { Com0Config, InboxItem, ProbeResult } from "./types";

const CHANNELS = ["IN_APP", "EMAIL", "SMS", "WHATSAPP", "PUSH"];

function stateOf(cfg: Com0Config): { health: "ok" | "idle" | "unknown"; label: string } {
  if (!cfg.configured)
    return { health: "unknown", label: cfg.has_api_key ? "Enabled flag off" : "Not configured" };
  return cfg.enabled
    ? { health: "ok", label: "Active" }
    : { health: "idle", label: "Configured, off" };
}

export function Com0Panel({ cfg, isAdmin }: { cfg: Com0Config; isAdmin: boolean }) {
  const qc = useQueryClient();
  const [enabled, setEnabled] = useState(cfg.enabled);
  const [baseUrl, setBaseUrl] = useState(cfg.base_url);
  const [projectId, setProjectId] = useState(cfg.project_id);
  const [channel, setChannel] = useState(cfg.alert_channel);
  const [recipients, setRecipients] = useState(cfg.recipients);
  const [workflow, setWorkflow] = useState(cfg.inbox_workflow);
  const [sender, setSender] = useState(cfg.sender);
  const [apiKey, setApiKey] = useState("");
  const [clearKey, setClearKey] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string }>();
  const st = stateOf(cfg);

  const body = () => ({
    enabled,
    base_url: baseUrl,
    project_id: projectId,
    alert_channel: channel,
    recipients,
    inbox_workflow: workflow,
    sender,
    api_key: clearKey ? "__clear__" : apiKey || undefined,
    clear_api_key: clearKey,
  });
  const save = useApiMutation(
    () => api<Com0Config>("/admin/notifications/com0", { method: "PUT", body: body() }),
    {
      success: "Com0 settings saved",
      onSuccess: () => {
        setApiKey("");
        setClearKey(false);
        void qc.invalidateQueries({ queryKey: com0Query.queryKey });
        void qc.invalidateQueries({ queryKey: inboxQuery.queryKey });
      },
    },
  );
  const test = useApiMutation(
    () =>
      api<ProbeResult>("/admin/notifications/com0/test", {
        method: "POST",
        body: {
          base_url: baseUrl,
          api_key: apiKey || undefined,
          project_id: projectId,
          alert_channel: channel,
          recipients,
          inbox_workflow: workflow,
          sender,
        },
      }),
    {
      onSuccess: (r) =>
        setResult({ ok: r.ok, text: r.message ?? r.error ?? (r.ok ? "Sent" : "Failed") }),
    },
  );
  const submit = (e: FormEvent) => {
    e.preventDefault();
    save.mutate(undefined);
  };
  return (
    <Panel>
      <PanelHeader
        title="Com0 notifications"
        description="Send alerts to the Com0 inbox and workflow."
        actions={<StatusBadge health={st.health} label={st.label} />}
      />
      {isAdmin ? (
        <form onSubmit={submit} className="grid gap-4 p-4 md:grid-cols-2">
          <Switch checked={enabled} onCheckedChange={setEnabled} label="Enabled" />
          <Field label="Alert channel">
            {(p) => (
              <Select {...p} value={channel} onChange={(e) => setChannel(e.target.value)}>
                {CHANNELS.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Base URL" hint="Leave blank for the default Com0 endpoint.">
            {(p) => <Input {...p} value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} />}
          </Field>
          <Field label="Project ID">
            {(p) => (
              <Input {...p} value={projectId} onChange={(e) => setProjectId(e.target.value)} />
            )}
          </Field>
          <Field
            label="API key"
            hint={
              cfg.has_api_key
                ? "Stored encrypted. Leave blank to keep it."
                : "Stored encrypted once saved."
            }
          >
            {(p) => (
              <Input
                {...p}
                type="password"
                autoComplete="off"
                placeholder={cfg.has_api_key ? "•••• stored" : "com0_live_…"}
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
              />
            )}
          </Field>
          <Checkbox
            label="Remove stored key on save"
            checked={clearKey}
            onChange={(e) => setClearKey(e.target.checked)}
          />
          <Field label="Recipients" hint="Comma-separated addresses or user IDs.">
            {(p) => (
              <Input {...p} value={recipients} onChange={(e) => setRecipients(e.target.value)} />
            )}
          </Field>
          <Field label="Inbox workflow">
            {(p) => <Input {...p} value={workflow} onChange={(e) => setWorkflow(e.target.value)} />}
          </Field>
          <Field label="Sender">
            {(p) => <Input {...p} value={sender} onChange={(e) => setSender(e.target.value)} />}
          </Field>
          {result && (
            <p
              role="status"
              className={
                result.ok ? "text-sm text-ok md:col-span-2" : "text-sm text-down md:col-span-2"
              }
            >
              {result.text}
            </p>
          )}
          <div className="flex flex-wrap justify-end gap-2 md:col-span-2">
            <Button
              variant="secondary"
              loading={test.isPending}
              onClick={() => test.mutate(undefined)}
            >
              Send test
            </Button>
            <Button type="submit" loading={save.isPending}>
              Save
            </Button>
          </div>
        </form>
      ) : (
        <p className="p-4 text-sm text-ink-muted">Only admins can change the Com0 settings.</p>
      )}
    </Panel>
  );
}

const inboxTitle = (n: InboxItem) => n.subject ?? n.title ?? "Notification";
const inboxBody = (n: InboxItem) => {
  const b = n.body ?? n.text ?? n.message ?? "";
  return b.length > 220 ? `${b.slice(0, 220)}…` : b;
};
const isRead = (n: InboxItem) => !!(n.readAt || n.read || n.isRead);

/** Inbox feed from Com0, with mark-read and mark-all-read. Shown only when Com0 is configured. */
export function InboxPanel() {
  const qc = useQueryClient();
  const inbox = useQuery(inboxQuery);
  const markOne = useApiMutation(
    (id: string | number) =>
      api(`/admin/notifications/inbox/${encodeURIComponent(String(id))}/op`, {
        method: "POST",
        body: { op: "read" },
      }),
    {
      onSuccess: () => void qc.invalidateQueries({ queryKey: inboxQuery.queryKey }),
    },
  );
  const markAll = useApiMutation(
    () => api("/admin/notifications/inbox/read-all", { method: "POST", body: {} }),
    {
      success: "All notifications marked read",
      onSuccess: () => void qc.invalidateQueries({ queryKey: inboxQuery.queryKey }),
    },
  );
  const items = inbox.data?.items ?? [];
  const unread = inbox.data?.counts?.unread ?? 0;
  return (
    <Panel>
      <PanelHeader
        title="Inbox"
        description="Notifications delivered to the Com0 inbox."
        actions={
          <>
            {unread > 0 && <StatusBadge health="warn" label={`${unread} unread`} />}
            <Button size="sm" variant="secondary" onClick={() => void inbox.refetch()}>
              Refresh
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={unread === 0}
              loading={markAll.isPending}
              onClick={() => markAll.mutate(undefined)}
            >
              Mark all read
            </Button>
          </>
        }
      />
      {items.length === 0 ? (
        <p className="p-4 text-sm text-ink-muted">
          {inbox.isError ? "The inbox could not be loaded." : "No notifications yet."}
        </p>
      ) : (
        <ul className="divide-y divide-hairline">
          {items.map((n) => (
            <li key={String(n.id)} className="flex items-start gap-3 px-4 py-3">
              <span
                aria-hidden
                className={`mt-1.5 size-2 shrink-0 rounded-full ${isRead(n) ? "bg-hairline" : "bg-accent"}`}
              />
              <div className="min-w-0 flex-1">
                <p
                  className={
                    isRead(n) ? "text-sm text-ink-muted" : "text-sm font-semibold text-ink"
                  }
                >
                  {inboxTitle(n)}
                </p>
                <p className="mt-0.5 break-words text-caption text-ink-muted">{inboxBody(n)}</p>
                <p className="mt-1 text-micro text-ink-muted">
                  {fmtAge(n.createdAt ?? n.created_at ?? null)}
                </p>
              </div>
              {!isRead(n) && (
                <Button size="sm" variant="ghost" onClick={() => markOne.mutate(n.id)}>
                  Mark read
                </Button>
              )}
            </li>
          ))}
        </ul>
      )}
    </Panel>
  );
}
