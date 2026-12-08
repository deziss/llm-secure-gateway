/** One selectable model in the Compare pickers. */
export interface ArenaModel {
  model: string;
  backend: string;
  backend_type: string;
}

export interface ArenaGroup {
  backend: string;
  items: ArenaModel[];
}

/** Groups models by server, keeping the order each server first appears in. */
export function groupByBackend(models: readonly ArenaModel[]): ArenaGroup[] {
  const groups = new Map<string, ArenaModel[]>();
  for (const m of models) {
    const list = groups.get(m.backend);
    if (list) list.push(m);
    else groups.set(m.backend, [m]);
  }
  return [...groups.entries()].map(([backend, items]) => ({ backend, items }));
}

/** Extra advice after a failed call, mirroring the legacy Compare page hints. */
export function arenaHint(status: number, body: string, hasKey: boolean): string {
  if (status === 401) {
    return hasKey
      ? " The project key was rejected. Check it in the box above."
      : " Paste a project key in the box above, or sign in again.";
  }
  if (status === 403) {
    if (/permission|backend/i.test(body)) {
      return " This project has no permissions for that backend. Grant access on Projects.";
    }
    return " The key or account is not allowed to use this model.";
  }
  if (status === 404) return " Check the model name and that its server is still registered.";
  return "";
}

/** The assistant text from an OpenAI-style reply, falling back to reasoning-only answers. */
export function arenaReply(data: {
  choices?: { message?: { content?: string | null; reasoning?: string | null } }[];
}): string {
  const message = data.choices?.[0]?.message;
  const content = message?.content?.trim();
  if (content) return content;
  const reasoning = message?.reasoning?.trim();
  if (reasoning) return reasoning;
  return "(empty response)";
}
