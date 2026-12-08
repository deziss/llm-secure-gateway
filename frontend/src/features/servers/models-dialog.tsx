import { useQueryClient } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { type FormEvent, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Dialog } from "@/components/ui/dialog";
import { Field } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { EmptyState } from "@/components/ui/page";
import { RowActions } from "@/components/ui/row-actions";
import { api } from "@/lib/api";
import { useApiMutation } from "@/lib/mutation";
import { enc, type ModelServer, type PullLine, pullModel, serversKeys } from "./api";

/** Read-only list of the models a server reports (the "Models Available" count). */
export function ModelListDialog({
  server,
  onOpenChange,
}: {
  server?: ModelServer;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Dialog
      open={!!server}
      onOpenChange={onOpenChange}
      size="md"
      title={`Models on ${server?.name ?? ""}`}
      description={
        server ? `${server.models.length} registered. Sync models to refresh this list.` : undefined
      }
    >
      {server && server.models.length > 0 ? (
        <ul className="divide-y divide-hairline rounded-control border border-hairline">
          {server.models.map((m) => (
            <li key={m} className="readout px-3 py-2 text-sm break-all">
              {m}
            </li>
          ))}
        </ul>
      ) : (
        <EmptyState title="No models registered">
          Use Sync models to ask the server for its list. Ollama servers can also pull a model.
        </EmptyState>
      )}
    </Dialog>
  );
}

/** Ollama only, admin only: pull a new model (streamed) and delete registered ones. */
export function ManageModelsDialog({
  server,
  onOpenChange,
}: {
  server?: ModelServer;
  onOpenChange: (open: boolean) => void;
}) {
  const confirm = useConfirm();
  const qc = useQueryClient();
  const [model, setModel] = useState("");
  const [log, setLog] = useState<PullLine[]>([]);
  const [pulling, setPulling] = useState(false);
  const [pullError, setPullError] = useState<string | null>(null);

  const removeModel = useApiMutation(
    (name: string) =>
      api<{ status: string }>(`/admin/servers/${enc(server?.name ?? "")}/models/${enc(name)}`, {
        method: "DELETE",
      }),
    { success: (_r, name) => `Removed ${name}`, invalidate: [serversKeys.list] },
  );

  const start = async (e: FormEvent) => {
    e.preventDefault();
    const name = model.trim();
    if (!server || !name) return;
    setPulling(true);
    setPullError(null);
    setLog([]);
    try {
      await pullModel(server.name, name, (line) => setLog((prev) => [...prev, line]));
      toast.success(`Pulled ${name}`);
      setModel("");
    } catch (err) {
      setPullError(err instanceof Error ? err.message : "Pull failed");
    } finally {
      setPulling(false);
      void qc.invalidateQueries({ queryKey: serversKeys.list });
    }
  };

  const lastProgress = [...log].reverse().find((l) => l.total && l.completed != null);
  const pct = lastProgress?.total
    ? Math.round(((lastProgress.completed ?? 0) / lastProgress.total) * 100)
    : null;

  const remove = async (name: string) => {
    const ok = await confirm({
      title: `Delete ${name} from ${server?.name}?`,
      body: "The model is removed from the Ollama host's disk, not only from this list.",
      confirmLabel: "Delete model",
      danger: true,
    });
    if (ok) removeModel.mutate(name);
  };

  return (
    <Dialog
      open={!!server}
      onOpenChange={(o) => {
        if (!pulling) onOpenChange(o);
      }}
      size="lg"
      title={`Manage models on ${server?.name ?? ""}`}
      description="Pull a model from the Ollama registry, or delete one from the host."
    >
      <div className="grid gap-6">
        <form onSubmit={start} className="grid gap-2">
          <Field label="Pull a new model" hint="For example llama3.2:3b or qwen2.5:7b-instruct.">
            {(p) => (
              <Input
                {...p}
                className="readout"
                value={model}
                onChange={(e) => setModel(e.target.value)}
                autoComplete="off"
                spellCheck={false}
              />
            )}
          </Field>
          <div>
            <Button type="submit" variant="primary" loading={pulling} disabled={!model.trim()}>
              Start pull
            </Button>
          </div>
        </form>

        {(log.length > 0 || pullError) && (
          <div className="grid gap-2">
            {pct !== null && (
              <div className="flex items-center gap-3">
                <div
                  className="h-2 flex-1 bg-cell"
                  role="progressbar"
                  aria-valuenow={pct}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div className="h-full bg-accent" style={{ width: `${pct}%` }} />
                </div>
                <span className="readout w-12 text-right text-sm">{pct}%</span>
              </div>
            )}
            <pre className="readout max-h-48 overflow-y-auto rounded-control bg-inset p-3 text-caption whitespace-pre-wrap">
              {log
                .map((l) => l.status ?? "")
                .filter(Boolean)
                .join("\n")}
              {pullError ? `\nError: ${pullError}` : ""}
            </pre>
          </div>
        )}

        <section className="grid gap-2">
          <h3 className="text-sm font-semibold text-ink">Registered models</h3>
          {server && server.models.length > 0 ? (
            <ul className="divide-y divide-hairline rounded-control border border-hairline">
              {server.models.map((m) => (
                <li key={m} className="flex items-center justify-between gap-3 px-3 py-2">
                  <span className="readout min-w-0 break-all text-sm">{m}</span>
                  <RowActions
                    actions={[
                      {
                        icon: Trash2,
                        label: `Delete model ${m}`,
                        tone: "danger",
                        disabled: removeModel.isPending,
                        onClick: () => void remove(m),
                      },
                    ]}
                  />
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-ink-muted">No models yet. Pull one above.</p>
          )}
        </section>
      </div>
    </Dialog>
  );
}
