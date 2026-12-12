import { useQuery } from "@tanstack/react-query";
import { Link2, Unplug } from "lucide-react";
import { useEffect, useRef } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import {
  connectUpstream,
  disconnectUpstream,
  type McpGrant,
  myConnectionsQuery,
  myUpstreamAccountsQuery,
  oauthKeys,
  revokeMyConnection,
  type UpstreamAccount,
  upstreamKeys,
} from "./oauth-api";
import { resourceLabel, safeAuthorizeUrl, upstreamResult } from "./oauth-logic";

export interface ConnectedAppsSearch {
  connect?: string;
  upstream?: string;
  status?: "connected" | "error";
  reason?: string;
}

/** Every signed-in user: MCP apps connected with their account, revocable. */
export function ConnectedAppsPage({ search = {} }: { search?: ConnectedAppsSearch }) {
  const mine = useQuery(myConnectionsQuery);
  const confirm = useConfirm();
  const revoke = useApiMutation((g: McpGrant) => revokeMyConnection(g.id), {
    success: (_r, g) => `Disconnected ${g.client_name}`,
    invalidate: [oauthKeys.mine],
  });

  const onRevoke = async (g: McpGrant) => {
    if (
      await confirm({
        title: `Disconnect ${g.client_name}?`,
        body: "The app loses access immediately and has to ask you again to reconnect.",
        confirmLabel: "Disconnect",
        danger: true,
      })
    ) {
      revoke.mutate(g);
    }
  };

  return (
    <Page>
      <PageHeader
        title="Connected apps"
        description="MCP clients you allowed to use gateway tools with your account. Each acts for one project and only sees the tools that project may use."
      />
      <Panel>
        <PanelHeader title="Apps" />
        {mine.isError ? (
          <p className="p-4 text-sm text-ink">Couldn't load your connected apps.</p>
        ) : mine.isPending ? (
          <div className="grid gap-2 p-4">
            <Skeleton className="h-10" />
          </div>
        ) : (
          <DataTable
            caption="Connected apps"
            rows={mine.data}
            columns={grantColumns({ onRevoke, showUser: false })}
            rowKey={(g) => g.id}
            searchText={(g) => `${g.client_name} ${g.client_domain} ${g.owner_name ?? ""}`}
            searchLabel="Filter apps"
            initialSort={{ id: "created", desc: true }}
            empty={
              <EmptyState icon={<Unplug aria-hidden />} title="No connected apps">
                When you approve an MCP client such as Claude Desktop, VS Code or Cursor, it shows
                up here.
              </EmptyState>
            }
          />
        )}
      </Panel>
      <UpstreamAccounts search={search} />
    </Page>
  );
}

