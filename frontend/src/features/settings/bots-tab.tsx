import { useQuery } from "@tanstack/react-query";
import { Bot as BotIcon, Pencil, Plus, RefreshCw, Trash2 } from "lucide-react";
import { type FormEvent, useId, useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { type ModelServer, serversQuery } from "@/features/servers/api";
import { serverTypeLabel } from "@/features/servers/logic";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { type Bot, botsQuery, settingsKeys } from "./api";
import {
  BOT_PLATFORMS,
  type BotValues,
  EMPTY_BOT,
  toBotPayload,
  validateBot,
  webhookPath,
} from "./logic";

/** Bot connectors. Visible to managers and admins. */
export function BotsTab() {
  const bots = useQuery(botsQuery);
  const servers = useQuery(serversQuery);
  const confirm = useConfirm();
  const [dialog, setDialog] = useState<{ bot?: Bot; n: number } | null>(null);
  const [platformFilter, setPlatformFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");

  const platforms = useMemo(
    () =>
      Array.from(
        new Set([
          ...BOT_PLATFORMS.filter((p) => p.enabled).map((p) => p.value),
          ...(bots.data ?? []).map((b) => b.platform),
        ]),
      ).sort(),
    [bots.data],
  );

  const filteredBots = useMemo(
    () =>
      bots.data?.filter((b) => {
        if (platformFilter && b.platform !== platformFilter) return false;
        if (statusFilter === "enabled" && !b.enabled) return false;
        if (statusFilter === "disabled" && b.enabled) return false;
        return true;
      }),
    [bots.data, platformFilter, statusFilter],
  );

  const toggle = useApiMutation(
    ({ id, enabled }: { id: number; enabled: boolean }) =>
      api<Bot>(`/admin/bots/${id}`, { method: "PATCH", body: { enabled } }),
    { invalidate: [settingsKeys.bots] },
  );
  const sync = useApiMutation(
    (id: number) => api<{ status: string }>(`/admin/bots/${id}/webhook/sync`, { method: "POST" }),
    {
      success: (r) =>
        r.status === "synced"
          ? "Webhook registered with Telegram"
          : "Nothing to sync for this platform",
    },
  );
  const remove = useApiMutation((id: number) => api(`/admin/bots/${id}`, { method: "DELETE" }), {
    success: "Bot deleted",
    invalidate: [settingsKeys.bots],
  });

  const serverType = (name: string) => servers.data?.find((s) => s.name === name)?.backend_type;

  const onDelete = async (b: Bot) => {
    const ok = await confirm({
      title: `Delete bot ${b.name}?`,
      body: "This also unregisters its webhook. Telegram stops delivering messages to it.",
      confirmLabel: "Delete bot",
      danger: true,
    });
    if (ok) remove.mutate(b.id);
  };

  const columns: Column<Bot>[] = [
    {
      id: "name",
      header: "Bot",
      sortValue: (b) => b.name,
      cell: (b) => (
        <div className="min-w-0">
          <div className="font-semibold text-ink">{b.name}</div>
          <div className="readout text-micro text-ink-muted">id {b.id}</div>
        </div>
      ),
    },
    {
      id: "platform",
      header: "Platform",
      sortValue: (b) => b.platform,
      cell: (b) => <Badge>{b.platform}</Badge>,
    },
    {
      id: "server",
      header: "Server and model",
      sortValue: (b) => b.backend_name,
      cell: (b) => (
        <div className="min-w-0">
          <div>
            {b.backend_name}
            {serverType(b.backend_name) && (
              <span className="text-ink-faint">
                {" "}
                · {serverTypeLabel(serverType(b.backend_name) ?? "")}
              </span>
            )}
          </div>
          <div className="readout text-micro text-ink-muted">
            {b.model_name || "server default model"}
          </div>
        </div>
      ),
    },
    {
      id: "webhook",
      header: "Webhook endpoint",
      sortValue: (b) => b.webhook_url ?? null,
      cell: (b) =>
        b.webhook_url ? (
          <div className="flex max-w-72 items-center gap-1.5">
            <span
              className="readout min-w-0 flex-1 truncate text-micro text-ink-muted"
              title={b.webhook_url}
            >
              {b.webhook_url}
            </span>
            <CopyButton value={b.webhook_url} label={`Copy webhook URL for ${b.name}`} />
          </div>
        ) : (
          <span
            className="readout block max-w-64 truncate text-micro text-ink-muted"
            title="The secret part is not returned by the API."
          >
            {`${webhookPath(b.platform, b.id)}<secret>`}
          </span>
        ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (b) => (b.enabled ? 1 : 0),
      cell: (b) => (
        <Switch
          checked={b.enabled}
          label={<span className="sr-only">Enabled for {b.name}</span>}
          onCheckedChange={(enabled) => toggle.mutate({ id: b.id, enabled })}
        />
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (b) => (
        <RowActions
          actions={[
            {
              icon: Pencil,
              label: `Edit ${b.name}`,
              onClick: () => setDialog({ bot: b, n: Date.now() }),
            },
            {
              icon: RefreshCw,
              label: `Force webhook sync for ${b.name}`,
              hidden: b.platform !== "telegram",
              onClick: () => sync.mutate(b.id),
            },
            {
              icon: Trash2,
              label: `Delete ${b.name}`,
              tone: "danger",
              onClick: () => void onDelete(b),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Bot connectors"
        description="Chat bots that forward messages to a model server. Telegram is supported today."
        icon={<BotIcon aria-hidden />}
        actions={
          <Button size="sm" variant="primary" onClick={() => setDialog({ n: Date.now() })}>
            <Plus aria-hidden />
            Add bot
          </Button>
        }
      />
      {bots.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : bots.isError ? (
        <p className="p-4 text-sm">
          Couldn't load bots. {bots.error instanceof Error ? bots.error.message : ""}
        </p>
      ) : (
        <DataTable
          caption="Bot connectors"
          rows={filteredBots}
          columns={columns}
          rowKey={(b) => String(b.id)}
          searchText={(b) => `${b.name} ${b.platform} ${b.backend_name}`}
          searchLabel="Filter bots"
          toolbar={
            <>
              <Select
                aria-label="Filter bots by platform"
                className="h-8 w-auto text-xs"
                value={platformFilter}
                onChange={(e) => setPlatformFilter(e.target.value)}
              >
                <option value="">All platforms</option>
                {platforms.map((pl) => (
                  <option key={pl} value={pl}>
                    {pl}
                  </option>
                ))}
              </Select>
              <Select
                aria-label="Filter bots by status"
                className="h-8 w-auto text-xs"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                <option value="">All statuses</option>
                <option value="enabled">Enabled</option>
                <option value="disabled">Disabled</option>
              </Select>
            </>
          }
          initialSort={{ id: "name" }}
          empty={
            platformFilter || statusFilter ? (
              "No bots match the selected filters."
            ) : (
              <EmptyState
                title="No bots registered"
                action={
                  <Button variant="primary" size="sm" onClick={() => setDialog({ n: Date.now() })}>
                    Add bot
                  </Button>
                }
              >
                Add a Telegram bot with its token from BotFather. It starts answering once its
                webhook is registered.
              </EmptyState>
            )
          }
        />
      )}
      <BotDialog
        key={dialog?.n ?? "closed"}
        open={dialog !== null}
        onOpenChange={(o) => !o && setDialog(null)}
        bot={dialog?.bot}
        servers={servers.data ?? []}
      />
    </Panel>
  );
}

function BotDialog({
  open,
  onOpenChange,
  bot,
  servers,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  bot?: Bot;
  servers: ModelServer[];
}) {
  const mode = bot ? "edit" : "create";
  const [v, setV] = useState<BotValues>(
    bot
      ? {
          name: bot.name,
          platform: bot.platform,
          token: "",
          backendName: bot.backend_name,
          modelName: bot.model_name ?? "",
          systemPrompt: bot.system_prompt ?? "",
          historyLimit: String(bot.history_limit),
        }
      : EMPTY_BOT,
  );
  const [errors, setErrors] = useState<Partial<Record<keyof BotValues, string>>>({});
  const listId = useId();
  const set = <K extends keyof BotValues>(k: K, val: BotValues[K]) =>
    setV((p) => ({ ...p, [k]: val }));
  const models = servers.find((s) => s.name === v.backendName)?.models ?? [];

  const save = useApiMutation(
    () =>
      mode === "create"
        ? api<Bot>("/admin/bots", { method: "POST", body: toBotPayload(v) })
        : api<Bot>(`/admin/bots/${bot?.id}`, { method: "PATCH", body: toBotPayload(v) }),
    {
      success:
        mode === "create" ? `Bot '${v.name.trim()}' added` : `Bot '${v.name.trim()}' updated`,
      invalidate: [settingsKeys.bots],
      onSuccess: () => onOpenChange(false),
    },
  );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const found = validateBot(v, mode);
    setErrors(found);
    if (Object.keys(found).length === 0) save.mutate(undefined);
  };

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      size="lg"
      title={mode === "create" ? "Add bot" : `Edit ${bot?.name}`}
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" type="submit" form="bot-form" loading={save.isPending}>
            {mode === "create" ? "Add bot" : "Save bot"}
          </Button>
        </>
      }
    >
      <form id="bot-form" onSubmit={submit} noValidate className="grid gap-4">
        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Name" error={errors.name}>
            {(p) => (
              <Input
                {...p}
                value={v.name}
                onChange={(e) => set("name", e.target.value)}
                autoComplete="off"
              />
            )}
          </Field>
          <Field label="Platform">
            {(p) => (
              <Select {...p} value={v.platform} onChange={(e) => set("platform", e.target.value)}>
                {BOT_PLATFORMS.map((pl) => (
                  <option
                    key={pl.value}
                    value={pl.value}
                    disabled={!pl.enabled && mode === "create"}
                  >
                    {pl.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        </div>

        <Field
          label="Token"
          error={errors.token}
          hint={
            mode === "edit"
              ? "Leave blank to keep the current token. Stored encrypted."
              : "From BotFather. Stored encrypted."
          }
        >
          {(p) => (
            <Input
              {...p}
              type="password"
              autoComplete="new-password"
              value={v.token}
              onChange={(e) => set("token", e.target.value)}
              placeholder={mode === "edit" ? "Unchanged" : ""}
            />
          )}
        </Field>

        <div className="grid gap-4 sm:grid-cols-2">
          <Field label="Target server" error={errors.backendName}>
            {(p) => (
              <Select
                {...p}
                value={v.backendName}
                onChange={(e) => set("backendName", e.target.value)}
              >
                <option value="">Choose a server</option>
                {servers.map((s) => (
                  <option key={s.name} value={s.name}>
                    {s.name}
                  </option>
                ))}
              </Select>
            )}
          </Field>
          <Field label="Model override" hint="Optional. Blank uses the server's default.">
            {(p) => (
              <>
                <Input
                  {...p}
                  className="readout"
                  list={listId}
                  value={v.modelName}
                  onChange={(e) => set("modelName", e.target.value)}
                  autoComplete="off"
                />
                <datalist id={listId}>
                  {models.map((m) => (
                    <option key={m} value={m} />
                  ))}
                </datalist>
              </>
            )}
          </Field>
        </div>

        <Field label="System prompt" hint="Optional. Sent with every conversation.">
          {(p) => (
            <Textarea
              {...p}
              rows={3}
              value={v.systemPrompt}
              onChange={(e) => set("systemPrompt", e.target.value)}
            />
          )}
        </Field>

        <Field
          label="Context thread limit"
          error={errors.historyLimit}
          hint="How many earlier messages the bot remembers, 0 to 100."
        >
          {(p) => (
            <Input
              {...p}
              type="number"
              min={0}
              max={100}
              className="readout max-w-32"
              value={v.historyLimit}
              onChange={(e) => set("historyLimit", e.target.value)}
            />
          )}
        </Field>
      </form>
    </Dialog>
  );
}
