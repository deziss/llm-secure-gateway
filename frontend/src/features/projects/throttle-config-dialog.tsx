import { Dialog } from "@/components/ui/dialog";
import { ThrottleOverrideForm } from "@/features/throttle/throttle-override-form";

/** Per-project overrides for adaptive throttling, queueing, forecasting, and priority. */
export function ThrottleConfigDialog({
  owner,
  onClose,
}: {
  owner: { id: string; name: string } | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={Boolean(owner)}
      onOpenChange={(o) => !o && onClose()}
      title={owner ? `Throttling · ${owner.name}` : "Throttling"}
      description={
        owner ? (
          <>
            <span className="readout">{owner.id}</span> · Overrides apply to all requests made by
            keys in this project.
          </>
        ) : undefined
      }
      size="lg"
    >
      {owner && <ThrottleOverrideForm scope="project" targetId={owner.id} onSaved={onClose} />}
    </Dialog>
  );
}
