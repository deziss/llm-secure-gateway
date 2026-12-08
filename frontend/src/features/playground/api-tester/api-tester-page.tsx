import { useMutation, useQuery } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { History, Search, Send, Square, Trash2 } from "lucide-react";
import { type FormEvent, type KeyboardEvent, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import {
  compareSortValues,
  SortableTh,
  type SortState,
  toggleSort,
} from "@/components/ui/data-table";
import { Field, Select, Switch, Textarea } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Page, PageHeader } from "@/components/ui/page";
import { Panel, PanelHeader } from "@/components/ui/panel";
import { Segmented } from "@/components/ui/segmented";
import { type Health, StatusBadge } from "@/components/ui/status";
import { Tabs } from "@/components/ui/tabs";
import { cn } from "@/lib/cn";
import { fmtNumber } from "@/lib/format";
import { usePlaygroundApiKey } from "@/lib/playground-key";
import { GatewayError, gatewayFetch, modelsOfType, serversQuery } from "../api";
import { PlaygroundKeyShare } from "../playground-key-share";
import {
  type ApiForm,
  type ApiResult,
  buildPath,
  curlSnippet,
  defaultMethodFor,
  effectiveBody,
  emptyResult,
  endpointsFor,
  GATEWAY_HEADERS,
  type HistoryEntry,
  isBodyless,
  jsonTokens,
  jsSnippet,
  loadHistory,
  METHODS,
  PROVIDERS,
  pythonSnippet,
  type SnippetInput,
  saveHistory,
  sendApi,
  timeAgo,
  tokensPerSecond,
} from "./request";

export type ResponseTab = "body" | "headers" | "stream" | "code";
const route = getRouteApi("/_admin/playground/");

const fmtMs = (ms: number | null | undefined) =>
  ms == null ? "–" : ms < 1000 ? `${Math.round(ms)} ms` : `${(ms / 1000).toFixed(2)} s`;

const PHASE: Record<ApiResult["phase"], { label: string; health: Health }> = {
  connecting: { label: "Connecting", health: "warn" },
  receiving: { label: "Receiving", health: "warn" },
  done: { label: "Complete", health: "ok" },
  error: { label: "Error", health: "down" },
  stopped: { label: "Stopped", health: "idle" },
};

const INITIAL: ApiForm = {
  mode: "standard",
  provider: "ollama",
  backend: "",
  endpoint: "api/chat",
  method: "POST",
  model: "",
  message: "Hello! How are you?",
  stream: true,
  customBody: null,
};

