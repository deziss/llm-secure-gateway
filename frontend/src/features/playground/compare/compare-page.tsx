import { queryOptions, useQuery } from "@tanstack/react-query";
import { RefreshCw, Send } from "lucide-react";
import { type KeyboardEvent, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Page, PageHeader } from "@/components/ui/page";
import { Panel } from "@/components/ui/panel";
import { api } from "@/lib/api";
import { cn } from "@/lib/cn";
import { gatewayFailure, gatewayFetch, type ModelRow, serversQuery } from "../api";
import { Markdown } from "../markdown";
import { type ArenaModel, arenaHint, arenaReply, groupByBackend } from "./compare-logic";

const KEY_STORAGE = "arenaApiKey";

/** Models for the pickers: the admin catalogue, or the public /v1/models list when that is not allowed. */
const arenaModelsQuery = queryOptions({
  queryKey: ["playground", "arena-models"],
  queryFn: async (): Promise<ArenaModel[]> => {
    try {
      const data = await api<{ models: ModelRow[] }>("/admin/models?limit=500");
      return data.models.map((m) => ({
        model: m.model,
        backend: m.backend,
        backend_type: m.backend_type,
      }));
    } catch {
      const res = await fetch("/v1/models", { credentials: "include" });
      if (!res.ok) return [];
      const v1 = (await res.json()) as { data?: { id: string; owned_by?: string }[] };
      return (v1.data ?? []).map((m) => ({
        model: m.id,
        backend: m.owned_by ?? "default",
        backend_type: "llm",
      }));
    }
  },
  staleTime: 30_000,
});

type Pane = "A" | "B";

interface Reply {
  status: "idle" | "running" | "done" | "error";
  text: string;
  latency: number | null;
  usage: string | null;
}

const IDLE: Reply = { status: "idle", text: "", latency: null, usage: null };

