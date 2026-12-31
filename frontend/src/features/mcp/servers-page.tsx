import { useQuery } from "@tanstack/react-query";
import { Activity, Pencil, Plus, ShieldCheck, Trash2, Wrench } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status";
import { useUIContext } from "@/features/session/api";
import { useApiMutation } from "@/lib/mutation";
import { deleteServer, type McpServer, mcpKeys, quotaQuery, serversQuery, testServer } from "./api";
import { clientConfig, quotaMessage, serverHealth, transportLabel } from "./logic";
import { PermissionsDialog } from "./permissions-dialog";
import { ServerDialog } from "./server-dialogs";
import { ToolsDrawer } from "./tools-drawer";

export function McpServersPage() {
  const ctx = useUIContext();
  const servers = useQuery(serversQuery);
  const quota = useQuery(quotaQuery);
  const confirm = useConfirm();
  const [dialog, setDialog] = useState<{ open: boolean; server: McpServer | null; n: number }>({
    open: false,
    server: null,
    n: 0,
  });
  const [toolsFor, setToolsFor] = useState<McpServer | null>(null);
  const [permsOpen, setPermsOpen] = useState(false);

  // The license limit comes from the UI context when the gateway reports it there,
  // otherwise from the MCP quota endpoint.
  const ctxLimits = ctx.limits as { max_mcp_servers?: number | null } | undefined;
  const limit =
    ctxLimits && "max_mcp_servers" in ctxLimits ? ctxLimits.max_mcp_servers : quota.data?.limit;
  const count = quota.data?.count ?? servers.data?.length ?? 0;
  const banner = quotaMessage(limit, count);
  const atLimit = limit != null && count >= limit;
  const cfg = clientConfig(window.location.origin);

  const test = useApiMutation((s: McpServer) => testServer(s.slug), {
    success: (r, s) =>
      r.ok
        ? `${s.slug}: ${r.era} MCP ${r.version ?? ""} in ${r.latency_ms} ms`
        : `${s.slug} did not answer: ${r.error ?? "error"}`,
    invalidate: [mcpKeys.servers],
  });
  const remove = useApiMutation((s: McpServer) => deleteServer(s.slug), {
    success: (_r, s) => `MCP server '${s.slug}' deleted`,
    invalidate: [mcpKeys.servers, mcpKeys.quota, mcpKeys.permissions],
  });

  const openDialog = (server: McpServer | null) =>
    setDialog((d) => ({ open: true, server, n: d.n + 1 }));

  const onDelete = async (s: McpServer) => {
    if (
      await confirm({
        title: `Delete MCP server ${s.slug}?`,
        body: "Its tools disappear from every client and its tool permissions are removed.",
        confirmLabel: "Delete server",
        danger: true,
      })
    ) {
      remove.mutate(s);
    }
  };

  const columns: Column<McpServer>[] = [
    {
      id: "slug",
      header: "Server",
      sortValue: (s) => s.slug,
      cell: (s) => (
        <div className="grid gap-0.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="readout font-semibold">{s.slug}</span>
            <Badge tone={s.transport === "stdio" ? "accent" : "neutral"}>
              {transportLabel(s.transport)}
            </Badge>
          </div>
          <span className="text-caption text-ink-muted">
            {s.transport === "stdio" && s.stdio_command
              ? [s.stdio_command, ...(s.stdio_args ?? [])].join(" ")
              : s.url}
          </span>
        </div>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (s) => serverHealth(s).label,
      cell: (s) => {
        const h = serverHealth(s);
        return (
          <div className="grid gap-1">
            <StatusBadge health={h.health} label={h.label} />
            {s.last_error && (
              <span className="line-clamp-2 text-caption text-ink-muted">{s.last_error}</span>
            )}
          </div>
        );
      },
    },
    {
      id: "protocol",
      header: "Protocol",
      sortValue: (s) => s.protocol_version ?? "",
      cell: (s) =>
        s.protocol_era ? (
          <span className="readout text-sm">
            {s.protocol_era} {s.protocol_version}
          </span>
        ) : (
          <span className="text-ink-faint">Unknown</span>
        ),
    },
    {
      id: "tools",
      header: "Tools",
      sortValue: (s) => s.tool_counts.active ?? 0,
      cell: (s) => (
        <span className="flex flex-wrap items-center gap-1.5">
          <span>{s.tool_counts.active ?? 0} active</span>
          {(s.tool_counts.changed ?? 0) > 0 && (
            <Badge tone="warn">{s.tool_counts.changed} need approval</Badge>
          )}
        </span>
      ),
    },
    {
      id: "auth",
      header: "Upstream auth",
      sortValue: (s) => s.auth_mode,
      cell: (s) =>
        s.transport === "stdio" ? (
          s.stdio_env_keys && s.stdio_env_keys.length > 0 ? (
            <span className="readout text-sm">
              {s.stdio_env_keys.length} env var{s.stdio_env_keys.length === 1 ? "" : "s"}
            </span>
          ) : (
            <span className="text-ink-faint">Local process</span>
          )
        ) : s.auth_mode === "static" ? (
          <span className="readout text-sm">{s.header_name}</span>
        ) : (
          <span className="text-ink-faint">None</span>
        ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (s) => (
        <RowActions
          actions={[
            {
              icon: Wrench,
              label: `Tools on ${s.slug}`,
              tone: "accent",
              onClick: () => setToolsFor(s),
            },
            {
              icon: Activity,
              label: `Test ${s.slug}`,
              loading: test.isPending && test.variables?.slug === s.slug,
              onClick: () => test.mutate(s),
            },
            { icon: Pencil, label: `Edit ${s.slug}`, onClick: () => openDialog(s) },
            {
              icon: Trash2,
              label: `Delete ${s.slug}`,
              tone: "danger",
              onClick: () => void onDelete(s),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <Page>
      <PageHeader
        title="MCP servers"
        description="Upstream Model Context Protocol servers, reached through one governed endpoint. Keys need the mcp:tools scope and a permission rule."
        actions={
          <>
            <Button variant="secondary" onClick={() => setPermsOpen(true)}>
              <ShieldCheck aria-hidden />
              Permissions
            </Button>
            <Button
              variant="primary"
              disabled={atLimit}
              title={atLimit ? "Plan limit reached" : undefined}
              onClick={() => openDialog(null)}
            >
              <Plus aria-hidden />
              Add server
            </Button>
          </>
        }
      />

      {banner && (
        <div
          role="status"
          className="rounded-panel border border-hairline bg-warn-soft px-4 py-3 text-sm text-ink"
        >
          {banner}
        </div>
      )}

      <Panel>
        <PanelHeader
          title="Connect a client"
          description="Point any MCP client at the gateway with a gateway API key. Tools appear as <server>__<tool>; use /mcp/<server> for one server with its original tool names."
        />
        <div className="grid gap-2 p-4 text-sm">
          <div className="flex flex-wrap items-center gap-x-2">
            <span className="w-full text-ink-muted sm:w-auto">Endpoint</span>
            <code className="readout min-w-0 flex-1 break-all sm:flex-none">{cfg.url}</code>
            <CopyButton value={cfg.url} label="Copy endpoint" />
          </div>
          <div className="flex flex-wrap items-center gap-x-2">
            <span className="w-full text-ink-muted sm:w-auto">Claude Code</span>
            <code className="readout min-w-0 flex-1 break-all sm:flex-initial">
              {cfg.claudeCode}
            </code>
            <CopyButton value={cfg.claudeCode} label="Copy command" />
          </div>
        </div>
      </Panel>

      <Panel>
        <PanelHeader title="Servers" />
        {servers.isError ? (
          <p className="p-4 text-sm text-ink">
            Couldn't load MCP servers. {servers.error instanceof Error ? servers.error.message : ""}
          </p>
        ) : servers.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="MCP servers"
            rows={servers.data}
            columns={columns}
            rowKey={(s) => s.slug}
            searchText={(s) =>
              `${s.slug} ${s.name} ${s.url} ${s.transport} ${s.stdio_command ?? ""}`
            }
            searchLabel="Filter servers"
            initialSort={{ id: "slug" }}
            empty={
              <EmptyState
                title="No MCP servers yet"
                action={
                  <Button variant="primary" onClick={() => openDialog(null)}>
                    Add server
                  </Button>
                }
              >
                Register a Streamable HTTP, HTTP+SSE, or local stdio MCP server. The gateway lists
                its tools, pins their definitions, and serves them to keys you allow.
              </EmptyState>
            }
          />
        )}
      </Panel>

      <ServerDialog
        key={`server-${dialog.n}`}
        open={dialog.open}
        server={dialog.server}
        stdioUpstreamsEnabled={servers.data?.[0]?.stdio_upstreams_enabled}
        onOpenChange={(o) => !o && setDialog((d) => ({ ...d, open: false }))}
      />
      <ToolsDrawer server={toolsFor} onOpenChange={(o) => !o && setToolsFor(null)} />
      <PermissionsDialog
        open={permsOpen}
        onOpenChange={setPermsOpen}
        servers={servers.data ?? []}
      />
    </Page>
  );
}
