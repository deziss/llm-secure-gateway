import { useQuery } from "@tanstack/react-query";
import { Check, ShieldOff, Trash2, X } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { type Column, DataTable } from "@/components/ui/data-table";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { RowActions } from "@/components/ui/row-actions";
import { Skeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status";
import { atLeast, useUIContext } from "@/features/session/api";
import { useApiMutation } from "@/lib/mutation";
import {
  addPermission,
  allPermissionRequestsQuery,
  approvePermissionRequest,
  backendNamesQuery,
  createPermissionRequest,
  type Owner,
  type OwnerPermission,
  ownerPermissionRequestsQuery,
  ownerPermissionsQuery,
  ownersQuery,
  type PermissionRequest,
  type PermissionRequestStatus,
  rejectPermissionRequest,
  removePermission,
  revokePermissionRequest,
} from "./api";
import { parseModels } from "./projects-logic";

const REQUEST_HEALTH: Record<PermissionRequestStatus, "warn" | "ok" | "down" | "idle"> = {
  pending: "warn",
  approved: "ok",
  rejected: "down",
  revoked: "idle",
};

const REQUEST_LABEL: Record<PermissionRequestStatus, string> = {
  pending: "Pending",
  approved: "Approved",
  rejected: "Rejected",
  revoked: "Revoked",
};

/** Which model servers a project may call, and which models on each. Admins edit; others read. */
export function PermissionsDialog({
  owner,
  onClose,
}: {
  owner: Owner | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={owner !== null}
      onOpenChange={(o) => !o && onClose()}
      title={owner ? `Model permissions · ${owner.name}` : "Model permissions"}
      description="A request is rejected unless its server and model are granted here."
      size="lg"
    >
      {owner && <PermissionsBody owner={owner} />}
    </Dialog>
  );
}

function PermissionsBody({ owner }: { owner: Owner }) {
  const ctx = useUIContext();
  const isAdmin = atLeast(ctx, "admin");
  const confirm = useConfirm();
  const perms = useQuery(ownerPermissionsQuery(owner.id));
  const remove = useApiMutation((id: number) => removePermission(owner.id, id), {
    success: "Permission removed.",
    invalidate: [ownerPermissionsQuery(owner.id).queryKey],
  });

  async function onRemove(id: number, backend: string) {
    const ok = await confirm({
      title: `Remove access to ${backend}?`,
      body: "This project loses access to this model server straight away.",
      confirmLabel: "Remove access",
      danger: true,
    });
    if (ok) remove.mutate(id);
  }

  const columns: Column<OwnerPermission>[] = [
    {
      id: "backend",
      header: "Model server",
      sortValue: (p) => p.backend_name,
      cell: (p) => <span className="readout font-semibold">{p.backend_name}</span>,
    },
    {
      id: "models",
      header: "Allowed models",
      sortValue: (p) => p.allowed_models.join(", "),
      cell: (p) => (
        <div className="flex flex-wrap gap-1">
          {p.allowed_models.map((m) => (
            <Badge key={m} className="readout">
              {m}
            </Badge>
          ))}
        </div>
      ),
    },
    ...(isAdmin
      ? [
          {
            id: "actions",
            header: <span className="sr-only">Actions</span>,
            align: "right" as const,
            className: "w-12",
            cell: (p: OwnerPermission) => (
              <RowActions
                actions={[
                  {
                    icon: Trash2,
                    label: `Remove access to ${p.backend_name}`,
                    tone: "danger",
                    onClick: () => void onRemove(p.id, p.backend_name),
                  },
                ]}
              />
            ),
          },
        ]
      : []),
  ];

  return (
    <div className="grid gap-5">
      {perms.isPending ? (
        <Skeleton className="h-16" />
      ) : (perms.data ?? []).length === 0 ? (
        <EmptyState title="No permissions active">Access will be rejected.</EmptyState>
      ) : (
        <div className="rounded-control border border-hairline">
          <DataTable
            compact
            caption={`Model permissions for ${owner.name}`}
            rows={perms.data}
            columns={columns}
            rowKey={(p) => String(p.id)}
            pageSize={0}
            initialSort={{ id: "backend" }}
            searchText={(p) => `${p.backend_name} ${p.allowed_models.join(" ")}`}
            searchLabel="Filter permissions"
          />
        </div>
      )}
      {isAdmin ? (
        <AddPermissionForm ownerId={owner.id} existing={perms.data ?? []} />
      ) : (
        <RequestPermissionForm ownerId={owner.id} />
      )}
      <PermissionRequestsList ownerId={owner.id} isAdmin={isAdmin} />
    </div>
  );
}

function RequestPermissionForm({ ownerId }: { ownerId: string }) {
  const servers = useQuery(backendNamesQuery);
  const [backend, setBackend] = useState("");
  const [models, setModels] = useState("*");
  const [comment, setComment] = useState("");
  const [error, setError] = useState<string>();

  const chosenBackend = backend || servers.data?.[0]?.name || "";

  const request = useApiMutation(
    (v: { backend: string; models: string[]; comment: string }) =>
      createPermissionRequest(ownerId, v.backend, v.models, v.comment),
    {
      success: "Access request submitted for admin approval.",
      invalidate: [
        ownerPermissionRequestsQuery(ownerId).queryKey,
        ["projects", "permission-requests", "all"],
      ],
      onSuccess: () => {
        setModels("*");
        setComment("");
      },
    },
  );

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const list = parseModels(models);
    if (!chosenBackend) return setError("No model server is available.");
    if (list.length === 0) return setError("List at least one model, or * for all.");
    setError(undefined);
    request.mutate({ backend: chosenBackend, models: list, comment });
  }

  return (
    <form onSubmit={submit} className="grid gap-3 border-t border-hairline pt-4">
      <div>
        <p className="text-sm font-medium text-ink">Request model access</p>
        <p className="text-caption text-ink-muted">
          Submitted requests stay pending until an admin approves or rejects them.
        </p>
      </div>
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Model server">
          {(p) => (
            <Select
              {...p}
              value={backend}
              onChange={(e) => setBackend(e.target.value)}
              disabled={servers.isPending}
            >
              {(servers.data ?? []).length === 0 && <option value="">No model servers yet</option>}
              {(servers.data ?? []).map((s) => (
                <option key={s.name} value={s.name}>
                  {s.name}
                </option>
              ))}
            </Select>
          )}
        </Field>
        <Field label="Requested models" hint="Comma-separated, or * for all." error={error}>
          {(p) => (
            <Input
              {...p}
              value={models}
              onChange={(e) => setModels(e.target.value)}
              className="readout"
            />
          )}
        </Field>
      </div>
      <Field label="Comment" hint="Why does this project need access?">
        {(p) => (
          <Input
            {...p}
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            placeholder="e.g. Need qwen3-coder-next for internal code review agent"
          />
        )}
      </Field>
      <div className="flex justify-end">
        <Button type="submit" variant="primary" loading={request.isPending}>
          Request access
        </Button>
      </div>
    </form>
  );
}