export function ComparePage() {
  const models = useQuery(arenaModelsQuery);
  const servers = useQuery(serversQuery);
  const list = useMemo(() => models.data ?? [], [models.data]);

  const [apiKey, setApiKeyState] = useState("");
  const [prompt, setPrompt] = useState("");
  const [picked, setPicked] = useState<Record<Pane, string>>({ A: "", B: "" });
  const [replies, setReplies] = useState<Record<Pane, Reply>>({ A: IDLE, B: IDLE });

  // The project key lives for this tab only (sessionStorage), never in localStorage.
  useEffect(() => {
    try {
      setApiKeyState(sessionStorage.getItem(KEY_STORAGE) ?? "");
    } catch {
      /* storage blocked */
    }
  }, []);
  const setApiKey = (v: string) => {
    setApiKeyState(v);
    try {
      const t = v.trim();
      if (t) sessionStorage.setItem(KEY_STORAGE, t);
      else sessionStorage.removeItem(KEY_STORAGE);
    } catch {
      /* storage blocked */
    }
  };

  // Start with the first two models when nothing is chosen yet.
  useEffect(() => {
    const [first, second] = list;
    if (!first) return;
    setPicked((p) => ({
      A: p.A || first.model,
      B: p.B || (second ?? first).model,
    }));
  }, [list]);

  const backendTypes = useMemo(() => {
    const map = new Map<string, string>();
    for (const s of servers.data ?? []) map.set(s.name, s.backend_type);
    return map;
  }, [servers.data]);

  const run = async () => {
    const text = prompt.trim();
    if (!text || replies.A.status === "running" || replies.B.status === "running") return;
    const key = apiKey.trim();
    const start = (pane: Pane) =>
      setReplies((r) => ({
        ...r,
        [pane]: { status: "running", text: "", latency: null, usage: null },
      }));
    const finish = (pane: Pane, next: Partial<Reply>) =>
      setReplies((r) => ({ ...r, [pane]: { ...r[pane], ...next } }));

    const ask = async (pane: Pane, model: string) => {
      start(pane);
      const t0 = performance.now();
      try {
        const res = await gatewayFetch("/v1/chat/completions", {
          body: { model, messages: [{ role: "user", content: text }] },
          apiKey: key,
        });
        const latency = Math.round(performance.now() - t0);
        if (!res.ok) {
          const failure = await gatewayFailure(res);
          const body = failure.message.replace(/^HTTP \d+: /, "");
          finish(pane, {
            status: "error",
            latency,
            text: `Error (${res.status}): ${body}${arenaHint(res.status, body, key.length > 0)}`,
          });
          return;
        }
        const data = (await res.json()) as {
          choices?: { message?: { content?: string; reasoning?: string } }[];
          usage?: { prompt_tokens?: number; completion_tokens?: number };
        };
        finish(pane, {
          status: "done",
          latency,
          text: arenaReply(data),
          usage: data.usage
            ? `Tokens: in=${data.usage.prompt_tokens ?? 0} out=${data.usage.completion_tokens ?? 0}`
            : null,
        });
      } catch (err) {
        finish(pane, {
          status: "error",
          latency: null,
          text: `Network error: ${err instanceof Error ? err.message : "request failed"}`,
        });
      }
    };

    await Promise.all([ask("A", picked.A.trim()), ask("B", picked.B.trim())]);
  };

  const running = replies.A.status === "running" || replies.B.status === "running";

  return (
    <Page>
      <PageHeader
        title="Compare models"
        description="Send one prompt to two models at once and compare the answers, latency and tokens."
        actions={
          <Button
            variant="secondary"
            size="sm"
            onClick={() => void Promise.all([models.refetch(), servers.refetch()])}
            loading={models.isFetching || servers.isFetching}
          >
            <RefreshCw aria-hidden />
            Refresh servers
          </Button>
        }
      />

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        {(["A", "B"] as Pane[]).map((pane) => (
          <ArenaPane
            key={pane}
            pane={pane}
            value={picked[pane]}
            onChange={(model) => setPicked((p) => ({ ...p, [pane]: model }))}
            models={list}
            backendTypes={backendTypes}
            reply={replies[pane]}
          />
        ))}
      </div>

      <Panel className="sticky bottom-2 border border-hairline p-3 shadow-overlay sm:static sm:shadow-none md:p-4">
        <div className="mb-3 flex flex-col gap-1.5 sm:flex-row sm:items-center sm:gap-3">
          <label
            htmlFor="arena-key"
            className="text-caption font-medium whitespace-nowrap text-ink-muted"
          >
            Project API key
          </label>
          <input
            id="arena-key"
            type="password"
            autoComplete="off"
            spellCheck={false}
            placeholder="sk-gateway-… (needed to call models)"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            className="h-9 w-full rounded-control border border-hairline bg-inset px-3 font-mono text-sm text-ink placeholder:text-ink-faint focus-visible:border-accent focus-visible:outline-none sm:max-w-md"
          />
          <p className="text-caption text-ink-muted">
            Runs as that owner, using their backend permissions. Kept for this tab only.{" "}
            <a href="/app/projects" className="text-accent-fg underline underline-offset-2">
              Get a key from Projects
            </a>
          </p>
        </div>
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:gap-4">
          <label htmlFor="arena-prompt" className="sr-only">
            Prompt to send to both models
          </label>
          <textarea
            id="arena-prompt"
            rows={2}
            placeholder="Type a prompt to send to both models at once…"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                void run();
              }
            }}
            className="min-h-16 flex-1 resize-y rounded-control border border-hairline bg-inset px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:border-accent focus-visible:outline-none"
          />
          <Button
            variant="primary"
            className="sm:h-11"
            onClick={() => void run()}
            loading={running}
            disabled={!prompt.trim() || !picked.A || !picked.B}
          >
            <Send aria-hidden />
            Run arena
          </Button>
        </div>
        <p className="mt-2 text-caption text-ink-faint">Ctrl or Cmd + Enter runs the arena.</p>
      </Panel>
    </Page>
  );
}