/** Per-user upstream accounts (oauth_user servers): connect / disconnect. */
function UpstreamAccounts({ search }: { search: ConnectedAppsSearch }) {
  const accounts = useQuery(myUpstreamAccountsQuery);
  const confirm = useConfirm();
  const reported = useRef(false);

  useEffect(() => {
    if (reported.current) return;
    const res = upstreamResult(search);
    if (res) {
      reported.current = true;
      if (res.ok) toast.success(res.message);
      else toast.error(res.message);
    }
  }, [search]);

  // Only this button starts an upstream authorization (CSRF-protected POST);
  // a link from an MCP client can point here but never starts it.
  const connect = useApiMutation((a: UpstreamAccount) => connectUpstream(a.slug), {
    onSuccess: (res) => {
      const target = safeAuthorizeUrl(res.authorize_url);
      if (target) window.location.assign(target);
      else toast.error("The upstream authorization URL is not valid.");
    },
  });
  const disconnect = useApiMutation((a: UpstreamAccount) => disconnectUpstream(a.slug), {
    success: (_r, a) => `Disconnected your ${a.name} account`,
    invalidate: [upstreamKeys.mine],
  });

  const onDisconnect = async (a: UpstreamAccount) => {
    if (
      await confirm({
        title: `Disconnect ${a.name}?`,
        body: "The gateway deletes your stored tokens. Tools from this server stop working for you until you connect again.",
        confirmLabel: "Disconnect",
        danger: true,
      })
    ) {
      disconnect.mutate(a);
    }
  };

  if (accounts.isSuccess && accounts.data.length === 0) return null;

  const columns: Column<UpstreamAccount>[] = [
    {
      id: "server",
      header: "MCP server",
      sortValue: (a) => a.name,
      cell: (a) => (
        <div className="grid gap-0.5">
          <span className="flex flex-wrap items-center gap-1.5 font-medium">
            {a.name}
            {search.connect === a.slug && !a.connected && (
              <Badge tone="warn">Needs connecting</Badge>
            )}
            {!a.available && <Badge tone="warn">Unavailable</Badge>}
          </span>
          <span className="readout text-caption text-ink-muted">{a.slug}</span>
        </div>
      ),
    },
    {
      id: "state",
      header: "Account",
      sortValue: (a) => (a.connected ? 1 : 0),
      cell: (a) =>
        a.connected ? (
          <span className="text-sm">Connected {a.connected_at ? fmtAge(a.connected_at) : ""}</span>
        ) : (
          <span className="text-sm text-ink-muted">Not connected</span>
        ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (a) =>
        a.connected ? (
          <RowActions
            actions={[
              {
                icon: Unplug,
                label: `Disconnect ${a.name}`,
                tone: "danger",
                onClick: () => onDisconnect(a),
              },
            ]}
          />
        ) : (
          <Button
            onClick={() => connect.mutate(a)}
            disabled={!a.available}
            loading={connect.isPending && connect.variables?.slug === a.slug}
          >
            <Link2 aria-hidden className="size-4" />
            Connect
          </Button>
        ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Upstream accounts"
        description="Some MCP servers act as you, with your own account there. Connect them here; MCP clients only see their tools after you do."
      />
      {accounts.isError ? (
        <p className="p-4 text-sm text-ink">Couldn't load your upstream accounts.</p>
      ) : accounts.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : (
        <DataTable
          caption="Upstream accounts"
          rows={accounts.data}
          columns={columns}
          rowKey={(a) => a.slug}
          searchText={(a) => `${a.name} ${a.slug}`}
          searchLabel="Filter servers"
          initialSort={{ id: "server", desc: false }}
        />
      )}
    </Panel>
  );
}

export function grantColumns({
  onRevoke,
  showUser,
}: {
  onRevoke: (g: McpGrant) => void;
  showUser: boolean;
}): Column<McpGrant>[] {
  const cols: Column<McpGrant>[] = [
    {
      id: "client",
      header: "App",
      sortValue: (g) => g.client_name,
      cell: (g) => (
        <div className="grid gap-0.5">
          <span className="flex flex-wrap items-center gap-1.5 font-medium">
            {g.client_name}
            {!g.client_trusted && <Badge tone="warn">Unverified</Badge>}
          </span>
          {g.client_domain && (
            <span className="readout text-caption text-ink-muted">{g.client_domain}</span>
          )}
        </div>
      ),
    },
  ];
  if (showUser) {
    cols.push({
      id: "user",
      header: "User",
      sortValue: (g) => g.user_email,
      cell: (g) => <span className="text-sm">{g.user_email}</span>,
    });
  }
  cols.push(
    {
      id: "project",
      header: "Project",
      sortValue: (g) => g.owner_name ?? g.owner_id ?? "",
      cell: (g) => <span className="text-sm">{g.owner_name ?? g.owner_id ?? "None"}</span>,
    },
    {
      id: "resource",
      header: "Access",
      sortValue: (g) => g.resource_path,
      cell: (g) => <span className="text-sm">{resourceLabel(g.resource_path)}</span>,
    },
    {
      id: "created",
      header: "Connected",
      sortValue: (g) => g.created_at ?? "",
      cell: (g) => <span className="text-sm">{fmtAge(g.created_at)}</span>,
    },
    {
      id: "used",
      header: "Last refreshed",
      sortValue: (g) => g.last_used_at ?? "",
      cell: (g) => (
        <span className="text-sm">{g.last_used_at ? fmtAge(g.last_used_at) : "Never"}</span>
      ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (g) => (
        <RowActions
          actions={[
            {
              icon: Unplug,
              label: `Disconnect ${g.client_name}`,
              tone: "danger",
              onClick: () => onRevoke(g),
            },
          ]}
        />
      ),
    },
  );
  return cols;
}