function PermissionRequestsList({ ownerId, isAdmin }: { ownerId: string; isAdmin: boolean }) {
  const requests = useQuery(ownerPermissionRequestsQuery(ownerId));
  const [reviewNotes, setReviewNotes] = useState<Record<number, string>>({});

  const invalidate = [
    ownerPermissionRequestsQuery(ownerId).queryKey,
    ownerPermissionsQuery(ownerId).queryKey,
    allPermissionRequestsQuery().queryKey,
    ["projects", "permission-requests", "all"],
    ownersQuery.queryKey,
  ];

  const approve = useApiMutation(
    (r: PermissionRequest) => approvePermissionRequest(r.id, reviewNotes[r.id]),
    { success: "Request approved and access granted.", invalidate },
  );
  const reject = useApiMutation(
    (r: PermissionRequest) => rejectPermissionRequest(r.id, reviewNotes[r.id]),
    { success: "Request rejected.", invalidate },
  );
  const revoke = useApiMutation(
    (r: PermissionRequest) => revokePermissionRequest(r.id, reviewNotes[r.id]),
    { success: "Access revoked.", invalidate },
  );

  const rows = requests.data ?? [];
  if (requests.isPending || rows.length === 0) return null;

  return (
    <div className="grid gap-3 border-t border-hairline pt-4">
      <p className="text-sm font-medium text-ink">Access requests</p>
      <div className="grid gap-2">
        {rows.map((r) => (
          <div
            key={r.id}
            className="grid gap-2 rounded-control border border-hairline bg-inset/40 p-3"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="readout font-semibold">{r.backend_name}</span>
                {r.requested_models.map((m) => (
                  <Badge key={m} className="readout">
                    {m}
                  </Badge>
                ))}
              </div>
              <StatusBadge health={REQUEST_HEALTH[r.status]} label={REQUEST_LABEL[r.status]} />
            </div>
            <p className="text-caption text-ink-muted">
              Requested by {r.requested_by_email ?? r.requested_by}
              {r.comment ? ` · “${r.comment}”` : ""}
            </p>
            {r.review_comment && (
              <p className="text-caption text-ink-faint">
                Review ({r.reviewed_by_email ?? r.reviewed_by ?? "admin"}): {r.review_comment}
              </p>
            )}
            {isAdmin && (r.status === "pending" || r.status === "approved") && (
              <div className="flex flex-wrap items-center gap-2 pt-1">
                <Input
                  aria-label={`Review comment for request ${r.id}`}
                  value={reviewNotes[r.id] ?? ""}
                  onChange={(e) => setReviewNotes((prev) => ({ ...prev, [r.id]: e.target.value }))}
                  placeholder="Optional admin note..."
                  className="h-8 min-w-48 flex-1 text-xs"
                />
                {r.status === "pending" && (
                  <>
                    <Button
                      size="sm"
                      variant="primary"
                      loading={approve.isPending}
                      onClick={() => approve.mutate(r)}
                    >
                      <Check aria-hidden /> Approve
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      loading={reject.isPending}
                      onClick={() => reject.mutate(r)}
                    >
                      <X aria-hidden /> Reject
                    </Button>
                  </>
                )}
                {r.status === "approved" && (
                  <Button
                    size="sm"
                    variant="ghost"
                    loading={revoke.isPending}
                    onClick={() => revoke.mutate(r)}
                  >
                    <ShieldOff aria-hidden /> Revoke
                  </Button>
                )}
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}

function AddPermissionForm({
  ownerId,
  existing,
}: {
  ownerId: string;
  existing: OwnerPermission[];
}) {
  const servers = useQuery(backendNamesQuery);
  const [backend, setBackend] = useState("");
  const [models, setModels] = useState("*");
  const [error, setError] = useState<string>();

  const chosenBackend = backend || servers.data?.[0]?.name || "";
  const isUpdate = existing.some((p) => p.backend_name === chosenBackend);

  const add = useApiMutation(
    (v: { backend: string; models: string[]; update: boolean }) =>
      addPermission(ownerId, v.backend, v.models),
    {
      success: (_data, v) => (v.update ? "Permission updated." : "Permission granted."),
      invalidate: [ownerPermissionsQuery(ownerId).queryKey, ownersQuery.queryKey],
      onSuccess: () => setModels("*"),
    },
  );

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const list = parseModels(models);
    if (!chosenBackend) return setError("Add a model server first.");
    if (list.length === 0) return setError("List at least one model, or * for all.");
    setError(undefined);
    add.mutate({ backend: chosenBackend, models: list, update: isUpdate });
  }

  return (
    <form
      onSubmit={submit}
      className="grid gap-3 border-t border-hairline pt-4 sm:grid-cols-[1fr_1fr_auto] sm:items-start"
    >
      <Field label="Model server">
        {(p) => (
          <Select
            {...p}
            value={backend}
            onChange={(e) => setBackend(e.target.value)}
            disabled={servers.isPending}
          >
            {(servers.data ?? []).length === 0 && <option value="">No model servers yet</option>}
            {(servers.data ?? []).map((s) => (
              <option key={s.name} value={s.name}>
                {s.name}
              </option>
            ))}
          </Select>
        )}
      </Field>
      <Field label="Allowed models" hint="Comma-separated, or * for all." error={error}>
        {(p) => (
          <Input
            {...p}
            value={models}
            onChange={(e) => setModels(e.target.value)}
            className="readout"
          />
        )}
      </Field>
      <Button type="submit" variant="primary" loading={add.isPending} className="sm:mt-6">
        {isUpdate ? "Update access" : "Grant access"}
      </Button>
    </form>
  );
}
