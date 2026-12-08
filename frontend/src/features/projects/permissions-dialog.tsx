import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Dialog } from "@/components/ui/dialog";
import { Field, Select } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Badge, EmptyState } from "@/components/ui/page";
import { Skeleton } from "@/components/ui/skeleton";
import { atLeast, useUIContext } from "@/features/session/api";
import { useApiMutation } from "@/lib/mutation";
import {
  addPermission,
  backendNamesQuery,
  type Owner,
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

  return (
    <div className="grid gap-5">
      {perms.isPending ? (
        <Skeleton className="h-16" />
      ) : (perms.data ?? []).length === 0 ? (
        <EmptyState title="No permissions active">Access will be rejected.</EmptyState>
      ) : (
        <div className="overflow-x-auto rounded-control border border-hairline">
          <table className="w-full text-sm">
            <caption className="sr-only">Model permissions for {owner.name}</caption>
            <thead>
              <tr className="border-b border-hairline">
                <th scope="col" className="sign h-10 px-4 text-left text-ink-muted">
                  Model server
                </th>
                <th scope="col" className="sign h-10 px-4 text-left text-ink-muted">
                  Allowed models
                </th>
                {isAdmin && (
                  <th scope="col" className="w-12">
                    <span className="sr-only">Actions</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody>
              {perms.data?.map((p) => (
                <tr key={p.id} className="border-b border-hairline last:border-0">
                  <td className="readout px-4 py-2.5 font-semibold">{p.backend_name}</td>
                  <td className="px-4 py-2.5">
                    <div className="flex flex-wrap gap-1">
                      {p.allowed_models.map((m) => (
                        <Badge key={m} className="readout">
                          {m}
                        </Badge>
                      ))}
                    </div>
                  </td>
                  {isAdmin && (
                    <td className="px-2 py-2.5 text-right">
                      <Button
                        size="icon"
                        variant="ghost"
                        aria-label={`Remove access to ${p.backend_name}`}
                        className="text-down hover:text-down"
                        onClick={() => onRemove(p.id, p.backend_name)}
                      >
                        <Trash2 aria-hidden />
                      </Button>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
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
      className="grid gap-3 border-t border-hairline pt-4 sm:grid-cols-[1fr_1fr_auto] sm:items-end"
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
      <Button type="submit" variant="primary" loading={add.isPending}>
        Grant access
      </Button>
    </form>
  );
}
