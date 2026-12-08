import { Link } from "@tanstack/react-router";
import { LockKeyhole } from "lucide-react";
import { Badge } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";

/** Shown in place of the page when the observability capability is not on this plan. Mirrors legacy license_locked.html. */
export function LockedPanel({ tier }: { tier: string }) {
  return (
    <Panel className="grid max-w-2xl place-items-start gap-3 p-6">
      <LockKeyhole className="size-6 text-ink-faint" aria-hidden />
      <h2 className="text-lg font-bold text-ink">Observability &amp; live metrics</h2>
      <p className="text-sm text-ink-muted">
        Live model traffic, GPU utilisation, gateway health, traces and the Alert Center are part of
        the paid plans.
      </p>
      <p className="flex items-center gap-2 text-sm text-ink-muted">
        Current plan <Badge>{tier || "community"}</Badge>
      </p>
      <Link
        to="/settings"
        search={{ tab: "license" }}
        className="text-sm font-semibold text-accent-fg underline-offset-4 hover:underline"
      >
        Manage license
      </Link>
    </Panel>
  );
}
