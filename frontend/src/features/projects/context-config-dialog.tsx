import { Dialog } from "@/components/ui/dialog";
import { ContextOverrideForm } from "@/features/observe/context/context-override-form";

/** Per-project or per-API-key overrides for the Redis Context Manager. */
export function ContextConfigDialog({
  owner,
  apiKey,
  onClose,
}: {
  owner?: { id: string; name: string } | null;
  apiKey?: { prefix: string; owner_id: string; project_name?: string | null } | null;
  onClose: () => void;
}) {
  const open = Boolean(owner || apiKey);
  const title = owner
    ? `Context settings · ${owner.name}`
    : apiKey
      ? `Context settings · ${apiKey.prefix}`
      : "Context settings";
  const description = owner ? (
    <>
      <span className="readout">{owner.id}</span> · Overrides apply to all keys in this project
      unless overridden per key.
    </>
  ) : apiKey ? (
    <>
      <span className="readout">{apiKey.owner_id}</span>
      {apiKey.project_name ? ` (${apiKey.project_name})` : ""} · Overrides apply only to requests
      using this API key.
    </>
  ) : undefined;

  return (
    <Dialog
      open={open}
      onOpenChange={(o) => !o && onClose()}
      title={title}
      description={description}
      size="lg"
    >
      {owner && <ContextOverrideForm scope="project" targetId={owner.id} onSaved={onClose} />}
      {!owner && apiKey && (
        <ContextOverrideForm scope="key" targetId={apiKey.prefix} onSaved={onClose} />
      )}
    </Dialog>
  );
}
