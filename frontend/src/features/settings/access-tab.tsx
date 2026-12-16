import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Ban, KeyRound, Plus } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { CopyButton } from "@/components/ui/copy-button";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { EmptyState } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status";
import { hasCap, type UIContext } from "@/features/session/api";
import { api } from "@/lib/api";
import { fmtAge } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { type Invite, invitesQuery, settingsKeys } from "./api";
import { SettingSwitch, type SettingValues } from "./controls";
import { LimitsPanel } from "./limits-panel";
import { Divider } from "./parts";

export function AccessTab({
  ctx,
  isAdmin,
  values,
}: {
  ctx: UIContext;
  isAdmin: boolean;
  values: SettingValues;
}) {
  const invitesOn = hasCap(ctx, "invites");
  return (
    <div className="grid gap-4">
      {isAdmin && (
        <Panel>
          <PanelHeader title="Identity gates" description="Who can create an account." />
          <div className="p-4">
            <SettingSwitch
              settingKey="REQUIRE_INVITE"
              values={values}
              label="Require an invite to register"
              description="Restrict registration to people holding a valid invite code."
            />
          </div>
        </Panel>
      )}
      {isAdmin && <LimitsPanel values={values} />}
      <InvitesPanel enabled={invitesOn} />
    </div>
  );
}

function InvitesPanel({ enabled }: { enabled: boolean }) {
  const confirm = useConfirm();
  // Listing is open to managers; minting and revoking need the invites capability.
  const invites = useQuery(invitesQuery);
  const [statusFilter, setStatusFilter] = useState("");

  const filteredInvites = useMemo(
    () =>
      invites.data?.filter((i) => {
        if (statusFilter === "available" && i.is_used) return false;
        if (statusFilter === "exhausted" && !i.is_used) return false;
        return true;
      }),
    [invites.data, statusFilter],
  );
  const mint = useApiMutation(() => api<Invite>("/admin/invites", { method: "POST" }), {
    success: "Invite token created",
    invalidate: [settingsKeys.invites],
  });
  const revoke = useApiMutation(
    (code: string) => api(`/admin/invites/${encodeURIComponent(code)}`, { method: "DELETE" }),
    {
      success: "Invite revoked",
      invalidate: [settingsKeys.invites],
    },
  );

  const onRevoke = async (inv: Invite) => {
    const ok = await confirm({
      title: `Revoke invite ${inv.code}?`,
      body: inv.is_used
        ? "It has already been used. Revoking removes it from this list."
        : "Nobody can register with this code after this.",
      confirmLabel: "Revoke",
      danger: true,
    });
    if (ok) revoke.mutate(inv.code);
  };

  const columns: Column<Invite>[] = [
    {
      id: "code",
      header: "Code",
      sortValue: (i) => i.code,
      cell: (i) => (
        <div className="flex items-center gap-1">
          <span className="readout break-all">{i.code}</span>
          <CopyButton value={i.code} label={`Copy invite ${i.code}`} />
        </div>
      ),
    },
    {
      id: "issued",
      header: "Issued",
      sortValue: (i) => i.created_at,
      cell: (i) => (
        <span className="text-caption text-ink-muted">
          <span className="readout">{fmtAge(i.created_at)}</span> by {i.created_by}
        </span>
      ),
    },
    {
      id: "status",
      header: "Status",
      sortValue: (i) => (i.is_used ? 1 : 0),
      cell: (i) =>
        i.is_used ? (
          <div className="grid justify-items-start gap-1">
            <StatusBadge health="idle" label="Exhausted" />
            <span className="readout text-micro text-ink-muted">
              used by {i.used_by ?? "unknown"}
            </span>
          </div>
        ) : (
          <StatusBadge health="ok" label="Available" />
        ),
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (i) => (
        <RowActions
          actions={[
            {
              icon: Ban,
              label: `Revoke invite ${i.code}`,
              tone: "danger",
              disabled: !enabled,
              onClick: () => void onRevoke(i),
            },
          ]}
        />
      ),
    },
  ];

  return (
    <Panel>
      <PanelHeader
        title="Invite tokens"
        description="Single-use codes. Share one with the person you want to register."
        icon={<KeyRound aria-hidden />}
        actions={
          enabled ? (
            <Button
              variant="primary"
              size="sm"
              loading={mint.isPending}
              onClick={() => mint.mutate(undefined)}
            >
              <Plus aria-hidden />
              Generate single token
            </Button>
          ) : undefined
        }
      />
      {!enabled && (
        <p className="border-b border-hairline px-4 py-3 text-caption text-ink-muted">
          Creating and revoking invite codes needs an upgraded license.{" "}
          <Link to="/settings" search={{ tab: "license" }} className="underline">
            Manage license
          </Link>
        </p>
      )}
      {invites.isPending ? (
        <div className="grid gap-2 p-4">
          <Skeleton className="h-10" />
        </div>
      ) : invites.isError ? (
        <p className="p-4 text-sm">
          Couldn't load invite tokens. {invites.error instanceof Error ? invites.error.message : ""}
        </p>
      ) : (
        <DataTable
          caption="Invite tokens"
          rows={filteredInvites}
          columns={columns}
          rowKey={(i) => i.code}
          searchText={(i) => `${i.code} ${i.created_by ?? ""} ${i.used_by ?? ""}`}
          searchLabel="Filter invites"
          toolbar={
            <Select
              aria-label="Filter invites by status"
              className="h-8 w-auto text-xs"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value)}
            >
              <option value="">All statuses</option>
              <option value="available">Available</option>
              <option value="exhausted">Exhausted</option>
            </Select>
          }
          initialSort={{ id: "issued", desc: true }}
          empty={
            statusFilter ? (
              "No invite tokens match the selected status."
            ) : (
              <EmptyState title="No invite tokens yet">
                {enabled
                  ? "Generate a token, then share it with one person. It works once."
                  : "Tokens you generate appear here once invites are enabled on this plan."}
              </EmptyState>
            )
          }
        />
      )}
      <Divider />
      <p className="p-4 text-caption text-ink-muted">
        Codes are 12 characters. A revoked code stops working at once.
      </p>
    </Panel>
  );
}
