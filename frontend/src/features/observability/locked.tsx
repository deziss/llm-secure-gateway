import { Link } from "@tanstack/react-router";
import { LockKeyhole } from "lucide-react";
import type { ReactNode } from "react";
import { Badge } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";

/**
 * Shown in place of a page (or tab) the current plan does not include. Pages pass their own
 * `title` and body; the defaults cover a plan with no observability at all.
 */
export function LockedPanel({
  tier,
  title = "Observability & live metrics",
  children = "Live model and GPU boards, traces, history and the Alert Center are part of the paid plans.",
}: {
  tier: string;
  title?: ReactNode;
  children?: ReactNode;
}) {
  return (
    <Panel className="grid max-w-2xl place-items-start gap-3 p-6">
      <LockKeyhole className="size-6 text-ink-faint" aria-hidden />
      <h2 className="text-lg font-bold text-ink">{title}</h2>
      <p className="text-sm text-ink-muted">{children}</p>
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