export function ApiTesterPage() {
  const { tab } = route.useSearch();
  const navigate = route.useNavigate();
  const setTab = (next: ResponseTab) => navigate({ search: { tab: next }, replace: true });

  const [form, setForm] = useState<ApiForm>(INITIAL);
  const { apiKey, setApiKey, shared: keyShared, setPlaygroundKeySharing } = usePlaygroundApiKey();
  const [showEditor, setShowEditor] = useState(false);
  const [fetchedModels, setFetchedModels] = useState<string[] | null>(null);
  const [modelStatus, setModelStatus] = useState<{
    tone: "ok" | "warn" | "down" | "muted";
    text: string;
  } | null>(null);
  const [result, setResult] = useState<ApiResult | null>(null);
  const [bodyView, setBodyView] = useState<"text" | "json">("text");
  const [codeLang, setCodeLang] = useState<"curl" | "python" | "js">("curl");
  const [headerQuery, setHeaderQuery] = useState("");
  const [headerSort, setHeaderSort] = useState<SortState>(null);
  const [history, setHistory] = useState<HistoryEntry[]>(() => loadHistory());
  const abortRef = useRef<AbortController | null>(null);
  const [sending, setSending] = useState(false);

  const servers = useQuery(serversQuery);
  const serverList = useMemo(() => servers.data ?? [], [servers.data]);
  const fetchModels = useMutation({
    mutationFn: async () => {
      const res = await gatewayFetch("/admin/models?limit=500");
      if (!res.ok) throw new GatewayError(res.status, `HTTP ${res.status}`);
      return (await res.json()) as {
        models: { model: string; backend: string; backend_type: string }[];
      };
    },
  });

  // Default to the first server when the direct list arrives.
  useEffect(() => {
    if (!form.backend && serverList.length)
      setForm((f) => ({ ...f, backend: serverList[0]?.name ?? "" }));
  }, [serverList, form.backend]);

  const endpoints = endpointsFor(
    form.mode === "direct"
      ? (serverList.find((s) => s.name === form.backend)?.backend_type ?? "custom")
      : form.provider,
  );

  const modelOptions = useMemo(() => {
    if (fetchedModels) return fetchedModels;
    if (form.mode === "direct")
      return serverList.find((s) => s.name === form.backend)?.models ?? [];
    return modelsOfType(serverList, form.provider);
  }, [fetchedModels, form.mode, form.backend, form.provider, serverList]);

  const visibleHeaders = useMemo(() => {
    const raw = result?.headers ?? [];
    const needle = headerQuery.trim().toLowerCase();
    const filtered = needle
      ? raw.filter(([k, v]) => k.toLowerCase().includes(needle) || v.toLowerCase().includes(needle))
      : raw;
    if (!headerSort) {
      return [...filtered].sort(
        ([a], [b]) =>
          Number(!!GATEWAY_HEADERS[b]) - Number(!!GATEWAY_HEADERS[a]) || a.localeCompare(b),
      );
    }
    const idx = headerSort.id === "value" ? 1 : 0;
    return [...filtered].sort(
      (a, b) => compareSortValues(a[idx], b[idx], headerSort.desc) || a[0].localeCompare(b[0]),
    );
  }, [result?.headers, headerQuery, headerSort]);

  const update = (patch: Partial<ApiForm>) => setForm((f) => ({ ...f, ...patch }));

  const setMode = (mode: ApiForm["mode"]) => {
    setFetchedModels(null);
    setModelStatus(null);
    update({ mode, model: "" });
  };

  const onEndpointChange = (endpoint: string) =>
    update({ endpoint, method: defaultMethodFor(endpoint) });

  const onProviderChange = (provider: string) => {
    setFetchedModels(null);
    setModelStatus(null);
    const next = endpointsFor(provider);
    const endpoint = next.some((e) => e.value === form.endpoint)
      ? form.endpoint
      : (next[0]?.value ?? "");
    update({ provider, model: "", endpoint, method: defaultMethodFor(endpoint) });
  };

  const onBackendChange = (backend: string) => {
    setFetchedModels(null);
    setModelStatus(null);
    const type = serverList.find((s) => s.name === backend)?.backend_type ?? "custom";
    const next = endpointsFor(type);
    const endpoint = next.some((e) => e.value === form.endpoint)
      ? form.endpoint
      : (next[0]?.value ?? "");
    update({ backend, model: "", endpoint, method: defaultMethodFor(endpoint) });
  };

  const onFetchModels = async () => {
    setModelStatus({ tone: "muted", text: "Fetching models from all servers…" });
    try {
      const data = await fetchModels.mutateAsync();
      const list = data.models.filter((m) =>
        form.mode === "direct" ? m.backend === form.backend : m.backend_type === form.provider,
      );
      if (list.length) {
        setFetchedModels(list.map((m) => m.model));
        setModelStatus({ tone: "ok", text: `Found ${list.length} model(s)` });
      } else {
        setFetchedModels([]);
        setModelStatus({
          tone: "warn",
          text: "No models found. Sync models on the Model servers page first.",
        });
      }
    } catch (err) {
      setModelStatus({ tone: "down", text: (err as Error).message });
    }
  };

  // Request editor: the generated body is shown until "Use custom body" is on.
  const generatedBodyText = useMemo(() => {
    const probe: ApiForm = { ...form, customBody: null };
    const body = effectiveBody(probe);
    return body ? JSON.stringify(body, null, 2) : "(no body for this endpoint)";
  }, [form]);
  const bodyText = form.customBody ?? generatedBodyText;
  const useCustom = form.customBody !== null;

  const path = buildPath(form);
  const origin = typeof window === "undefined" ? "" : window.location.origin;
  const url = `${origin}${path}`;

  let codeText = "";
  try {
    const snippetInput: SnippetInput = {
      method: form.method,
      url,
      endpoint: form.endpoint,
      body: effectiveBody(form),
    };
    codeText =
      codeLang === "curl"
        ? curlSnippet(snippetInput)
        : codeLang === "python"
          ? pythonSnippet(snippetInput)
          : jsSnippet(snippetInput);
  } catch (err) {
    codeText = `The custom request body is not valid JSON: ${(err as Error).message}`;
  }
  const curlPreview = curlSnippet({
    method: form.method,
    url,
    endpoint: form.endpoint,
    body: safeBody(form),
  });

  const send = async (f: ApiForm = form) => {
    if (sending) return;
    const controller = new AbortController();
    abortRef.current = controller;
    setSending(true);
    setResult(emptyResult());
    setTab("body");
    const final = await sendApi(f, {
      apiKey,
      signal: controller.signal,
      onUpdate: setResult,
    });
    setResult(final);
    abortRef.current = null;
    setSending(false);
    const entry: HistoryEntry = {
      ...f,
      id: Date.now() + Math.random(),
      at: Date.now(),
      status: final.status ?? "error",
      ms: final.total != null ? Math.round(final.total) : null,
    };
    setHistory((prev) => {
      const next = [entry, ...prev].slice(0, 20);
      saveHistory(next);
      return next;
    });
    if (final.phase === "error" && final.status === null)
      toast.error(final.error ?? "Request failed");
  };

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    void send();
  };

  const onFormKey = (e: KeyboardEvent<HTMLFormElement>) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      void send();
    }
  };

  const restore = (h: HistoryEntry) => {
    setFetchedModels(null);
    setForm(formFromEntry(h));
  };

  const clearResult = () => {
    setResult(null);
    setBodyView("text");
  };

  const tabText = (): string => {
    if (!result) return "";
    if (tab === "body")
      return bodyView === "json"
        ? result.json
          ? JSON.stringify(result.json, null, 2)
          : ""
        : result.text;
    if (tab === "headers") return result.headers.map(([k, v]) => `${k}: ${v}`).join("\n");
    if (tab === "stream") return result.events.map((e) => e.line).join("\n");
    return codeText;
  };

  const phase = result ? PHASE[result.phase] : { label: "Waiting", health: "idle" as Health };
  const tps = result ? tokensPerSecond(result) : null;

  return (
    <Page>
      <PageHeader
        title="API tester"
        description="Send a raw request to a gateway route and inspect the reply, headers and stream."
      />
      <div className="grid grid-cols-1 gap-4 md:grid-cols-[19rem_minmax(0,1fr)]">
        <div className="min-w-0 space-y-4 self-start">
          <Panel className="border border-hairline">
            <PanelHeader title="Request" />
            <form onSubmit={onSubmit} onKeyDown={onFormKey} className="grid gap-3 p-4">
              <Segmented
                label="Routing mode"
                fullWidth
                value={form.mode}
                options={[
                  { value: "standard", label: "By type" },
                  { value: "direct", label: "Pick server" },
                ]}
                onChange={setMode}
              />
              <p className="text-caption text-ink-muted">
                {form.mode === "standard"
                  ? "By type: the gateway picks a healthy server of that type and fails over if it errors."
                  : "Pick server: the request goes to this server only, with no fallback."}
              </p>

              {form.mode === "standard" ? (
                <Field label="Server type">
                  {(p) => (
                    <Select
                      {...p}
                      value={form.provider}
                      onChange={(e) => onProviderChange(e.target.value)}
                    >
                      {PROVIDERS.map((o) => (
                        <option key={o.value} value={o.value}>
                          {o.label}
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
              ) : (
                <Field
                  label="Model server"
                  hint={servers.isError ? "Couldn't load model servers." : undefined}
                >
                  {(p) => (
                    <Select
                      {...p}
                      value={form.backend}
                      onChange={(e) => onBackendChange(e.target.value)}
                    >
                      {serverList.length === 0 && <option value="">No model servers found</option>}
                      {serverList.map((s) => (
                        <option key={s.name} value={s.name}>
                          {s.name} ({s.backend_type})
                        </option>
                      ))}
                    </Select>
                  )}
                </Field>
              )}

              <Field label="Endpoint">
                {(p) => (
                  <Select
                    {...p}
                    value={form.endpoint}
                    onChange={(e) => onEndpointChange(e.target.value)}
                  >
                    {endpoints.map((o) => (
                      <option key={o.value} value={o.value}>
                        {o.label}
                      </option>
                    ))}
                  </Select>
                )}
              </Field>

              <Field label="HTTP method">
                {(p) => (
                  <Select
                    {...p}
                    value={form.method}
                    onChange={(e) => update({ method: e.target.value })}
                  >
                    {METHODS.map((m) => (
                      <option key={m}>{m}</option>
                    ))}
                  </Select>
                )}
              </Field>

              {!isBodyless(form.endpoint) && (
                <>
                  <div className="grid gap-1.5">
                    <div className="flex items-center justify-between gap-2">
                      <label
                        htmlFor="api-model"
                        className="text-caption font-medium text-ink-muted"
                      >
                        Model
                      </label>
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={onFetchModels}
                        loading={fetchModels.isPending}
                      >
                        Fetch models
                      </Button>
                    </div>
                    <Select
                      id="api-model"
                      value={form.model}
                      onChange={(e) => update({ model: e.target.value })}
                    >
                      <option value="">
                        {modelOptions.length
                          ? "Select a model…"
                          : "No models available. Fetch models."}
                      </option>
                      {modelOptions.map((m) => (
                        <option key={m} value={m}>
                          {m}
                        </option>
                      ))}
                    </Select>
                    {modelStatus && (
                      <p
                        className={cn(
                          "text-caption",
                          modelStatus.tone === "ok" && "text-ok",
                          modelStatus.tone === "warn" && "text-warn",
                          modelStatus.tone === "down" && "text-down",
                          modelStatus.tone === "muted" && "text-ink-muted",
                        )}
                      >
                        {modelStatus.text}
                      </p>
                    )}
                  </div>

                  <Field
                    label="API key (gateway key)"
                    hint="From the Projects page. Empty uses your sign-in."
                  >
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
                  <PlaygroundKeyShare
                    shared={keyShared}
                    onSharingChange={setPlaygroundKeySharing}
                  />

                  <Field label="Message">
                    {(p) => (
                      <Textarea
                        {...p}
                        rows={3}
                        placeholder="Enter your message…"
                        value={form.message}
                        onChange={(e) => update({ message: e.target.value })}
                      />
                    )}
                  </Field>

                  <Switch
                    checked={form.stream}
                    onCheckedChange={(v) => update({ stream: v })}
                    label="Streaming"
                    description="Read the reply as server-sent events."
                  />
                </>
              )}

              {isBodyless(form.endpoint) && (
                <div className="rounded-control border border-hairline bg-inset p-3 text-sm text-ink">
                  This is a <strong>GET</strong> endpoint. It needs no model, message or body. Just
                  send.
                  <Field label="API key (gateway key)" className="mt-3">
                    {(p) => (
                      <Input
                        {...p}
                        type="password"
                        autoComplete="off"
                        value={apiKey}
                        onChange={(e) => setApiKey(e.target.value)}
                      />
                    )}
                  </Field>
                  <PlaygroundKeyShare
                    className="mt-3"
                    shared={keyShared}
                    onSharingChange={setPlaygroundKeySharing}
                  />
                </div>
              )}

              <div>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => setShowEditor((v) => !v)}
                  aria-expanded={showEditor}
                >
                  {showEditor ? "Hide request editor" : "Show request editor"}
                </Button>
              </div>

              {showEditor && (
                <div className="grid gap-3">
                  <Field
                    label="cURL command"
                    hint="The key is a placeholder. Set LLM_GATEWAY_KEY in your shell."
                  >
                    {(p) => (
                      <Textarea
                        {...p}
                        readOnly
                        rows={5}
                        className="min-h-0 font-mono text-xs"
                        value={curlPreview}
                      />
                    )}
                  </Field>
                  <div className="flex items-center justify-between gap-2">
                    <Switch
                      checked={useCustom}
                      onCheckedChange={(on) =>
                        update({ customBody: on ? generatedBodyText : null })
                      }
                      label="Use custom body"
                      description="Send exactly this JSON instead of the generated one."
                    />
                  </div>
                  <Field label="Request body (JSON)">
                    {(p) => (
                      <Textarea
                        {...p}
                        rows={7}
                        className="min-h-0 font-mono text-xs"
                        value={bodyText}
                        disabled={!useCustom}
                        onChange={(e) => update({ customBody: e.target.value })}
                      />
                    )}
                  </Field>
                </div>
              )}

              <div className="flex gap-2">
                {sending ? (
                  <Button
                    variant="secondary"
                    className="flex-1"
                    onClick={() => abortRef.current?.abort()}
                  >
                    <Square aria-hidden />
                    Stop
                  </Button>
                ) : (
                  <Button type="submit" variant="primary" className="flex-1">
                    <Send aria-hidden />
                    Send
                  </Button>
                )}
                <Button variant="secondary" onClick={clearResult} disabled={sending}>
                  Clear
                </Button>
              </div>
              <p className="text-caption text-ink-faint">Ctrl or Cmd + Enter sends.</p>
            </form>
          </Panel>

          <Panel className="border border-hairline">
            <PanelHeader
              title="History"
              icon={<History aria-hidden />}
              actions={
                history.length > 0 ? (
                  <Button
                    variant="ghost"
                    size="sm"
                    onClick={() => {
                      setHistory([]);
                      saveHistory([]);
                    }}
                  >
                    <Trash2 aria-hidden />
                    Clear
                  </Button>
                ) : null
              }
            />
            {history.length === 0 ? (
              <p className="p-4 text-caption text-ink-muted">
                No requests yet. The last 20 appear here, kept in this browser.
              </p>
            ) : (
              <ul className="max-h-72 divide-y divide-hairline overflow-y-auto">
                {history.map((h) => {
                  const ok = typeof h.status === "number" && h.status < 400;
                  return (
                    <li key={h.id} className="flex items-center gap-2 px-3 py-2 text-caption">
                      <span
                        aria-hidden
                        className={cn("size-1.5 shrink-0 rounded-full", ok ? "bg-ok" : "bg-down")}
                        title={String(h.status ?? "error")}
                      />
                      <button
                        type="button"
                        className="min-w-0 flex-1 text-left"
                        onClick={() => restore(h)}
                        title="Load into the form"
                      >
                        <span className="block truncate font-medium text-ink readout">
                          {h.method} {h.endpoint}
                        </span>
                        <span className="block truncate text-ink-muted">
                          {[
                            h.mode === "direct" ? h.backend : h.provider,
                            h.model,
                            h.ms != null ? fmtMs(h.ms) : null,
                            timeAgo(h.at),
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </span>
                      </button>
                      <Button
                        variant="ghost"
                        size="sm"
                        aria-label={`Run again: ${h.method} ${h.endpoint}`}
                        disabled={sending}
                        onClick={() => {
                          restore(h);
                          void send(formFromEntry(h));
                        }}
                      >
                        Run
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
          </Panel>
        </div>

        <Panel className="flex min-w-0 flex-col border border-hairline">
          <PanelHeader
            title="Response"
            actions={<StatusBadge health={phase.health} label={phase.label} />}
          />
          <dl className="grid grid-cols-2 gap-px border-b border-hairline bg-hairline text-center sm:grid-cols-3 lg:grid-cols-6">
            <Timing label="Status" value={result?.status ?? "–"} />
            <Timing label="First byte" value={fmtMs(result?.ttfb)} />
            <Timing label="First token" value={fmtMs(result?.first)} />
            <Timing label="Total" value={fmtMs(result?.total)} />
            <Timing
              label="Tokens in / out"
              value={
                result && (result.usage.in != null || result.usage.out != null)
                  ? `${result.usage.in ?? "?"} / ${result.usage.out ?? "?"}`
                  : "–"
              }
            />
            <Timing label="Speed" value={tps != null ? `${tps.toFixed(1)} tok/s` : "–"} />
          </dl>

          <div className="flex flex-wrap items-center justify-between gap-2 px-3 pt-2">
            <Tabs
              label="Response view"
              value={tab}
              onValueChange={setTab}
              tabs={[
                { value: "body", label: "Body" },
                { value: "headers", label: "Headers", count: result?.headers.length || undefined },
                {
                  value: "stream",
                  label: "Stream",
                  count: result?.streamed ? result.events.length : undefined,
                },
                { value: "code", label: "Code" },
              ]}
              className="min-w-0 flex-1"
            />
            <div className="flex items-center gap-2 py-1">
              {tab === "body" && (
                <Segmented
                  label="Body view"
                  value={bodyView}
                  options={[
                    { value: "text", label: "Text" },
                    { value: "json", label: "JSON" },
                  ]}
                  onChange={setBodyView}
                />
              )}
              {tab === "code" && (
                <Segmented
                  label="Code language"
                  value={codeLang}
                  options={[
                    { value: "curl", label: "cURL" },
                    { value: "python", label: "Python" },
                    { value: "js", label: "JavaScript" },
                  ]}
                  onChange={setCodeLang}
                />
              )}
              <CopyButton value={tabText()} label="Copy" />
            </div>
          </div>

          <div className="m-3 mt-2 min-h-72 flex-1 overflow-auto rounded-panel border border-hairline bg-inset p-3 md:max-h-[calc(100dvh-20rem)]">
            {tab === "body" && <BodyView result={result} view={bodyView} />}
            {tab === "headers" &&
              (result?.headers.length ? (
                <div className="space-y-2">
                  <div className="relative max-w-xs">
                    <Search
                      aria-hidden
                      className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-ink-faint"
                    />
                    <Input
                      type="search"
                      aria-label="Filter response headers"
                      placeholder="Filter headers…"
                      value={headerQuery}
                      onChange={(e) => setHeaderQuery(e.target.value)}
                      className="h-8 bg-raised pl-8 text-xs"
                    />
                  </div>
                  {visibleHeaders.length === 0 ? (
                    <p className="py-4 text-center text-sm text-ink-muted">
                      Nothing matches “{headerQuery.trim()}”.
                    </p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full text-left font-mono text-caption">
                        <thead>
                          <tr className="border-b border-hairline">
                            <SortableTh
                              id="header"
                              header="Header"
                              sort={headerSort}
                              onSort={(id) => setHeaderSort((prev) => toggleSort(prev, id))}
                              className="h-8 px-0 py-1.5 pr-3 font-sans text-caption"
                            />
                            <SortableTh
                              id="value"
                              header="Value"
                              sort={headerSort}
                              onSort={(id) => setHeaderSort((prev) => toggleSort(prev, id))}
                              className="h-8 px-0 py-1.5 font-sans text-caption"
                            />
                          </tr>
                        </thead>
                        <tbody>
                          {visibleHeaders.map(([k, v]) => (
                            <tr
                              key={k}
                              className={cn(
                                "border-b border-hairline align-top",
                                GATEWAY_HEADERS[k] && "text-accent-fg",
                              )}
                            >
                              <td
                                className="whitespace-nowrap py-1 pr-3 text-ink-muted"
                                title={GATEWAY_HEADERS[k]}
                              >
                                {k}
                              </td>
                              <td className="break-all py-1 text-ink">{v}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              ) : (
                <p className="text-sm text-ink-muted">
                  Send a request to see the response headers.
                </p>
              ))}
            {tab === "stream" &&
              (result?.streamed ? (
                <ol className="readout space-y-0.5 text-caption">
                  {result.events.map((e, i) => (
                    // biome-ignore lint/suspicious/noArrayIndexKey: stream events are append-only and never reorder
                    <li key={`${i}-${e.ms}`} className="flex gap-3">
                      <span className="w-16 shrink-0 text-right text-ink-muted">
                        +{Math.round(e.ms)}ms
                      </span>
                      <span className="min-w-0 break-all text-ink">
                        {e.line.length > 600 ? `${e.line.slice(0, 600)}…` : e.line}
                      </span>
                    </li>
                  ))}
                </ol>
              ) : (
                <p className="text-sm text-ink-muted">
                  Streamed events appear here, each with the time since the request was sent. Turn
                  on Streaming to use this tab.
                </p>
              ))}
            {tab === "code" && (
              <>
                <pre className="whitespace-pre font-mono text-caption text-ink">{codeText}</pre>
                <p className="mt-3 text-caption text-ink-muted">
                  Built from the form as it is now. The key is a placeholder: set{" "}
                  <code className="readout">LLM_GATEWAY_KEY</code> or paste your own.
                </p>
              </>
            )}
          </div>
        </Panel>
      </div>
    </Page>
  );
}

/** The request fields of a history entry, without its bookkeeping. */
function formFromEntry(h: HistoryEntry): ApiForm {
  return {
    mode: h.mode,
    provider: h.provider,
    backend: h.backend,
    endpoint: h.endpoint,
    method: h.method,
    model: h.model,
    message: h.message,
    stream: h.stream,
    customBody: h.customBody,
  };
}

function safeBody(form: ApiForm): unknown {
  try {
    return effectiveBody(form);
  } catch {
    return null;
  }
}

function Timing({ label, value }: { label: string; value: string | number }) {
  return (
    <div className="bg-raised px-2 py-2">
      <dt className="sign truncate text-ink-muted">{label}</dt>
      <dd className="readout mt-0.5 truncate text-sm font-bold text-ink">
        {typeof value === "number" ? fmtNumber(value) : value}
      </dd>
    </div>
  );
}

function BodyView({ result, view }: { result: ApiResult | null; view: "text" | "json" }) {
  if (!result)
    return <p className="text-sm text-ink-muted">Send a request to see the response here.</p>;
  if (view === "json") {
    if (result.json == null)
      return <p className="text-sm text-ink-muted">This reply has no JSON body.</p>;
    const text = JSON.stringify(result.json, null, 2);
    return (
      <pre className="readout whitespace-pre-wrap break-words text-xs text-ink">
        {jsonTokens(text).map((t, i) => (
          <span
            // Token order never changes for a given text, so the index is a stable key.
            // biome-ignore lint/suspicious/noArrayIndexKey: static token list
            key={i}
            className={cn(
              t.kind === "key" && "text-accent-fg",
              t.kind === "str" && "text-ok",
              t.kind === "num" && "text-warn",
              t.kind === "lit" && "text-down",
            )}
          >
            {t.text}
          </span>
        ))}
      </pre>
    );
  }
  if (result.phase === "error" && result.status !== null && !result.streamed) {
    return (
      <p className="whitespace-pre-wrap break-words font-mono text-sm text-down">{result.text}</p>
    );
  }
  if (result.phase === "error" && result.status === null) {
    return (
      <p className="whitespace-pre-wrap break-words font-mono text-sm text-down">
        {result.text || result.error}
      </p>
    );
  }
  return (
    <pre className="whitespace-pre-wrap break-words font-mono text-sm text-ink">
      {result.text || (result.phase === "connecting" ? "" : "The reply has no text.")}
    </pre>
  );
}
