import { useQuery } from "@tanstack/react-query";
import { ImagePlus, Send, Settings2, Square, Trash2 } from "lucide-react";
import { type KeyboardEvent, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import { Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Page, PageHeader } from "@/components/ui/page";
import { type Health, StatusBadge } from "@/components/ui/status";
import { ownersQuery } from "@/features/projects/api";
import { hasCap, useUIContext } from "@/features/session/api";
import { cn } from "@/lib/cn";
import { fmtNumber } from "@/lib/format";
import { usePlaygroundApiKey } from "@/lib/playground-key";
import {
  gatewayFailure,
  gatewayFetch,
  isAbort,
  modelsOfType,
  readLines,
  serversQuery,
} from "../api";
import { Markdown } from "../markdown";
import { PlaygroundKeyShare } from "../playground-key-share";
import {
  type Accumulator,
  buildChatRequest,
  CHAT_PROVIDERS,
  type ChatProvider,
  conversationTotals,
  gaugeTone,
  type HistoryMessage,
  loadContextWindow,
  newAccumulator,
  parseContextWindow,
  saveContextWindow,
  streamError,
  type TurnStats,
  takeChunk,
  turnStats,
} from "./chat-logic";

interface ChatTurn {
  id: number;
  role: "user" | "assistant" | "error";
  text: string;
  reasoning?: string;
  images?: string[];
  pending?: boolean;
  stopped?: boolean;
  /** The answer text has started to arrive (used to fold the thinking panel). */
  answering?: boolean;
  startedAt?: number;
  /** Seconds from sending until the first answer text arrived. */
  thinkSeconds?: number;
  stats?: TurnStats;
}

interface PendingImage {
  id: number;
  dataUrl: string;
}

type Status = { health: Health; label: string };

let nextId = 1;
const uid = () => nextId++;

const readAsDataUrl = (file: File) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });

const CHAT_PREFS_KEY = "playground.chat.prefs.v1";
const CHAT_HISTORY_PREFIX = "playground.chat.history.v1:";

interface ChatPrefs {
  provider?: ChatProvider;
  model?: string;
  projectId?: string;
  system?: string;
  temperature?: number;
  maxTokens?: number;
  streaming?: boolean;
  vision?: boolean;
  historyEnabled?: boolean;
}

function loadChatPrefs(): ChatPrefs {
  try {
    const raw = localStorage.getItem(CHAT_PREFS_KEY);
    return raw ? (JSON.parse(raw) as ChatPrefs) : {};
  } catch {
    return {};
  }
}

function saveChatPrefs(prefs: ChatPrefs): void {
  try {
    localStorage.setItem(CHAT_PREFS_KEY, JSON.stringify(prefs));
  } catch {
    /* ignore quota/private mode errors */
  }
}

function historyStorageKey(projectId: string, model: string): string {
  return `${CHAT_HISTORY_PREFIX}${projectId || "default"}:${model || "none"}`;
}

function loadStoredChat(
  projectId: string,
  model: string,
): { turns: ChatTurn[]; history: HistoryMessage[] } {
  try {
    const raw = localStorage.getItem(historyStorageKey(projectId, model));
    if (!raw) return { turns: [], history: [] };
    const parsed = JSON.parse(raw) as { turns?: ChatTurn[]; history?: HistoryMessage[] };
    const turns = Array.isArray(parsed.turns) ? parsed.turns : [];
    const maxId = turns.reduce((m, t) => Math.max(m, t.id || 0), 0);
    if (maxId >= nextId) nextId = maxId + 1;
    return {
      turns,
      history: Array.isArray(parsed.history) ? parsed.history : [],
    };
  } catch {
    return { turns: [], history: [] };
  }
}

function saveStoredChat(
  projectId: string,
  model: string,
  turns: ChatTurn[],
  history: HistoryMessage[],
): void {
  try {
    const cleanTurns = turns.filter((t) => !t.pending).slice(-100);
    const cleanHistory = history.slice(-100);
    localStorage.setItem(
      historyStorageKey(projectId, model),
      JSON.stringify({ turns: cleanTurns, history: cleanHistory }),
    );
  } catch {
    /* ignore quota/private mode errors */
  }
}

function clearStoredChat(projectId: string, model: string): void {
  try {
    localStorage.removeItem(historyStorageKey(projectId, model));
  } catch {
    /* ignore */
  }
}

