import { useQuery } from "@tanstack/react-query";
import { Unplug } from "lucide-react";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { type McpGrant, myConnectionsQuery, oauthKeys, revokeMyConnection } from "./oauth-api";
import { resourceLabel } from "./oauth-logic";

/** Every signed-in user: MCP apps connected with their account, revocable. */
export function ConnectedAppsPage() {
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
    </Page>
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
