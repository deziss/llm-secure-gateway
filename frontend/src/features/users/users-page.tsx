import { useQuery } from "@tanstack/react-query";
import { KeyRound, Lock, Pencil, Plus, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Select } from "@/components/ui/field";
import { Badge, EmptyState, Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { RowActions } from "@/components/ui/row-actions";
import { StatusBadge } from "@/components/ui/status";
import { atLeast, hasCap, useUIContext } from "@/features/session/api";
import { ssoIdentitiesQuery } from "@/features/settings/sso-tab";
import { fmtAge, parseUtc } from "@/lib/format";
import { useApiMutation } from "@/lib/mutation";
import { deleteUser, type GatewayUser, usersQuery } from "./api";
import { ResetPasswordDialog, UserFormDialog } from "./user-dialogs";
import { canEditUser, isAdminLike, isSelf, ROLE_LABEL, ROLE_OPTIONS } from "./users-logic";

type Dialogs =
  | { kind: "none" }
  | { kind: "add" }
  | { kind: "edit"; user: GatewayUser }
  | { kind: "reset"; user: GatewayUser };

const dateFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
const dateTimeFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

export function UsersPage() {
  const ctx = useUIContext();
  const users = useQuery(usersQuery);
  const confirm = useConfirm();
  const [dialogs, setDialogs] = useState<Dialogs>({ kind: "none" });
  const [roleFilter, setRoleFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("");
  const isAdmin = atLeast(ctx, "admin");
  const actor = {
    id: ctx.user?.id ?? "",
    role: ctx.user?.role ?? "",
    is_superuser: ctx.user?.is_superuser,
  };

  const remove = useApiMutation((id: string) => deleteUser(id), {
    success: "User deleted.",
    invalidate: [usersQuery.queryKey],
  });

  async function onDelete(u: GatewayUser) {
    const ok = await confirm({
      title: `Delete ${u.email}?`,
      body: "The account and its sign-in are removed. This cannot be undone.",
      confirmLabel: "Delete user",
      danger: true,
    });
    if (ok) remove.mutate(u.id);
  }

  const filteredUsers = useMemo(
    () =>
      users.data?.filter((u) => {
        if (roleFilter && u.role !== roleFilter) return false;
        if (statusFilter === "active" && !u.is_active) return false;
        if (statusFilter === "suspended" && u.is_active) return false;
        return true;
      }),
    [users.data, roleFilter, statusFilter],
  );

  // Admin-only endpoint; managers simply see no SSO badge.
  const ssoIdentities = useQuery({ ...ssoIdentitiesQuery, enabled: isAdmin && hasCap(ctx, "sso") });
  const ssoOf = (id: string) => ssoIdentities.data?.[id] ?? [];
  const columns = userColumns(actor, isAdmin, setDialogs, onDelete, ssoOf);

  return (
    <Page>
      <PageHeader
        title="Users"
        description="People who sign in to the console. Their API keys belong to projects."
        actions={
          <>
            {isAdmin && (
              <Button variant="primary" onClick={() => setDialogs({ kind: "add" })}>
                <Plus aria-hidden /> Add user
              </Button>
            )}
            <a
              href="/settings?tab=invites"
              className="inline-flex h-9 items-center rounded-control border border-hairline bg-raised px-4 text-sm font-medium text-ink hover:bg-inset"
            >
              Manage invites
            </a>
          </>
        }
      />
      <Panel>
        <PanelHeader
          title="All users"
          description="Edit changes role and access. Passwords are reset by admins."
        />
        <DataTable
          caption="Users"
          rows={filteredUsers}
          loading={users.isPending}
          rowKey={(u) => u.id}
          columns={columns}
          searchText={(u) => `${u.email} ${u.id} ${u.role ?? ""}`}
          searchLabel="Filter users"
          toolbar={
            <>
              <Select
                aria-label="Filter by role"
                className="h-8 w-auto text-xs"
                value={roleFilter}
                onChange={(e) => setRoleFilter(e.target.value)}
              >
                <option value="">All roles</option>
                {ROLE_OPTIONS.map((r) => (
                  <option key={r.value} value={r.value}>
                    {r.label}
                  </option>
                ))}
              </Select>
              <Select
                aria-label="Filter by status"
                className="h-8 w-auto text-xs"
                value={statusFilter}
                onChange={(e) => setStatusFilter(e.target.value)}
              >
                <option value="">All statuses</option>
                <option value="active">Active</option>
                <option value="suspended">Suspended</option>
              </Select>
            </>
          }
          initialSort={{ id: "user" }}
          empty={
            roleFilter || statusFilter ? (
              "No users match the selected filters."
            ) : (
              <EmptyState
                title="No users yet"
                action={
                  isAdmin ? (
                    <Button variant="primary" onClick={() => setDialogs({ kind: "add" })}>
                      <Plus aria-hidden /> Add user
                    </Button>
                  ) : undefined
                }
              >
                Add a user, or create an invite code in Settings so someone can register.
              </EmptyState>
            )
          }
        />
      </Panel>

      <UserFormDialog
        actor={actor}
        open={dialogs.kind === "add" || dialogs.kind === "edit"}
        target={dialogs.kind === "edit" ? dialogs.user : undefined}
        onClose={() => setDialogs({ kind: "none" })}
      />
      <ResetPasswordDialog
        target={dialogs.kind === "reset" ? dialogs.user : null}
        onClose={() => setDialogs({ kind: "none" })}
      />
    </Page>
  );
}

function userColumns(
  actor: { id: string; role: string; is_superuser?: boolean },
  isAdmin: boolean,
  setDialogs: (d: Dialogs) => void,
  onDelete: (u: GatewayUser) => void,
  ssoOf: (id: string) => string[] = () => [],
): Column<GatewayUser>[] {
  return [
    {
      id: "user",
      header: "User access",
      sortValue: (u) => u.email.toLowerCase(),
      cell: (u) => (
        <div className="flex min-w-0 items-center gap-3">
          <span className="grid size-8 shrink-0 place-items-center rounded-control bg-inset text-caption font-bold text-ink-muted">
            {u.email.slice(0, 2).toUpperCase()}
          </span>
          <div className="min-w-0">
            <p className="truncate font-medium text-ink">
              {u.email}
              {isSelf(actor, u) && (
                <span className="ml-1.5 text-caption text-ink-faint">(you)</span>
              )}
            </p>
            <p className="readout truncate text-caption text-ink-faint">{u.id}</p>
          </div>
        </div>
      ),
    },
    {
      id: "status",
      header: "Status and role",
      sortValue: (u) => `${u.is_active ? "0" : "1"}-${u.role ?? "zzz"}`,
      cell: (u) => (
        <div className="flex flex-wrap items-center gap-1.5">
          <StatusBadge
            health={u.is_active ? "ok" : "down"}
            label={u.is_active ? "Active" : "Suspended"}
          />
          <Badge tone={isAdminLike(u) ? "accent" : "neutral"}>
            {ROLE_LABEL[u.role ?? ""] ?? "Unknown role"}
          </Badge>
          {ssoOf(u.id).length > 0 && (
            <span title={`Signs in with single sign-on: ${ssoOf(u.id).join(", ")}`}>
              <Badge tone="ok">SSO</Badge>
            </span>
          )}
        </div>
      ),
    },
    {
      id: "activity",
      header: "Activity",
      sortValue: (u) => u.last_login ?? u.created_at ?? "",
      className: "hidden md:table-cell",
      cell: (u) => {
        const joined = parseUtc(u.created_at);
        const last = parseUtc(u.last_login);
        return (
          <div className="text-caption text-ink-muted">
            <p>
              Joined <span className="readout">{joined ? dateFmt.format(joined) : "—"}</span>
            </p>
            <p>
              Last login{" "}
              <span className="readout" title={last ? dateTimeFmt.format(last) : undefined}>
                {last ? fmtAge(last) : "Never"}
              </span>
            </p>
          </div>
        );
      },
    },
    {
      id: "actions",
      header: <span className="sr-only">Actions</span>,
      align: "right",
      cell: (u) => {
        const editable = canEditUser(actor, u);
        if (!editable) {
          return (
            <span className="inline-flex items-center gap-1 text-caption text-ink-faint">
              <Lock className="size-3.5" aria-hidden /> Protected
            </span>
          );
        }
        const self = isSelf(actor, u);
        return (
          <RowActions
            actions={[
              {
                icon: Pencil,
                label: `Edit ${u.email}`,
                onClick: () => setDialogs({ kind: "edit", user: u }),
              },
              {
                icon: KeyRound,
                label: `Reset password for ${u.email}`,
                hidden: !isAdmin,
                onClick: () => setDialogs({ kind: "reset", user: u }),
              },
              {
                icon: Trash2,
                label: `Delete ${u.email}`,
                tone: "danger",
                hidden: !isAdmin,
                disabled: self,
                title: self ? "You cannot delete your own account." : undefined,
                onClick: () => void onDelete(u),
              },
            ]}
          />
        );
      },
    },
  ];
}