export function ChatPage() {
  const ctx = useUIContext();
  const canListProjects = hasCap(ctx, "projects");
  const initialPrefs = useMemo(() => loadChatPrefs(), []);
  const [provider, setProvider] = useState<ChatProvider>(initialPrefs.provider ?? "ollama");
  const [model, setModel] = useState(initialPrefs.model ?? "");
  const [projectId, setProjectId] = useState(initialPrefs.projectId ?? "");
  const { apiKey, setApiKey, shared: keyShared, setPlaygroundKeySharing } = usePlaygroundApiKey();
  const [system, setSystem] = useState(initialPrefs.system ?? "You are a helpful assistant.");
  const [temperature, setTemperature] = useState(initialPrefs.temperature ?? 0.7);
  const [maxTokens, setMaxTokens] = useState(initialPrefs.maxTokens ?? 2048);
  const [contextWindow, setContextWindow] = useState("");
  const [streaming, setStreaming] = useState(initialPrefs.streaming ?? true);
  const [vision, setVision] = useState(initialPrefs.vision ?? false);
  const [historyEnabled, setHistoryEnabled] = useState(initialPrefs.historyEnabled ?? true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [input, setInput] = useState("");
  const [images, setImages] = useState<PendingImage[]>([]);
  const [turns, setTurns] = useState<ChatTurn[]>([]);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState<Status>({ health: "ok", label: "Ready" });

  const historyRef = useRef<HistoryMessage[]>([]);
  const busyRef = useRef(false);
  busyRef.current = busy;
  const abortRef = useRef<AbortController | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const composerRef = useRef<HTMLTextAreaElement>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const servers = useQuery(serversQuery);
  const projects = useQuery({ ...ownersQuery, enabled: canListProjects });
  const models = useMemo(
    () => modelsOfType(servers.data ?? [], provider),
    [servers.data, provider],
  );
  const activeProject = useMemo(
    () => (projects.data ?? []).find((o) => o.id === projectId) ?? null,
    [projects.data, projectId],
  );

  // Persist user selections so switching pages restores the last choice.
  useEffect(() => {
    saveChatPrefs({
      provider,
      model,
      projectId,
      system,
      temperature,
      maxTokens,
      streaming,
      vision,
      historyEnabled,
    });
  }, [
    provider,
    model,
    projectId,
    system,
    temperature,
    maxTokens,
    streaming,
    vision,
    historyEnabled,
  ]);

  // Keep the selected model valid for the provider once servers load; preserve saved selection while loading.
  useEffect(() => {
    if (!servers.data) return;
    if (models.length === 0) {
      if (model) setModel("");
      return;
    }
    if (!models.includes(model)) setModel(models[0] ?? "");
  }, [servers.data, models, model]);

  // Restore saved chat history per (project, model) when history is enabled.
  useEffect(() => {
    if (!historyEnabled || !model || busyRef.current) return;
    const restored = loadStoredChat(projectId, model);
    historyRef.current = restored.history;
    setTurns(restored.turns);
  }, [historyEnabled, projectId, model]);

  // Persist completed turns whenever history is enabled.
  useEffect(() => {
    if (!historyEnabled || !model || busy) return;
    saveStoredChat(projectId, model, turns, historyRef.current);
  }, [historyEnabled, projectId, model, turns, busy]);

  // Leaving mid-reply: stop the request and keep what was said so far.
  const leaveRef = useRef(() => {});
  useEffect(() => {
    leaveRef.current = () => {
      if (!busy) return;
      abortRef.current?.abort();
      if (!historyEnabled || !model) return;
      const partial = turns.findLast((t) => t.pending)?.text ?? "";
      saveStoredChat(
        projectId,
        model,
        turns
          .filter((t) => !t.pending || t.text)
          .map((t) => (t.pending ? { ...t, pending: false, stopped: true } : t)),
        partial
          ? [...historyRef.current, { role: "assistant", content: partial }]
          : historyRef.current,
      );
    };
  });
  useEffect(() => () => leaveRef.current(), []);

  // The context window is remembered per model.
  useEffect(() => {
    setContextWindow(loadContextWindow(model));
  }, [model]);

  // Keep the newest message in view.
  // biome-ignore lint/correctness/useExhaustiveDependencies: scroll to the bottom whenever the turns change
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [turns]);

  const totals = useMemo(
    () => conversationTotals(turns.flatMap((t) => (t.stats ? [t.stats] : []))),
    [turns],
  );

  const send = async () => {
    const text = input.trim();
    if (busy || (!text && images.length === 0)) return;
    if (!model) {
      toast.error("Select a model first. Use the refresh button if the list is empty.");
      return;
    }
    const userImages = images.map((i) => i.dataUrl);
    const userMsg: HistoryMessage = {
      role: "user",
      content: text,
      ...(userImages.length ? { images: userImages } : {}),
    };
    historyRef.current = [...historyRef.current, userMsg];
    const userTurn: ChatTurn = { id: uid(), role: "user", text, images: userImages };
    const replyId = uid();
    setTurns((ts) => [
      ...ts,
      userTurn,
      {
        id: replyId,
        role: "assistant",
        text: "",
        reasoning: "",
        pending: true,
        startedAt: performance.now(),
      },
    ]);
    setInput("");
    setImages([]);
    if (composerRef.current) composerRef.current.style.height = "";
    setBusy(true);
    setStatus({ health: "warn", label: "Sending" });

    const ctxWindow = parseContextWindow(contextWindow);
    const reqHistory = historyEnabled ? historyRef.current : [userMsg];
    const req = buildChatRequest({
      provider,
      model,
      system,
      history: reqHistory,
      streaming,
      temperature,
      maxTokens,
    });
    const controller = new AbortController();
    abortRef.current = controller;
    const startedAt = performance.now();
    let acc: Accumulator = newAccumulator();
    const patch = (p: Partial<ChatTurn>) =>
      setTurns((ts) => ts.map((t) => (t.id === replyId ? { ...t, ...p } : t)));
    const progress = () =>
      patch({
        text: acc.content,
        reasoning: acc.reasoning,
        answering: acc.firstContentAt !== null,
      });

    try {
      const res = await gatewayFetch(req.url, {
        body: req.body,
        apiKey,
        signal: controller.signal,
      });
      if (!res.ok) throw await gatewayFailure(res);
      setStatus({ health: "warn", label: "Receiving" });

      if (streaming && res.body) {
        for await (const line of readLines(res.body)) {
          const trimmed = line.trim();
          if (!trimmed || trimmed === "data: [DONE]") continue;
          const payload = trimmed.startsWith("data: ") ? trimmed.slice(6) : trimmed;
          let data: Record<string, unknown>;
          try {
            data = JSON.parse(payload);
          } catch {
            continue;
          }
          if (!data || typeof data !== "object") continue;
          const failed = streamError(data);
          if (failed) throw new Error(acc.content ? `${failed} (the reply was cut off)` : failed);
          acc = takeChunk(acc, data, performance.now());
          progress();
        }
      } else {
        const data = (await res.json()) as Record<string, unknown>;
        const failed = streamError(data);
        if (failed) throw new Error(failed);
        acc = takeChunk(acc, data, performance.now());
      }

      let answer = acc.content;
      if (!answer && acc.reasoning)
        answer = "_(The model returned reasoning but no final answer.)_";
      const endedAt = performance.now();
      const stats = turnStats({
        usage: acc.usage,
        promptText: JSON.stringify(req.body.messages),
        completionText: acc.reasoning + answer,
        startedAt,
        firstAnyAt: acc.firstAnyAt,
        endedAt,
        memoryMessages: (req.body.messages as unknown[]).length,
        contextWindow: ctxWindow,
      });
      historyRef.current = [...historyRef.current, { role: "assistant", content: answer }];
      const thinkSeconds =
        acc.firstContentAt !== null ? (acc.firstContentAt - startedAt) / 1000 : undefined;
      patch({
        text: answer,
        reasoning: acc.reasoning,
        pending: false,
        answering: true,
        stats,
        thinkSeconds,
      });
      setStatus({ health: "ok", label: "Ready" });
    } catch (err) {
      if (isAbort(err)) {
        const partial = acc.content;
        if (partial)
          historyRef.current = [...historyRef.current, { role: "assistant", content: partial }];
        patch({ text: partial, reasoning: acc.reasoning, pending: false, stopped: true });
        setStatus({ health: "idle", label: "Stopped" });
      } else {
        // The failed user message is dropped from the history so the next turn starts clean.
        historyRef.current = historyRef.current.slice(0, -1);
        const message = err instanceof Error ? err.message : "Request failed";
        setTurns((ts) =>
          ts.map((t) =>
            t.id === replyId ? { ...t, role: "error", text: message, pending: false } : t,
          ),
        );
        setStatus({ health: "down", label: "Error" });
      }
    } finally {
      abortRef.current = null;
      setBusy(false);
    }
  };

  const clearChat = () => {
    if (busy) return;
    historyRef.current = [];
    setTurns([]);
    clearStoredChat(projectId, model);
    setStatus({ health: "ok", label: "Ready" });
  };

  const onComposerKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  };

  const autosize = (el: HTMLTextAreaElement) => {
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 200)}px`;
  };

  const attach = async (files: FileList | null) => {
    if (!files) return;
    const added: PendingImage[] = [];
    for (const file of Array.from(files)) {
      if (!file.type.startsWith("image/")) continue;
      added.push({ id: uid(), dataUrl: await readAsDataUrl(file) });
    }
    setImages((prev) => [...prev, ...added]);
    if (fileRef.current) fileRef.current.value = "";
  };

  const modelStatus = servers.isError
    ? "Couldn't load model servers"
    : servers.isPending
      ? "Loading…"
      : models.length
        ? `${models.length} model${models.length === 1 ? "" : "s"}`
        : "No models found. Add models on the Model servers page.";

  return (
    <Page className="flex h-[calc(100dvh-9rem)] min-h-[32rem] flex-col space-y-3">
      <PageHeader
        title="Chat"
        description="Talk to a model through the gateway. Streams replies and shows tokens, speed and context use."
        actions={
          <>
            {vision && (
              <span className="inline-flex items-center gap-1.5 rounded-control border border-accent/40 bg-accent/10 px-2 py-1 text-caption font-medium text-accent-fg">
                <ImagePlus aria-hidden className="size-3.5" />
                Vision
              </span>
            )}
            <StatusBadge health={status.health} label={status.label} />
            <Button variant="secondary" size="sm" onClick={clearChat} disabled={busy}>
              <Trash2 aria-hidden />
              Clear
            </Button>
          </>
        }
      />

      <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-panel border border-hairline bg-raised md:flex-row">
        <div className="shrink-0 border-b border-hairline md:hidden">
          <button
            type="button"
            className="flex h-11 w-full items-center justify-between px-4 text-sm font-semibold text-ink"
            aria-expanded={settingsOpen}
            aria-controls="chat-settings"
            onClick={() => setSettingsOpen((v) => !v)}
          >
            <span className="inline-flex items-center gap-2">
              <Settings2 aria-hidden className="size-4" />
              Settings
            </span>
            <span className="text-caption text-ink-muted">{settingsOpen ? "Hide" : "Show"}</span>
          </button>
        </div>

        <aside
          id="chat-settings"
          className={cn(
            "min-h-0 w-full shrink-0 flex-col gap-4 overflow-y-auto border-hairline bg-inset p-4 md:flex md:w-72 md:border-r md:border-b-0",
            settingsOpen ? "flex max-h-[60%] border-b" : "hidden",
          )}
        >
          {canListProjects && (
            <Field label="Project" hint="Scopes saved chat history per project.">
              {(p) => (
                <Select
                  {...p}
                  value={projectId}
                  onChange={(e) => setProjectId(e.target.value)}
                  disabled={busy}
                >
                  <option value="">Default (no project)</option>
                  {(projects.data ?? []).map((o) => (
                    <option key={o.id} value={o.id}>
                      {o.name} ({o.id})
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          )}

          <Field label="Server type">
            {(p) => (
              <Select
                {...p}
                value={provider}
                onChange={(e) => setProvider(e.target.value as ChatProvider)}
                disabled={busy}
              >
                {CHAT_PROVIDERS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </Select>
            )}
          </Field>

          <div className="grid gap-1.5">
            <div className="flex items-center justify-between">
              <label htmlFor="chat-model" className="text-caption font-medium text-ink-muted">
                Model
              </label>
              <Button
                variant="ghost"
                size="sm"
                aria-label="Refresh models"
                onClick={() => void servers.refetch()}
                loading={servers.isFetching}
              >
                Refresh
              </Button>
            </div>
            <Select
              id="chat-model"
              value={model}
              onChange={(e) => setModel(e.target.value)}
              disabled={busy || models.length === 0}
            >
              {models.length === 0 && <option value="">No models</option>}
              {models.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </Select>
            <p className="text-caption text-ink-muted">{modelStatus}</p>
          </div>

          <Field label="Gateway API key" hint="Empty uses your sign-in.">
            {(p) => (
              <Input
                {...p}
                type="password"
                autoComplete="off"
                placeholder="sk-gateway-…"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
              />
            )}
          </Field>
          <PlaygroundKeyShare shared={keyShared} onSharingChange={setPlaygroundKeySharing} />

          <Field label="System prompt">
            {(p) => (
              <Textarea
                {...p}
                rows={3}
                value={system}
                onChange={(e) => setSystem(e.target.value)}
              />
            )}
          </Field>

          <Field label={`Temperature ${temperature.toFixed(1)}`}>
            {(p) => (
              <input
                {...p}
                type="range"
                min={0}
                max={2}
                step={0.1}
                value={temperature}
                onChange={(e) => setTemperature(Number(e.target.value))}
                className="w-full accent-accent"
              />
            )}
          </Field>

          <div className="grid grid-cols-2 gap-3">
            <Field label="Max tokens">
              {(p) => (
                <Input
                  {...p}
                  type="number"
                  min={64}
                  max={8192}
                  value={maxTokens}
                  onChange={(e) => setMaxTokens(Number(e.target.value))}
                />
              )}
            </Field>
          </div>

          <Field
            label="Context window (tokens)"
            hint="Optional. Drives the context gauge. Remembered per model."
          >
            {(p) => (
              <Input
                {...p}
                type="number"
                min={512}
                step={512}
                placeholder="Unknown, for example 32768"
                value={contextWindow}
                onChange={(e) => {
                  setContextWindow(e.target.value);
                  saveContextWindow(model, e.target.value);
                }}
              />
            )}
          </Field>

          <div className="grid gap-3 border-t border-hairline pt-4">
            <Switch
              checked={historyEnabled}
              onCheckedChange={setHistoryEnabled}
              label="Chat history"
              description="Save messages locally and send prior turns as context."
            />
            <Switch checked={streaming} onCheckedChange={setStreaming} label="Streaming" />
            <Switch
              checked={vision}
              onCheckedChange={setVision}
              label="Vision mode"
              description="Attach images to messages."
            />
          </div>
        </aside>

        <section className="flex min-h-0 min-w-0 flex-1 flex-col" aria-label="Conversation">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-hairline bg-inset/60 px-4 py-2">
            <div className="flex min-w-0 items-baseline gap-2">
              <span className="truncate text-sm font-semibold text-ink readout">
                {model || "No model selected"}
              </span>
              <span className="text-caption text-ink-muted">{provider}</span>
              {activeProject && (
                <span className="truncate text-caption text-ink-faint">· {activeProject.name}</span>
              )}
              {!historyEnabled && <span className="text-caption text-warn">· History off</span>}
            </div>
            <span className="readout text-caption text-ink-muted" aria-live="polite">
              {totals.turns > 0
                ? `${totals.turns} turn${totals.turns === 1 ? "" : "s"} · ${totals.estimated ? "≈" : ""}${fmtNumber(totals.prompt + totals.completion)} tokens (in ${totals.estimated ? "≈" : ""}${fmtNumber(totals.prompt)} · out ${totals.estimated ? "≈" : ""}${fmtNumber(totals.completion)})${totals.contextPct != null ? ` · context ${totals.contextPct}%` : ""}`
                : ""}
            </span>
          </div>

          <div
            ref={scrollRef}
            role="log"
            aria-live="off"
            className="min-h-0 flex-1 space-y-5 overflow-y-auto p-4 md:p-6"
          >
            {turns.length === 0 && (
              <div className="grid h-full place-items-center text-center">
                <div>
                  <p className="font-semibold text-ink">Start a conversation</p>
                  <p className="mt-1 text-sm text-ink-muted">
                    Pick a model on the left, then type a message below. Enter sends, Shift + Enter
                    adds a line.
                  </p>
                </div>
              </div>
            )}
            {turns.map((t) =>
              t.role === "user" ? (
                <UserTurn key={t.id} turn={t} />
              ) : t.role === "error" ? (
                <ErrorTurn key={t.id} turn={t} />
              ) : (
                <AssistantTurn key={t.id} turn={t} />
              ),
            )}
          </div>

          {images.length > 0 && (
            <div className="flex flex-wrap gap-2 border-t border-hairline px-4 pt-3">
              {images.map((img) => (
                <div
                  key={img.id}
                  className="relative size-16 overflow-hidden rounded-control border border-accent/50"
                >
                  <img src={img.dataUrl} alt="" className="size-full object-cover" />
                  <button
                    type="button"
                    aria-label="Remove image"
                    className="absolute top-0.5 right-0.5 grid size-5 place-items-center rounded-full bg-black/70 text-white"
                    onClick={() => setImages((prev) => prev.filter((i) => i.id !== img.id))}
                  >
                    ×
                  </button>
                </div>
              ))}
            </div>
          )}

          <div className="flex items-end gap-2 border-t border-hairline bg-inset/60 p-3 md:p-4">
            {vision && (
              <>
                <Button
                  variant="secondary"
                  size="icon"
                  className="size-11"
                  aria-label="Attach image"
                  title="Attach image"
                  disabled={busy}
                  onClick={() => fileRef.current?.click()}
                >
                  <ImagePlus aria-hidden />
                </Button>
                <input
                  ref={fileRef}
                  type="file"
                  accept="image/*"
                  multiple
                  className="hidden"
                  onChange={(e) => void attach(e.target.files)}
                />
              </>
            )}
            <textarea
              ref={composerRef}
              rows={1}
              aria-label="Chat message"
              placeholder="Type a message…"
              value={input}
              onChange={(e) => {
                setInput(e.target.value);
                autosize(e.currentTarget);
              }}
              onKeyDown={onComposerKey}
              className="min-h-11 flex-1 resize-none rounded-panel border border-hairline bg-raised px-3 py-2.5 text-[1rem] leading-6 text-ink placeholder:text-ink-faint focus-visible:border-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent/30 md:text-sm md:leading-[22px]"
            />
            {busy ? (
              <Button
                variant="secondary"
                size="icon"
                className="size-11"
                aria-label="Stop"
                title="Stop"
                onClick={() => abortRef.current?.abort()}
              >
                <Square aria-hidden />
              </Button>
            ) : (
              <Button
                variant="primary"
                size="icon"
                className="size-11"
                aria-label="Send message"
                title="Send"
                disabled={!input.trim() && images.length === 0}
                onClick={() => void send()}
              >
                <Send aria-hidden />
              </Button>
            )}
          </div>
        </section>
      </div>
    </Page>
  );
}

function UserTurn({ turn }: { turn: ChatTurn }) {
  return (
    <div className="flex justify-end">
      <div className="max-w-[85%] space-y-2 rounded-panel rounded-br-sm bg-accent px-4 py-2.5 text-sm text-accent-ink md:max-w-[70%]">
        {turn.images?.map((src) => (
          <img key={src.slice(-24)} src={src} alt="Attached" className="max-h-48 rounded-control" />
        ))}
        {turn.text && <p className="break-words whitespace-pre-wrap">{turn.text}</p>}
      </div>
    </div>
  );
}

function ErrorTurn({ turn }: { turn: ChatTurn }) {
  return (
    <div className="flex items-start gap-3">
      <span className="grid size-8 shrink-0 place-items-center rounded-control bg-down-soft text-caption font-bold text-down">
        !
      </span>
      <p
        role="alert"
        className="min-w-0 max-w-[85%] break-words rounded-panel border border-down/40 bg-down-soft px-3 py-2 text-sm text-down"
      >
        {turn.text}
      </p>
    </div>
  );
}

function AssistantTurn({ turn }: { turn: ChatTurn }) {
  const [open, setOpen] = useState(true);
  const userToggled = useRef(false);
  const [now, setNow] = useState(() => performance.now());

  // While waiting, the thinking label counts the seconds so a long wait reads as progress.
  useEffect(() => {
    if (!turn.pending) return;
    const id = window.setInterval(() => setNow(performance.now()), 1000);
    return () => window.clearInterval(id);
  }, [turn.pending]);

  // Show live reasoning, then fold it away once the answer starts (unless the user opened it).
  useEffect(() => {
    if (!turn.answering || userToggled.current) return;
    const id = window.setTimeout(() => setOpen(false), 3000);
    return () => window.clearTimeout(id);
  }, [turn.answering]);

  const elapsed = turn.startedAt ? Math.round((now - turn.startedAt) / 1000) : 0;
  const thinking = turn.pending && !turn.text && !turn.reasoning;

  return (
    <div className="flex items-start gap-3">
      <span className="grid size-8 shrink-0 place-items-center rounded-control bg-accent text-caption font-bold text-accent-ink">
        AI
      </span>
      <div className="min-w-0 max-w-[90%] flex-1 space-y-2">
        <div className="rounded-panel rounded-tl-sm border border-hairline bg-inset px-4 py-3">
          {thinking && (
            <p className="flex items-center gap-2 text-caption text-ink-muted">
              <span className="flex gap-1" aria-hidden>
                <span className="size-1.5 animate-bounce rounded-full bg-accent" />
                <span className="size-1.5 animate-bounce rounded-full bg-accent [animation-delay:150ms]" />
                <span className="size-1.5 animate-bounce rounded-full bg-accent [animation-delay:300ms]" />
              </span>
              Thinking… {elapsed}s
            </p>
          )}
          {turn.reasoning && (
            <details
              open={open}
              onToggle={(e) => {
                userToggled.current = true;
                setOpen(e.currentTarget.open);
              }}
              className="mb-2 border-l-2 border-hairline pl-3"
            >
              <summary className="cursor-pointer text-caption text-ink-muted select-none">
                {turn.pending && !turn.answering
                  ? `Thinking… ${elapsed}s`
                  : turn.thinkSeconds != null
                    ? `Thought for ${Math.max(0, turn.thinkSeconds).toFixed(1)}s`
                    : "Thinking"}
              </summary>
              <p className="mt-1 max-h-56 overflow-y-auto text-caption leading-snug whitespace-pre-wrap text-ink-muted">
                {turn.reasoning}
              </p>
            </details>
          )}
          {turn.text && <Markdown text={turn.text} />}
          {turn.stopped && (
            <p className="mt-2 text-caption text-ink-muted">Stopped. The reply above is partial.</p>
          )}
        </div>

        {turn.stats && <TurnStatsRow stats={turn.stats} text={turn.text} />}
      </div>
    </div>
  );
}

function TurnStatsRow({ stats, text }: { stats: TurnStats; text: string }) {
  const approx = stats.exact ? "" : "≈";
  const tone = stats.contextPct != null ? gaugeTone(stats.contextPct) : null;
  return (
    <div className="readout flex flex-wrap items-center gap-x-3 gap-y-1 text-micro text-ink-muted">
      <span title="Tokens the model read for this reply (system prompt and whole history)">
        In{" "}
        <b className="font-semibold text-ink">
          {approx}
          {fmtNumber(stats.prompt)}
        </b>
      </span>
      <span title="Tokens the model generated">
        Out{" "}
        <b className="font-semibold text-ink">
          {approx}
          {fmtNumber(stats.completion)}
        </b>
      </span>
      <span>
        Total{" "}
        <b className="font-semibold text-ink">
          {approx}
          {fmtNumber(stats.total)}
        </b>
      </span>
      <span>
        {stats.seconds.toFixed(1)}s
        {stats.firstTokenSeconds != null
          ? ` · first token ${stats.firstTokenSeconds.toFixed(1)}s`
          : ""}
        {stats.tokensPerSecond ? ` · ${stats.tokensPerSecond.toFixed(0)} tok/s` : ""}
      </span>
      <span title="Messages sent as context, including the system prompt">
        Memory <b className="font-semibold text-ink">{stats.memoryMessages}</b> msgs
      </span>
      {stats.contextPct != null && stats.contextWindow && (
        <span title="Prompt tokens of this turn divided by the context window">
          Context <b className="font-semibold text-ink">{fmtNumber(stats.prompt)}</b> /{" "}
          {fmtNumber(stats.contextWindow)} ({stats.contextPct.toFixed(0)}%)
          <span className="ml-1.5 inline-block h-1 w-16 overflow-hidden rounded-full bg-hairline align-middle">
            <span
              className={cn(
                "block h-full",
                tone === "down" && "bg-down",
                tone === "warn" && "bg-warn",
                tone === "ok" && "bg-ok",
              )}
              style={{ width: `${stats.contextPct.toFixed(1)}%` }}
            />
          </span>
        </span>
      )}
      {!stats.exact && (
        <span title="The server did not report usage. Counts are estimated at about 4 characters per token.">
          estimated
        </span>
      )}
      <CopyButton value={text} label="Copy reply" />
    </div>
  );
}