function ArenaPane({
  pane,
  value,
  onChange,
  models,
  backendTypes,
  reply,
}: {
  pane: Pane;
  value: string;
  onChange: (model: string) => void;
  models: ArenaModel[];
  backendTypes: Map<string, string>;
  reply: Reply;
}) {
  const [backend, setBackend] = useState("");
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState<string | null>(null);
  const [active, setActive] = useState(-1);
  const [raw, setRaw] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const listId = `arena-${pane}-list`;

  const backends = useMemo(() => {
    const counts = new Map<string, number>();
    for (const m of models) counts.set(m.backend, (counts.get(m.backend) ?? 0) + 1);
    return [...counts.entries()];
  }, [models]);

  // Filtering applies only once the user has typed; opening the list shows everything.
  const visible = useMemo(() => {
    const q = (query ?? "").trim().toLowerCase();
    return models.filter((m) => {
      if (backend && m.backend !== backend) return false;
      if (!q || q === value.toLowerCase()) return true;
      return [m.model, m.backend, m.backend_type].some((s) => s.toLowerCase().includes(q));
    });
  }, [models, backend, query, value]);

  const groups = useMemo(() => groupByBackend(visible), [visible]);
  const flat = useMemo(() => groups.flatMap((g) => g.items), [groups]);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
        setQuery(null);
        setActive(-1);
      }
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open]);

  const choose = (model: string) => {
    onChange(model);
    setOpen(false);
    setQuery(null);
    setActive(-1);
  };

  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) {
        setOpen(true);
        setActive(0);
        return;
      }
      const n = flat.length;
      if (!n) return;
      setActive((a) => (e.key === "ArrowDown" ? (a + 1) % n : a <= 0 ? n - 1 : a - 1));
    } else if (e.key === "Enter") {
      if (open && active >= 0 && flat[active]) {
        e.preventDefault();
        choose(flat[active].model);
      } else if (open) {
        // Not in the list: the typed name is used as it is (a model the catalogue does not list).
        e.preventDefault();
        if (query?.trim()) choose(query.trim());
        else setOpen(false);
      }
    } else if (e.key === "Escape") {
      setOpen(false);
      setQuery(null);
      setActive(-1);
    } else if (e.key === "Tab") {
      setOpen(false);
    }
  };

  const shownText = query ?? value;
  const activeId = active >= 0 && flat[active] ? `${pane}-opt-${flat[active].model}` : undefined;
  const dotClass = pane === "A" ? "bg-accent" : "bg-accent-fg";

  return (
    <Panel className="flex h-[24rem] min-w-0 flex-col border border-hairline lg:h-[min(36rem,calc(100dvh-16rem))]">
      <div
        ref={rootRef}
        className="relative flex flex-wrap items-center gap-2 border-b border-hairline p-3"
      >
        <span className="flex min-w-fit items-center gap-2 text-sm font-bold text-ink">
          <span className={cn("size-2.5 rounded-full", dotClass)} aria-hidden />
          Model {pane}
        </span>
        <div className="flex min-w-0 flex-1 flex-wrap items-center justify-end gap-2">
          <select
            aria-label={`Filter model ${pane} by server`}
            value={backend}
            onChange={(e) => {
              setBackend(e.target.value);
              setOpen(true);
            }}
            className="h-8 max-w-40 truncate rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
          >
            <option value="">All servers ({models.length})</option>
            {backends.map(([name, count]) => (
              <option key={name} value={name}>
                {name} ({backendTypes.get(name) ?? "server"}) [{count}]
              </option>
            ))}
          </select>
          <div className="relative w-full sm:w-64">
            <input
              role="combobox"
              aria-label={`Model ${pane}`}
              aria-expanded={open}
              aria-controls={listId}
              aria-autocomplete="list"
              aria-activedescendant={activeId}
              autoComplete="off"
              spellCheck={false}
              placeholder="Search or type a model…"
              value={shownText}
              onFocus={() => setOpen(true)}
              onClick={() => setOpen(true)}
              onChange={(e) => {
                setQuery(e.target.value);
                setActive(-1);
                setOpen(true);
              }}
              onKeyDown={onKey}
              className="h-8 w-full rounded-control border border-hairline bg-inset px-3 pr-8 font-mono text-caption text-ink placeholder:text-ink-faint focus-visible:border-accent focus-visible:outline-none"
            />
            {open && (
              <div
                id={listId}
                role="listbox"
                aria-label={`Model ${pane} suggestions`}
                className="absolute top-full right-0 left-0 z-50 mt-1.5 max-h-64 overflow-y-auto rounded-panel border border-hairline bg-raised shadow-overlay"
              >
                {groups.length === 0 ? (
                  <p className="p-3 text-center text-caption text-ink-muted">
                    No models match. Press Enter to use “
                    <span className="font-mono text-accent-fg">
                      {(query ?? "").trim() || "custom"}
                    </span>
                    ”.
                  </p>
                ) : (
                  groups.map((g) => (
                    // biome-ignore lint/a11y/useSemanticElements: a group inside a listbox is a div with role group
                    <div key={g.backend} role="group" aria-label={g.backend}>
                      <div className="sticky top-0 flex items-center justify-between border-y border-hairline bg-inset px-3 py-1.5 text-micro font-semibold text-accent-fg">
                        <span>{g.backend}</span>
                        <span className="readout rounded-control border border-hairline px-1.5 py-0.5 font-normal text-ink-muted">
                          {backendTypes.get(g.backend) ?? g.items[0]?.backend_type ?? "llm"}
                        </span>
                      </div>
                      {g.items.map((m) => {
                        const idx = flat.indexOf(m);
                        const selected = m.model === value;
                        return (
                          <div
                            key={`${g.backend}-${m.model}`}
                            id={`${pane}-opt-${m.model}`}
                            role="option"
                            tabIndex={-1}
                            aria-selected={selected}
                            onMouseDown={(e) => e.preventDefault()}
                            onClick={() => choose(m.model)}
                            onKeyDown={(e) => {
                              if (e.key === "Enter") choose(m.model);
                            }}
                            className={cn(
                              "flex cursor-pointer items-center justify-between gap-2 px-3 py-2 text-caption hover:bg-inset",
                              selected && "font-bold text-accent-fg",
                              idx === active && "ring-2 ring-accent ring-inset",
                            )}
                          >
                            <span className="truncate font-mono">{m.model}</span>
                            <span className="shrink-0 font-mono text-micro text-ink-muted">
                              {g.backend}
                            </span>
                          </div>
                        );
                      })}
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto p-4 text-sm text-ink" aria-live="polite">
        {reply.status === "idle" && (
          <span className="text-ink-muted">Response {pane} will appear here.</span>
        )}
        {reply.status === "running" && <span className="text-ink-muted">Requesting…</span>}
        {reply.status !== "idle" &&
          reply.status !== "running" &&
          reply.text &&
          (raw ? (
            <pre className="font-mono text-xs break-words whitespace-pre-wrap text-ink">
              {reply.text}
            </pre>
          ) : reply.status === "error" ? (
            <pre className="font-mono text-xs break-words whitespace-pre-wrap text-down">
              {reply.text}
            </pre>
          ) : (
            <Markdown text={reply.text} />
          ))}
      </div>

      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 border-t border-hairline bg-inset px-3 py-2 font-mono text-micro text-ink-muted">
        <span className="flex items-center gap-2">
          <span className="readout">
            {reply.latency != null
              ? `Latency: ${reply.latency} ms`
              : reply.status === "running"
                ? "Latency: streaming…"
                : "Latency: --"}
          </span>
          <CopyButton value={reply.text} label={`Copy response ${pane}`} />
          <Button variant="ghost" size="sm" aria-pressed={raw} onClick={() => setRaw((v) => !v)}>
            {raw ? "Rendered" : "Raw"}
          </Button>
        </span>
        <span className="readout">{reply.usage ?? "Tokens: --"}</span>
      </div>
    </Panel>
  );
}
