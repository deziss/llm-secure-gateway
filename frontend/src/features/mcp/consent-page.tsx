import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, Plug, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Field, Select } from "@/components/ui/field";
import { Badge } from "@/components/ui/page";
import { AuthShell } from "@/features/session/auth-shell";
import { ApiError, formatDetail } from "@/lib/errors";
import { consentQuery, decideConsent } from "./oauth-api";
import {
  canApprove,
  clientTrust,
  defaultProject,
  resourceLabel,
  safeClientRedirect,
  scopeDescription,
} from "./oauth-logic";

/**
 * OAuth consent for an MCP client (Claude Desktop, VS Code, Cursor...). Reached
 * from GET /oauth/authorize; the gateway has already checked the client and its
 * redirect URI. Loading the details also sets the consent cookie that binds the
 * approval to this request, this client and this user.
 */
export function ConsentPage({ rid }: { rid: string }) {
  const details = useQuery(consentQuery(rid));
  const [ownerId, setOwnerId] = useState<string | null>(null);
  const [busy, setBusy] = useState<"approve" | "deny" | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (details.isPending) {
    return (
      <AuthShell title="Connect an app" subtitle="Loading the request...">
        <div className="h-40 animate-pulse rounded-panel bg-inset" />
      </AuthShell>
    );
  }
  if (details.isError) {
    const msg =
      details.error instanceof ApiError
        ? formatDetail(details.error.detail, "This request is no longer valid.")
        : "This request is no longer valid.";
    return (
      <AuthShell title="Connect an app">
        <div
          role="alert"
          className="rounded-panel border border-hairline bg-raised p-4 text-sm text-ink"
        >
          <p className="font-medium">This authorization request can't be used.</p>
          <p className="mt-1 text-ink-muted">{msg}</p>
          <p className="mt-3 text-ink-muted">Start the connection again from the app.</p>
        </div>
      </AuthShell>
    );
  }

  const d = details.data;
  const trust = clientTrust(d.client);
  const selected = ownerId ?? defaultProject(d.projects);

  const decide = async (decision: "approve" | "deny") => {
    setBusy(decision);
    setError(null);
    try {
      const res = await decideConsent({
        rid,
        decision,
        owner_id: decision === "approve" ? selected : null,
      });
      const target = safeClientRedirect(res.redirect_to);
      if (!target) throw new Error("The app's redirect address was refused.");
      window.location.assign(target);
    } catch (e) {
      setBusy(null);
      setError(
        e instanceof ApiError
          ? formatDetail(e.detail, "Could not record your decision.")
          : e instanceof Error
            ? e.message
            : "Could not record your decision.",
      );
    }
  };

  return (
    <AuthShell title="Connect an app" subtitle={`Signed in as ${d.user.email}`}>
      <div className="grid gap-4 rounded-panel border border-hairline bg-raised p-5">
        <div className="flex items-start gap-3">
          <span className="grid size-10 shrink-0 place-items-center rounded-panel bg-inset text-ink">
            <Plug className="size-5" aria-hidden />
          </span>
          <div className="min-w-0">
            <h2 className="text-lg font-semibold text-ink break-words">{d.client.name}</h2>
            {d.client.domain && (
              <p className="readout text-sm text-ink break-all">{d.client.domain}</p>
            )}
            <div className="mt-1">
              <Badge tone={trust.tone}>
                {trust.tone === "ok" ? <ShieldCheck className="size-3" aria-hidden /> : null}
                {trust.label}
              </Badge>
            </div>
          </div>
        </div>

        {trust.warning && (
          <div
            role="alert"
            className="flex gap-2 rounded-control border border-hairline bg-warn-soft px-3 py-2 text-sm text-ink"
          >
            <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden />
            <span>{trust.warning}</span>
          </div>
        )}

        <div className="text-sm text-ink">
          <p className="font-medium">This app wants to:</p>
          <ul className="mt-1 list-disc pl-5 text-ink-muted">
            {d.scopes.map((s) => (
              <li key={s}>{scopeDescription(s)}</li>
            ))}
          </ul>
          <p className="mt-2 text-ink-muted">
            Access: <span className="text-ink">{resourceLabel(d.resource_path)}</span>
          </p>
          <p className="mt-1 text-caption text-ink-muted">
            After you decide, you return to{" "}
            <span className="readout break-all">{d.client.redirect_host}</span>.
          </p>
        </div>

        {d.projects.length === 0 ? (
          <p className="text-sm text-ink">
            You don't belong to any project yet, so there is nothing to connect. Ask a manager to
            add you to one.
          </p>
        ) : (
          <Field label="Act for project" hint="Tool permissions of this project apply to the app.">
            {(p) => (
              <Select {...p} value={selected} onChange={(e) => setOwnerId(e.target.value)}>
                {d.projects.length > 1 && <option value="">Choose a project</option>}
                {d.projects.map((o) => (
                  <option key={o.id} value={o.id}>
                    {o.name}
                  </option>
                ))}
              </Select>
            )}
          </Field>
        )}

        {error && (
          <p role="alert" className="text-sm text-down">
            {error}
          </p>
        )}

        <div className="flex flex-wrap justify-end gap-2">
          <Button
            variant="secondary"
            loading={busy === "deny"}
            disabled={busy !== null}
            onClick={() => void decide("deny")}
          >
            Deny
          </Button>
          <Button
            variant="primary"
            loading={busy === "approve"}
            disabled={busy !== null || !canApprove(d, selected)}
            onClick={() => void decide("approve")}
          >
            Approve
          </Button>
        </div>
        {d.previously_approved && (
          <p className="text-caption text-ink-muted">You approved this app before.</p>
        )}
      </div>
    </AuthShell>
  );
}
