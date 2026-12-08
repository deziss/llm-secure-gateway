import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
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
import { atLeast, useUIContext } from "@/features/session/api";
import { useApiMutation } from "@/lib/mutation";
import {
  addPermission,
  backendNamesQuery,
  type Owner,
  type OwnerPermission,
  ownerPermissionsQuery,
  ownersQuery,
  removePermission,
} from "./api";
import { parseModels } from "./projects-logic";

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
        <AddPermissionForm ownerId={owner.id} />
      ) : (
        <p className="text-caption text-ink-muted">Only admins can change model permissions.</p>
      )}
    </div>
  );
}

function AddPermissionForm({ ownerId }: { ownerId: string }) {
  const servers = useQuery(backendNamesQuery);
  const [backend, setBackend] = useState("");
  const [models, setModels] = useState("*");
  const [error, setError] = useState<string>();

  const add = useApiMutation(
    (v: { backend: string; models: string[] }) => addPermission(ownerId, v.backend, v.models),
    {
      success: "Permission granted.",
      invalidate: [ownerPermissionsQuery(ownerId).queryKey, ownersQuery.queryKey],
      onSuccess: () => setModels("*"),
    },
  );

  function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const list = parseModels(models);
    const chosen = backend || servers.data?.[0]?.name || "";
    if (!chosen) return setError("Add a model server first.");
    if (list.length === 0) return setError("List at least one model, or * for all.");
    setError(undefined);
    add.mutate({ backend: chosen, models: list });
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
        Grant access
      </Button>
    </form>
  );
}
