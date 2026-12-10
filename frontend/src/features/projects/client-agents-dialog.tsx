import { Dialog } from "@/components/ui/dialog";
import { ClientProfilesPanel } from "@/features/settings/client-profiles-panel";
import type { Owner } from "./api";

/** Per-project overrides of the gateway's client-agent profiles (admin only). */
export function ClientAgentsDialog({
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
      title={owner ? `Client agents · ${owner.name}` : "Client agents"}
      description="Changes here apply only to requests made with this project's keys."
      size="lg"
    >
      {owner && <ClientProfilesPanel ownerId={owner.id} />}
    </Dialog>
  );
}
