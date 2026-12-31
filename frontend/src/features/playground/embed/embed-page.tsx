/* biome-ignore-all lint/style/noNonNullAssertion: typed-array and index reads are bounded by the loop counters and sizes of the same function */
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getRouteApi } from "@tanstack/react-router";
import { Download, Eraser, Plus, RefreshCw, Search, SlidersHorizontal, Upload } from "lucide-react";
import { type PointerEvent, type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm";
import { Page, PageHeader } from "@/components/ui/page";
import { Segmented } from "@/components/ui/segmented";
import { type Health, StatusBadge } from "@/components/ui/status";
import { Tabs } from "@/components/ui/tabs";
import { cn } from "@/lib/cn";
import { usePlaygroundApiKey } from "@/lib/playground-key";
import { GatewayError, gatewayFetch, modelsOfType, serversQuery } from "../api";
import { PlaygroundKeyShare } from "../playground-key-share";
import type { WorkerIn, WorkerOut } from "./embed.worker";
import {
  baseScale,
  drawHeatmap,
  drawMap,
  type HeatGeometry,
  hitTest,
  INITIAL_VIEW,
  type MapScene,
  readTheme,
  type ScreenMap,
  toWorld,
  type View,
} from "./embed-draw";
import {
  barFrac,
  closerBy,
  computeEdges,
  DEFAULT_SETTINGS,
  demoEmbed,
  describeLayout,
  type Edge,
  EMBED_BATCH,
  effectiveNeighbors,
  effectivePerplexity,
  formatScore,
  heatOrder,
  higherIsCloser,
  type Item,
  itemsFromFile,
  type Layout,
  METHOD_NOTES,
  metricLabel,
  NEUTRAL,
  neighborsOf,
  PALETTE,
  type Point,
  parseInput,
  parseMathQuery,
  SAMPLES,
  type Settings,
  scoreAt,
} from "./embed-logic";
import { type Metric, normalize } from "./embed-math";
import {
  cacheClear,
  cacheGetMany,
  cachePutMany,
  loadSession,
  type StoredPoint,
  type StoredSession,
  sanitizeSettings,
  saveSession,
} from "./embed-storage";

export type EmbedView = "map" | "matrix" | "search";
const route = getRouteApi("/_admin/playground/embed");

// ---------------------------------------------------------------------------
// Requests to the gateway
// ---------------------------------------------------------------------------

const connKey = (s: Settings) =>
  s.provider === "demo" ? "demo" : `${s.provider}|${s.model.trim()}`;
const modelLabel = (s: Settings) =>
  s.provider === "demo" ? "Demo vectors" : s.model.trim() || "no model";

/** Vectors already fetched in this browser, by connection and text. */
const memCache = new Map<string, Float32Array>();

async function postEmbed(path: string, body: unknown, apiKey: string): Promise<unknown> {
  const res = await gatewayFetch(path, { body, apiKey });
  if (!res.ok) {
    const raw = await res.text().catch(() => "");
    let msg = raw;
    try {
      const j = JSON.parse(raw) as Record<string, unknown>;
      const err = j.error as { message?: unknown } | undefined;
      const detail = j.detail ?? err?.message ?? err ?? j.message;
      msg = typeof detail === "string" ? detail : JSON.stringify(detail ?? raw);
    } catch {
      /* not JSON */
    }
    const hint =
      res.status === 401
        ? " Sign in again, or add an API key."
        : res.status === 403
          ? " This key's project may not have access to this server or endpoint."
          : res.status === 404
            ? " Check the provider and model name."
            : "";
    throw new GatewayError(
      res.status,
      `Gateway answered ${res.status}: ${msg.slice(0, 220) || res.statusText}.${hint}`,
    );
  }
  return res.json();
}

async function apiEmbed(s: Settings, texts: string[], apiKey: string): Promise<Float32Array[]> {
  const model = s.model.trim();
  if (!model) throw new Error("Enter a model name first, or switch Provider to Demo.");
  if (s.provider === "ollama") {
    try {
      const j = (await postEmbed(
        "/provider/ollama/api/embed",
        { model, input: texts },
        apiKey,
      )) as { embeddings?: number[][] };
      if (Array.isArray(j.embeddings) && j.embeddings.length === texts.length)
        return j.embeddings.map((v) => Float32Array.from(v));
    } catch (err) {
      if (!(err instanceof GatewayError && [400, 404, 405].includes(err.status))) throw err;
    }
    const out: Float32Array[] = [];
    for (const t of texts) {
      const j = (await postEmbed(
        "/provider/ollama/api/embeddings",
        { model, prompt: t },
        apiKey,
      )) as { embedding: number[] };
      out.push(Float32Array.from(j.embedding));
    }
    return out;
  }
  const j = (await postEmbed(
    `/provider/${s.provider}/v1/embeddings`,
    { model, input: texts, encoding_format: "float" },
    apiKey,
  )) as {
    data?: { index?: number; embedding: number[] }[];
  };
  const data = [...(j.data ?? [])].sort((a, b) => (a.index ?? 0) - (b.index ?? 0));
  if (data.length !== texts.length)
    throw new Error(`Asked for ${texts.length} embeddings and received ${data.length}.`);
  return data.map((d) => Float32Array.from(d.embedding));
}

/** Raw vectors aligned with `texts`, from the cache where possible. */
async function embedTexts(
  s: Settings,
  apiKey: string,
  texts: string[],
  onProgress?: (done: number, total: number) => void,
): Promise<{ vecs: Float32Array[]; cached: number }> {
  const key = connKey(s);
  const keys = texts.map((t) => `${key}␟${t}`);
  const out: (Float32Array | undefined)[] = new Array(texts.length);
  const stored = await cacheGetMany(keys);
  const miss: number[] = [];
  texts.forEach((_, i) => {
    const c = memCache.get(keys[i]!) ?? stored[i];
    if (c) out[i] = c;
    else miss.push(i);
  });
  let done = texts.length - miss.length;
  onProgress?.(done, texts.length);
  for (let start = 0; start < miss.length; start += EMBED_BATCH) {
    const idx = miss.slice(start, start + EMBED_BATCH);
    const batch = idx.map((i) => texts[i]!);
    const vecs = s.provider === "demo" ? batch.map(demoEmbed) : await apiEmbed(s, batch, apiKey);
    const puts: [string, Float32Array][] = [];
    idx.forEach((i, k) => {
      out[i] = vecs[k]!;
      memCache.set(keys[i]!, vecs[k]!);
      puts.push([keys[i]!, vecs[k]!]);
    });
    void cachePutMany(puts);
    done += idx.length;
    onProgress?.(done, texts.length);
  }
  return { vecs: out as Float32Array[], cached: texts.length - miss.length };
}

function download(name: string, blob: Blob) {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

interface SearchRow {
  p: Point;
  s: number;
}

interface Snapshot {
  settings: Settings;
  points: Point[];
  layout: Layout | null;
  edges: Edge[];
  edgeRange: { min: number; max: number };
  pinned: number | null;
  pinnedNeighbors: { id: number; s: number }[];
  highlight: Set<number> | null;
  colorOf: (p: Point) => string;
  labelOf: (layoutIndex: number) => string;
  alive: Set<number>;
  view: EmbedView;
}

// ---------------------------------------------------------------------------
// Page
// ---------------------------------------------------------------------------

export function EmbedPage() {
  const { view } = route.useSearch();
  const navigate = route.useNavigate();
  const setView = (next: EmbedView) => navigate({ search: { view: next }, replace: true });
  const confirm = useConfirm();
  const queryClient = useQueryClient();
  const servers = useQuery(serversQuery);

  const [settings, setSettingsState] = useState<Settings>(DEFAULT_SETTINGS);
  const { apiKey, setApiKey, shared: keyShared, setPlaygroundKeySharing } = usePlaygroundApiKey();
  const [points, setPointsState] = useState<Point[]>([]);
  const [layout, setLayout] = useState<Layout | null>(null);
  const [layoutInfo, setLayoutInfo] = useState("");
  const [status, setStatus] = useState<{ kind: Health; text: string }>({
    kind: "ok",
    text: "Ready",
  });
  const [progress, setProgress] = useState(0);
  const [busy, setBusy] = useState(false);
  const [dimsState, setDimsState] = useState(0);
  const [modelKeyState, setModelKeyState] = useState<string | null>(null);
  const [modelNameState, setModelNameState] = useState("");
  const [pinned, setPinnedState] = useState<number | null>(null);
  const [highlight, setHighlight] = useState<Set<number> | null>(null);
  const [searchRows, setSearchRows] = useState<{
    query: string;
    rows: SearchRow[];
    lo: number;
    hi: number;
  } | null>(null);
  const [filter, setFilter] = useState("");
  const [composer, setComposer] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [searchMode, setSearchMode] = useState<"meaning" | "math">("meaning");
  const [topN, setTopN] = useState(10);
  const [tipId, setTipId] = useState<number | null>(null);
  const [heatReadout, setHeatReadout] = useState("Hover a cell to see the score");
  const [sideOpen, setSideOpen] = useState(false);

  // Refs hold what the event handlers, the layout worker and the animation loop read.
  const settingsRef = useRef(settings);
  const pointsRef = useRef<Point[]>([]);
  const metaRef = useRef({
    dims: 0,
    modelKey: null as string | null,
    modelName: "",
    nextId: 1,
    nextColor: 0,
  });
  const busyRef = useRef(false);
  const workerRef = useRef<Worker | null>(null);
  const jobRef = useRef(0);
  const pendingIdsRef = useRef<number[]>([]);
  const layoutVersionRef = useRef(0);
  const layoutTimerRef = useRef<number>(0);
  const progressTimerRef = useRef<number>(0);
  const saveTimerRef = useRef<number>(0);
  const rafRef = useRef(0);
  const positionsRef = useRef(
    new Map<
      number,
      { x: number; y: number; fx: number; fy: number; tx: number; ty: number; t0: number }
    >(),
  );
  const viewRef = useRef<View>({ ...INITIAL_VIEW });
  const hoverRef = useRef<number | null>(null);
  const dragRef = useRef<{ x: number; y: number; vx: number; vy: number; moved: boolean } | null>(
    null,
  );
  const screenRef = useRef<ScreenMap>(new Map());
  const sizeRef = useRef({ W: 0, H: 0, dpr: 1 });
  const heatGeomRef = useRef<HeatGeometry | null>(null);
  const latestRef = useRef<Snapshot | null>(null);
  const mapCanvasRef = useRef<HTMLCanvasElement>(null);
  const mapWrapRef = useRef<HTMLDivElement>(null);
  const tipRef = useRef<HTMLDivElement>(null);
  const heatCanvasRef = useRef<HTMLCanvasElement>(null);
  const heatWrapRef = useRef<HTMLDivElement>(null);
  const heatPaintRef = useRef<() => void>(() => {});
  const importRef = useRef<HTMLInputElement>(null);
  const uploadRef = useRef<HTMLInputElement>(null);

  const setSettingsRaw = (next: Settings) => {
    settingsRef.current = next;
    setSettingsState(next);
  };

  const commitPoints = (next: Point[]) => {
    pointsRef.current = next;
    setPointsState(next);
    scheduleLayout();
    scheduleSave();
    requestDraw();
  };

  const setMeta = (
    patch: Partial<{ dims: number; modelKey: string | null; modelName: string }>,
  ) => {
    metaRef.current = { ...metaRef.current, ...patch };
    if (patch.dims !== undefined) setDimsState(patch.dims);
    if (patch.modelKey !== undefined) setModelKeyState(patch.modelKey);
    if (patch.modelName !== undefined) setModelNameState(patch.modelName);
  };

  // ── Storage ──────────────────────────────────────────────────────────────
  const scheduleSave = () => {
    window.clearTimeout(saveTimerRef.current);
    saveTimerRef.current = window.setTimeout(() => {
      const meta = metaRef.current;
      const session: StoredSession = {
        settings: { ...settingsRef.current },
        modelKey: meta.modelKey,
        modelName: meta.modelName,
        dims: meta.dims,
        nextColor: meta.nextColor,
        points: pointsRef.current.map<StoredPoint>((p) => ({
          id: p.id,
          text: p.text,
          label: p.label,
          color: p.color,
          raw: p.raw,
        })),
      };
      void saveSession(session);
    }, 400);
  };

  // ── Layout worker ────────────────────────────────────────────────────────
  const requestDraw = () => {
    if (!rafRef.current) rafRef.current = requestAnimationFrame(frame);
  };

  const scheduleLayout = (delay = 120) => {
    window.clearTimeout(layoutTimerRef.current);
    layoutTimerRef.current = window.setTimeout(runLayout, delay);
  };

  const setProgressBar = (f: number) => {
    setProgress(Math.max(0, Math.min(1, f)));
    window.clearTimeout(progressTimerRef.current);
    if (f >= 1) progressTimerRef.current = window.setTimeout(() => setProgress(0), 400);
  };

  const applyCoords = (coords: Float32Array, final: boolean) => {
    const ids = pendingIdsRef.current;
    const n = ids.length;
    let minX = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    for (let i = 0; i < n; i++) {
      const x = coords[2 * i]!;
      const y = coords[2 * i + 1]!;
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
    const cx = (minX + maxX) / 2;
    const cy = (minY + maxY) / 2;
    const ext = Math.max(maxX - minX, maxY - minY) / 2 || 1;
    const now = performance.now();
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const alive = new Set(pointsRef.current.map((p) => p.id));
    const pos = positionsRef.current;
    for (let i = 0; i < n; i++) {
      const id = ids[i]!;
      if (!alive.has(id)) continue;
      const tx = (coords[2 * i]! - cx) / ext;
      const ty = (coords[2 * i + 1]! - cy) / ext;
      const p = pos.get(id);
      if (!p) {
        pos.set(id, { x: tx, y: ty, fx: tx, fy: ty, tx, ty, t0: 0 });
        continue;
      }
      if (final && !reduce) {
        p.fx = p.x;
        p.fy = p.y;
        p.tx = tx;
        p.ty = ty;
        p.t0 = now;
      } else {
        p.x = tx;
        p.tx = tx;
        p.y = ty;
        p.ty = ty;
        p.t0 = 0;
      }
    }
    requestDraw();
  };

  const onWorkerMessage = (m: WorkerOut) => {
    if (m.jobId !== jobRef.current) return;
    if (m.type === "sim") {
      const ids = pendingIdsRef.current;
      layoutVersionRef.current++;
      setLayout({
        ids,
        index: new Map(ids.map((id, i) => [id, i])),
        sim: m.sim,
        m: null,
        metric: null,
        clusters: null,
        version: layoutVersionRef.current,
      });
    } else if (m.type === "metric") {
      layoutVersionRef.current++;
      const version = layoutVersionRef.current;
      setLayout((prev) => (prev ? { ...prev, m: m.m, metric: m.metric, version } : prev));
    } else if (m.type === "clusters") {
      layoutVersionRef.current++;
      const version = layoutVersionRef.current;
      setLayout((prev) => (prev ? { ...prev, clusters: m.labels, version } : prev));
    } else if (m.type === "progress") {
      applyCoords(m.coords, false);
      setProgressBar(m.frac);
    } else if (m.type === "done") {
      applyCoords(m.coords, true);
      setProgressBar(1);
      const s = settingsRef.current;
      setLayoutInfo(
        describeLayout(m.info, pendingIdsRef.current.length, s.perplexity, s.nNeighbors),
      );
      setStatus({ kind: "ok", text: "Ready" });
    } else if (m.type === "error") {
      setStatus({ kind: "down", text: "Layout failed" });
      setProgressBar(1);
      toast.error(`Layout failed: ${m.message}`);
    }
  };

  const runLayout = () => {
    workerRef.current?.terminate();
    workerRef.current = null;
    const pts = pointsRef.current;
    const n = pts.length;
    if (!n) {
      setLayout(null);
      setLayoutInfo("");
      requestDraw();
      return;
    }
    const d = pts[0]!.raw.length;
    const unit = new Float32Array(n * d);
    const raw = new Float32Array(n * d);
    pts.forEach((p, i) => {
      unit.set(p.vec, i * d);
      raw.set(p.raw, i * d);
    });
    pendingIdsRef.current = pts.map((p) => p.id);
    const id = ++jobRef.current;
    const s = settingsRef.current;
    let worker: Worker;
    try {
      worker = new Worker(new URL("./embed.worker.ts", import.meta.url), { type: "module" });
    } catch (err) {
      toast.error(
        `This browser blocked the background worker, so the layout cannot run: ${(err as Error).message}`,
      );
      return;
    }
    worker.onmessage = (e: MessageEvent<WorkerOut>) => onWorkerMessage(e.data);
    worker.onerror = (e) => {
      setStatus({ kind: "down", text: "Layout failed" });
      toast.error(`Layout failed: ${e.message || "unknown error"}`);
    };
    workerRef.current = worker;
    setStatus({ kind: "warn", text: "Arranging points…" });
    setProgressBar(0.03);
    const msg: WorkerIn = {
      type: "layout",
      jobId: id,
      n,
      d,
      unit,
      raw,
      metric: s.metric,
      method: s.method,
      perplexity: effectivePerplexity(s.perplexity, n),
      nNeighbors: effectiveNeighbors(s.nNeighbors, n),
      iters: n <= 200 ? 1000 : n <= 1000 ? 750 : 500,
      clusterK: s.clusterK,
    };
    worker.postMessage(msg, [unit.buffer, raw.buffer]);
  };

  const requestMetric = () => {
    if (workerRef.current && latestRef.current?.layout) {
      const msg: WorkerIn = {
        type: "metric",
        jobId: jobRef.current,
        metric: settingsRef.current.metric,
      };
      workerRef.current.postMessage(msg);
    } else scheduleLayout(0);
  };

  const requestClusters = () => {
    if (workerRef.current && latestRef.current?.layout) {
      const msg: WorkerIn = {
        type: "cluster",
        jobId: jobRef.current,
        k: settingsRef.current.clusterK,
      };
      workerRef.current.postMessage(msg);
    }
  };

  // ── Map painting ─────────────────────────────────────────────────────────
  const paintMap = () => {
    const canvas = mapCanvasRef.current;
    const snap = latestRef.current;
    if (!canvas || !snap) return;
    const c = canvas.getContext("2d");
    if (!c) return;
    const { W, H, dpr } = sizeRef.current;
    if (!W || !H) return;
    const pos = new Map<number, { x: number; y: number }>();
    for (const [id, p] of positionsRef.current) pos.set(id, p);
    const s = snap.settings;
    const scene: MapScene = {
      W,
      H,
      dpr,
      view: viewRef.current,
      theme: readTheme(),
      points: snap.points,
      positions: pos,
      layout: snap.layout,
      edges: snap.edges,
      edgeRange: snap.edgeRange,
      metric: s.metric,
      pinned: snap.pinned,
      pinnedNeighbors: snap.pinnedNeighbors.slice(0, 5),
      hover: hoverRef.current,
      highlight: snap.highlight,
      colorOf: snap.colorOf,
      pointSize: s.pointSize,
      labelMode: s.labelMode,
      edgeScores: s.edgeScores,
    };
    screenRef.current = drawMap(c, scene);
  };

  function frame(now: number) {
    rafRef.current = 0;
    let animating = false;
    for (const p of positionsRef.current.values()) {
      if (!p.t0) continue;
      const t = Math.min(1, (now - p.t0) / 450);
      const e = 1 - (1 - t) ** 3;
      p.x = p.fx + (p.tx - p.fx) * e;
      p.y = p.fy + (p.ty - p.fy) * e;
      if (t >= 1) p.t0 = 0;
      else animating = true;
    }
    if (latestRef.current?.view === "map") paintMap();
    if (animating) requestDraw();
  }

  const paintHeatmap = () => {
    const canvas = heatCanvasRef.current;
    const snap = latestRef.current;
    const wrap = heatWrapRef.current;
    if (!canvas || !snap || !wrap) return;
    const c = canvas.getContext("2d");
    if (!c) return;
    const r = wrap.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(r.width * dpr));
    canvas.height = Math.max(1, Math.round(r.height * dpr));
    const pointMap = new Map(snap.points.map((p) => [p.id, p]));
    const L = snap.layout;
    const order = L ? heatOrder(L, pointMap, snap.settings.hmOrder) : [];
    const labelOf = (i: number) => {
      const p = L ? pointMap.get(L.ids[i]!) : undefined;
      return p ? (p.text.length > 22 ? `${p.text.slice(0, 21)}…` : p.text) : "";
    };
    heatGeomRef.current = drawHeatmap(
      c,
      {
        W: r.width,
        H: r.height,
        dpr,
        layout: L,
        order,
        metric: snap.settings.metric,
        theme: readTheme(),
        labelOf,
      },
      (_i, score) =>
        snap.settings.metric === "dot" && Math.abs(score) >= 10
          ? score.toFixed(0)
          : score.toFixed(2),
    );
    if (!heatGeomRef.current) setHeatReadout("Hover a cell to see the score");
  };

  // ── Derived data ─────────────────────────────────────────────────────────
  const alive = useMemo(() => new Set(points.map((p) => p.id)), [points]);
  const labelColors = useMemo(() => {
    const m = new Map<string, number>();
    for (const p of points) if (p.label && !m.has(p.label)) m.set(p.label, m.size);
    return m;
  }, [points]);
  const byId = useMemo(() => new Map(points.map((p) => [p.id, p])), [points]);

  const colorOf = useMemo(
    () => (p: Point) => {
      if (settings.colorBy === "label")
        return p.label
          ? (PALETTE[(labelColors.get(p.label) ?? 0) % PALETTE.length] ?? NEUTRAL)
          : NEUTRAL;
      if (settings.colorBy === "cluster") {
        const i = layout?.index.get(p.id);
        return layout?.clusters && i !== undefined
          ? (PALETTE[layout.clusters[i]! % PALETTE.length] ?? NEUTRAL)
          : NEUTRAL;
      }
      return PALETTE[p.color % PALETTE.length] ?? NEUTRAL;
    },
    [settings.colorBy, labelColors, layout],
  );

  const edgeInfo = useMemo(() => computeEdges(layout, alive, settings), [layout, alive, settings]);

  const pinnedNeighbors = useMemo(
    () => (pinned !== null ? neighborsOf(layout, pinned, 10, settings.metric, alive) : []),
    [pinned, layout, settings.metric, alive],
  );

  const labelOf = useMemo(
    () => (i: number) => {
      const id = layout?.ids[i];
      return id !== undefined ? (byId.get(id)?.text ?? "") : "";
    },
    [layout, byId],
  );

  // Snapshot for the drawing code and the handlers. Updated after each commit.
  useEffect(() => {
    latestRef.current = {
      settings,
      points,
      layout,
      edges: edgeInfo.edges,
      edgeRange: { min: edgeInfo.min, max: edgeInfo.max },
      pinned,
      pinnedNeighbors,
      highlight,
      colorOf,
      labelOf: (i: number) => labelOf(i),
      alive,
      view,
    };
    requestDraw();
  });

  // Matrix repaints only when its inputs change, not on every hover.
  useEffect(() => {
    heatPaintRef.current = paintHeatmap;
  });
  // biome-ignore lint/correctness/useExhaustiveDependencies: paintHeatmap reads the snapshot written by the effect above
  useEffect(() => {
    if (view === "matrix") paintHeatmap();
    // paintHeatmap reads the snapshot written by the effect above.
  }, [view, layout, points, settings.metric, settings.hmOrder]);

  // Theme switches repaint the canvases.
  // biome-ignore lint/correctness/useExhaustiveDependencies: refs and stable draw helpers only
  useEffect(() => {
    const observer = new MutationObserver(() => {
      requestDraw();
      heatPaintRef.current();
    });
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    return () => observer.disconnect();
  }, []);

  // Map canvas sizing.
  // biome-ignore lint/correctness/useExhaustiveDependencies: refs and stable draw helpers only
  useEffect(() => {
    const wrap = mapWrapRef.current;
    if (!wrap) return;
    const ro = new ResizeObserver(() => {
      const r = wrap.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      sizeRef.current = { W: r.width, H: r.height, dpr };
      const canvas = mapCanvasRef.current;
      if (canvas) {
        canvas.width = Math.max(1, Math.round(r.width * dpr));
        canvas.height = Math.max(1, Math.round(r.height * dpr));
      }
      requestDraw();
    });
    ro.observe(wrap);
    return () => ro.disconnect();
  }, []);

  useEffect(() => {
    const wrap = heatWrapRef.current;
    if (!wrap) return;
    const ro = new ResizeObserver(() => heatPaintRef.current());
    ro.observe(wrap);
    return () => ro.disconnect();
  }, []);

  // Wheel zoom must be non-passive to stop the page scrolling.
  // biome-ignore lint/correctness/useExhaustiveDependencies: refs and stable draw helpers only
  useEffect(() => {
    const canvas = mapCanvasRef.current;
    if (!canvas) return;
    const onWheel = (e: globalThis.WheelEvent) => {
      e.preventDefault();
      const r = canvas.getBoundingClientRect();
      const mx = e.clientX - r.left;
      const my = e.clientY - r.top;
      const { W, H } = sizeRef.current;
      const v = viewRef.current;
      const [wx, wy] = toWorld(mx, my, W, H, v);
      const s = Math.max(0.25, Math.min(80, v.s * Math.exp(-e.deltaY * 0.0015)));
      const b = baseScale(W, H) * s;
      viewRef.current = { s, x: mx - W / 2 - wx * b, y: my - H / 2 + wy * b };
      setTipId(null);
      requestDraw();
    };
    canvas.addEventListener("wheel", onWheel, { passive: false });
    return () => canvas.removeEventListener("wheel", onWheel);
  }, []);

  // ── Map interaction ──────────────────────────────────────────────────────
  const localXY = (e: PointerEvent<HTMLCanvasElement> | globalThis.PointerEvent) => {
    const r = (e.currentTarget as HTMLCanvasElement).getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top] as const;
  };

  const pin = (id: number | null) => {
    setPinnedState(id);
    requestDraw();
  };

  const centerOn = (id: number) => {
    const q = positionsRef.current.get(id);
    if (!q) return;
    const { W, H } = sizeRef.current;
    const v = viewRef.current;
    const s = Math.max(1, v.s);
    const b = baseScale(W, H) * s;
    viewRef.current = { s, x: -q.x * b, y: q.y * b };
    requestDraw();
  };

  const fitView = () => {
    viewRef.current = { ...INITIAL_VIEW };
    requestDraw();
  };

  const onMapDown = (e: PointerEvent<HTMLCanvasElement>) => {
    e.currentTarget.setPointerCapture(e.pointerId);
    dragRef.current = {
      x: e.clientX,
      y: e.clientY,
      vx: viewRef.current.x,
      vy: viewRef.current.y,
      moved: false,
    };
  };

  const onMapMove = (e: PointerEvent<HTMLCanvasElement>) => {
    const [mx, my] = localXY(e);
    const drag = dragRef.current;
    if (drag) {
      const dx = e.clientX - drag.x;
      const dy = e.clientY - drag.y;
      if (!drag.moved && Math.hypot(dx, dy) > 4) {
        drag.moved = true;
        setTipId(null);
      }
      if (drag.moved) {
        viewRef.current = { ...viewRef.current, x: drag.vx + dx, y: drag.vy + dy };
        requestDraw();
        return;
      }
    }
    const h = hitTest(screenRef.current, mx, my, settingsRef.current.pointSize);
    if (h !== hoverRef.current) {
      hoverRef.current = h;
      setTipId(h);
      requestDraw();
    }
    e.currentTarget.classList.toggle("is-over", h !== null);
    const tip = tipRef.current;
    if (tip && h !== null) {
      const w = tip.offsetWidth;
      const ht = tip.offsetHeight;
      const { W, H } = sizeRef.current;
      let x = mx + 16;
      let y = my + 14;
      if (x + w > W - 8) x = mx - w - 16;
      if (y + ht > H - 8) y = Math.max(8, H - ht - 8);
      tip.style.left = `${Math.max(8, x)}px`;
      tip.style.top = `${y}px`;
    }
  };

  const onMapUp = (e: PointerEvent<HTMLCanvasElement>) => {
    const drag = dragRef.current;
    if (drag && !drag.moved) {
      const [mx, my] = localXY(e);
      const h = hitTest(screenRef.current, mx, my, settingsRef.current.pointSize);
      if (h !== null) pin(h);
      else if (pinned !== null) pin(null);
      else if (highlight) {
        setHighlight(null);
      }
    }
    dragRef.current = null;
  };

  const onMapLeave = () => {
    if (dragRef.current) return;
    hoverRef.current = null;
    setTipId(null);
    requestDraw();
  };

  // ── Embedding actions ────────────────────────────────────────────────────
  const setSetting = <K extends keyof Settings>(k: K, v: Settings[K]) => {
    const next = { ...settingsRef.current, [k]: v };
    setSettingsRaw(next);
    applySettingEffect(k);
    scheduleSave();
  };

  /** For sliders: store the value now, apply the effect when the drag ends. */
  const setSettingQuiet = <K extends keyof Settings>(k: K, v: Settings[K]) => {
    setSettingsRaw({ ...settingsRef.current, [k]: v });
  };

  function applySettingEffect(k: keyof Settings) {
    switch (k) {
      case "method":
      case "perplexity":
      case "nNeighbors":
        if (pointsRef.current.length) scheduleLayout(0);
        break;
      case "metric":
        requestMetric();
        break;
      case "colorBy":
        if (
          settingsRef.current.colorBy === "cluster" &&
          latestRef.current?.layout &&
          !latestRef.current.layout.clusters
        )
          requestClusters();
        requestDraw();
        break;
      case "clusterK":
        requestClusters();
        break;
      default:
        requestDraw();
    }
  }

  const connectionKeyChanged = (s: Settings) =>
    pointsRef.current.length > 0 &&
    metaRef.current.modelKey !== null &&
    metaRef.current.modelKey !== connKey(s);

  const addItems = async (items: Item[]): Promise<boolean> => {
    if (busyRef.current) return false;
    const have = new Set(pointsRef.current.map((p) => p.text));
    const seen = new Set<string>();
    const fresh: Item[] = [];
    for (const it of items) {
      if (have.has(it.text) || seen.has(it.text)) continue;
      seen.add(it.text);
      fresh.push(it);
    }
    const skipped = items.length - fresh.length;
    if (!fresh.length) {
      toast.warning(skipped ? "Those points are already on the map." : "Type some text to embed.");
      return false;
    }
    const s = settingsRef.current;
    if (connectionKeyChanged(s)) {
      toast.error(
        `Your points were embedded with ${metaRef.current.modelName}. Re-embed all points with the current model, or switch back, before adding more.`,
      );
      return false;
    }
    busyRef.current = true;
    setBusy(true);
    try {
      const { vecs, cached } = await embedTexts(
        s,
        apiKey,
        fresh.map((f) => f.text),
        (d, t) => setStatus({ kind: "warn", text: `Embedding ${d} of ${t}…` }),
      );
      const dim = vecs[0]!.length;
      const current = pointsRef.current;
      if (metaRef.current.dims && current.length && dim !== metaRef.current.dims) {
        throw new Error(
          `The model returned ${dim} dimensions, but your points have ${metaRef.current.dims}. Re-embed all points or clear the map.`,
        );
      }
      const added: Point[] = fresh.map((f, i) => ({
        id: metaRef.current.nextId++,
        text: f.text,
        label: f.label,
        color: metaRef.current.nextColor++,
        raw: vecs[i]!,
        vec: normalize(vecs[i]!),
      }));
      setMeta({ dims: dim, modelKey: connKey(s), modelName: modelLabel(s) });
      if (fresh.some((f) => f.label) && s.colorBy === "point") setSetting("colorBy", "label");
      commitPoints([...current, ...added]);
      setStatus({ kind: "ok", text: "Ready" });
      const bits: string[] = [];
      if (cached) bits.push(`${cached} from cache`);
      if (skipped) bits.push(`skipped ${skipped} already on the map`);
      toast.success(`Added ${fresh.length}${bits.length ? ` (${bits.join(", ")})` : ""}.`);
      return true;
    } catch (err) {
      setStatus({ kind: "down", text: "Embedding failed" });
      toast.error((err as Error).message);
      return false;
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  const embedComposer = async () => {
    if (await addItems(parseInput(composer, settingsRef.current.splitLines))) setComposer("");
  };

  const reembedAll = async () => {
    const pts = pointsRef.current;
    if (!pts.length) {
      toast.warning("There are no points to re-embed.");
      return;
    }
    if (busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    try {
      const s = settingsRef.current;
      const { vecs } = await embedTexts(
        s,
        apiKey,
        pts.map((p) => p.text),
        (d, t) => setStatus({ kind: "warn", text: `Re-embedding ${d} of ${t}…` }),
      );
      const next = pts.map((p, i) => ({ ...p, raw: vecs[i]!, vec: normalize(vecs[i]!) }));
      setMeta({ dims: vecs[0]!.length, modelKey: connKey(s), modelName: modelLabel(s) });
      commitPoints(next);
      setStatus({ kind: "ok", text: "Ready" });
      toast.success(`Re-embedded ${next.length} points with ${modelLabel(s)}.`);
    } catch (err) {
      setStatus({ kind: "down", text: "Embedding failed" });
      toast.error((err as Error).message);
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  };

  const removePoint = (id: number) => {
    const next = pointsRef.current.filter((p) => p.id !== id);
    positionsRef.current.delete(id);
    if (pinned === id) setPinnedState(null);
    setHighlight((h) => {
      if (!h) return h;
      const copy = new Set(h);
      copy.delete(id);
      return copy;
    });
    if (!next.length) setMeta({ dims: 0, modelKey: null, modelName: "" });
    commitPoints(next);
  };

  const clearAll = () => {
    workerRef.current?.terminate();
    workerRef.current = null;
    positionsRef.current.clear();
    viewRef.current = { ...INITIAL_VIEW };
    setPinnedState(null);
    setHighlight(null);
    setSearchRows(null);
    setLayoutInfo("");
    metaRef.current.nextColor = 0;
    setMeta({ dims: 0, modelKey: null, modelName: "" });
    setLayout(null);
    commitPoints([]);
  };

  const loadSample = async (key: string) => {
    const sample = SAMPLES[key];
    if (!sample) return;
    if (pointsRef.current.length) {
      const ok = await confirm({
        title: "Replace the current points?",
        body: "The points on the map are replaced by this sample. Cached embeddings are kept.",
        confirmLabel: "Replace",
        danger: true,
      });
      if (!ok) return;
    }
    clearAll();
    setSetting("colorBy", sample.items.some((x) => x[1]) ? "label" : "point");
    await addItems(sample.items.map(([text, label]) => ({ text, label })));
  };

  const clearCache = async () => {
    memCache.clear();
    await cacheClear();
    toast.success("Embedding cache cleared. Texts will be fetched again.");
  };

  const exportJson = () => {
    if (!pointsRef.current.length) {
      toast.warning("There is nothing to export yet.");
      return;
    }
    const s = settingsRef.current;
    const data = {
      app: "llm-gateway-embedding-playground",
      version: 2,
      exportedAt: new Date().toISOString(),
      connection: { provider: s.provider, model: s.model },
      modelKey: metaRef.current.modelKey,
      modelName: metaRef.current.modelName,
      dims: metaRef.current.dims,
      points: pointsRef.current.map((p) => ({
        text: p.text,
        label: p.label,
        embedding: Array.from(p.raw, (v) => Math.round(v * 1e6) / 1e6),
      })),
    };
    download("embeddings.json", new Blob([JSON.stringify(data)], { type: "application/json" }));
  };

  const importJson = async (file: File) => {
    try {
      const data = JSON.parse(await file.text()) as unknown;
      const pts = (Array.isArray(data) ? data : (data as { points?: unknown }).points) as
        | Record<string, unknown>[]
        | undefined;
      if (!Array.isArray(pts) || !pts.length) throw new Error("No points found in this file.");
      if (pointsRef.current.length) {
        const ok = await confirm({
          title: "Replace the current points?",
          body: "The points on the map are replaced by the imported ones.",
          confirmLabel: "Replace",
          danger: true,
        });
        if (!ok) return;
      }
      const vecOf = (p: Record<string, unknown>): number[] | null =>
        Array.isArray(p.embedding)
          ? (p.embedding as number[])
          : Array.isArray(p.vector)
            ? (p.vector as number[])
            : null;
      const withVec = pts.every((p) => {
        const v = vecOf(p);
        return v?.length;
      });
      clearAll();
      const conn = (data as { connection?: { provider?: Settings["provider"]; model?: string } })
        .connection;
      if (conn) {
        const next = {
          ...settingsRef.current,
          provider: conn.provider ?? settingsRef.current.provider,
          model: conn.model ?? settingsRef.current.model,
        };
        setSettingsRaw(next);
      }
      if (withVec) {
        const dim = vecOf(pts[0]!)?.length ?? 0;
        if (!pts.every((p) => vecOf(p)?.length === dim))
          throw new Error("Embeddings in this file have different sizes.");
        const imported: Point[] = pts.map((p, i) => {
          const raw = Float32Array.from(vecOf(p) ?? []);
          return {
            id: metaRef.current.nextId++,
            text: String(p.text),
            label: String(p.label ?? ""),
            color: i,
            raw,
            vec: normalize(raw),
          };
        });
        metaRef.current.nextColor = imported.length;
        const d = data as { modelKey?: string; modelName?: string };
        setMeta({
          dims: dim,
          modelKey: d.modelKey ?? connKey(settingsRef.current),
          modelName: d.modelName ?? modelLabel(settingsRef.current),
        });
        if (imported.some((p) => p.label)) setSetting("colorBy", "label");
        commitPoints(imported);
        toast.success(`Imported ${imported.length} points without any API calls.`);
      } else {
        await addItems(
          pts.map((p) => ({ text: String(p.text ?? p), label: String(p.label ?? "") })),
        );
      }
    } catch (err) {
      toast.error(`Import failed: ${(err as Error).message}`);
    }
  };

  const uploadFile = async (file: File) => {
    const text = await file.text();
    let items = itemsFromFile(file.name, text);
    if (!items.length) {
      toast.warning(`No text found in ${file.name}.`);
      return;
    }
    if (items.length > 5000) {
      toast.warning(`${file.name} has ${items.length} lines; embedding the first 5000.`);
      items = items.slice(0, 5000);
    }
    if (await addItems(items)) toast.success(`Added points from ${file.name}.`);
  };

  // ── Search ───────────────────────────────────────────────────────────────
  // The arguments let a caller search for text it has only just put into state.
  const runSearch = async (query = searchQuery, mode = searchMode) => {
    const q = query.trim();
    const s = settingsRef.current;
    if (!q) {
      toast.warning("Type a query first.");
      return;
    }
    if (!pointsRef.current.length) {
      toast.warning("Embed some points first, then search them.");
      return;
    }
    if (metaRef.current.modelKey !== connKey(s)) {
      toast.error(
        `Your points were embedded with ${metaRef.current.modelName}. Switch back to it or re-embed all points to search.`,
      );
      return;
    }
    setStatus({ kind: "warn", text: "Searching…" });
    try {
      let raw: Float32Array;
      const exclude = new Set<string>();
      if (mode === "math") {
        const terms = parseMathQuery(q);
        if (terms.length < 2)
          throw new Error(
            'Vector math needs at least two terms, like "developer - code + servers".',
          );
        const { vecs } = await embedTexts(
          s,
          apiKey,
          terms.map((t) => t.text),
        );
        raw = new Float32Array(vecs[0]!.length);
        terms.forEach((t, k) => {
          const u = normalize(vecs[k]!);
          for (let d = 0; d < raw.length; d++) raw[d]! += t.sign * u[d]!;
        });
        for (const t of terms) exclude.add(t.text.toLowerCase());
      } else {
        raw = (await embedTexts(s, apiKey, [q])).vecs[0]!;
      }
      if (raw.length !== metaRef.current.dims)
        throw new Error(
          "The query vector has a different size than your points. Re-embed all points.",
        );
      const unit = normalize(raw);
      const metric: Metric = s.metric;
      const score = (p: Point) => {
        let sum = 0;
        if (metric === "cosine") for (let d = 0; d < unit.length; d++) sum += unit[d]! * p.vec[d]!;
        else if (metric === "dot") for (let d = 0; d < raw.length; d++) sum += raw[d]! * p.raw[d]!;
        else {
          for (let d = 0; d < raw.length; d++) {
            const x = raw[d]! - p.raw[d]!;
            sum += x * x;
          }
          sum = Math.sqrt(sum);
        }
        return sum;
      };
      const rows = pointsRef.current
        .filter((p) => !exclude.has(p.text.toLowerCase()))
        .map((p) => ({ p, s: score(p) }))
        .sort((a, b) => closerBy(metric, a.s, b.s))
        .slice(0, topN);
      const vals = rows.map((r) => r.s);
      setSearchRows({ query: q, rows, lo: Math.min(...vals), hi: Math.max(...vals) });
      setHighlight(new Set(rows.map((r) => r.p.id)));
      setPinnedState(null);
      setStatus({ kind: "ok", text: "Ready" });
    } catch (err) {
      setStatus({ kind: "down", text: "Search failed" });
      toast.error((err as Error).message);
    }
  };

  const locate = (id: number) => {
    setView("map");
    pin(id);
    centerOn(id);
  };

  // ── Startup: restore the session, then lay out and load models ───────────
  const loadModels = async (quiet: boolean) => {
    try {
      const list = await queryClient.fetchQuery({ ...serversQuery, staleTime: 0 });
      const ids = modelsOfType(list, settingsRef.current.provider);
      const guess = ids.find((m) => /embed|bge|e5|gte|minilm|nomic|mxbai|arctic/i.test(m));
      const pick = guess ?? (ids.length === 1 ? ids[0] : undefined);
      if (!settingsRef.current.model && pick) setSetting("model", pick);
      if (!quiet) {
        toast(
          ids.length
            ? `Found ${ids.length} model${ids.length > 1 ? "s" : ""}: ${ids.slice(0, 5).join(", ")}${ids.length > 5 ? "…" : ""}`
            : "No servers of this type list any models.",
        );
      }
    } catch (err) {
      if (!quiet) toast.error(`Couldn't load models: ${(err as Error).message}`);
    }
  };

  // biome-ignore lint/correctness/useExhaustiveDependencies: the session loads once on mount
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const session = await loadSession();
      if (cancelled) return;
      if (session) {
        const restored = sanitizeSettings(session.settings, DEFAULT_SETTINGS);
        setSettingsRaw(restored);
        const pts: Point[] = (session.points ?? [])
          .filter((p) => p && p.raw instanceof Float32Array)
          .map((p) => ({ ...p, vec: normalize(p.raw) }));
        metaRef.current = {
          dims: session.dims || (pts[0]?.raw.length ?? 0),
          modelKey: session.modelKey ?? null,
          modelName: session.modelName ?? "",
          nextColor: session.nextColor || pts.length,
          nextId: pts.reduce((m, p) => Math.max(m, p.id), 0) + 1,
        };
        setDimsState(metaRef.current.dims);
        setModelKeyState(metaRef.current.modelKey);
        setModelNameState(metaRef.current.modelName);
        pointsRef.current = pts;
        setPointsState(pts);
      }
      scheduleLayout(0);
      if (settingsRef.current.provider !== "demo") void loadModels(true);
    })();
    return () => {
      cancelled = true;
      window.clearTimeout(layoutTimerRef.current);
      window.clearTimeout(saveTimerRef.current);
      workerRef.current?.terminate();
      workerRef.current = null;
    };
    // The session loads once on mount.
  }, []);

  // Keyboard shortcuts (not while typing in a field).
  useEffect(() => {
    const onKey = (e: globalThis.KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target?.closest("input, textarea, select")) return;
      if (e.key === "Escape" && (pinned !== null || highlight)) {
        pin(null);
        setHighlight(null);
      }
      if (
        (e.key === "f" || e.key === "F") &&
        !e.ctrlKey &&
        !e.metaKey &&
        !e.altKey &&
        view === "map"
      )
        fitView();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  });

  const mismatch =
    points.length > 0 && modelKeyState !== null && modelKeyState !== connKey(settings);
  const sidebarPoints = useMemo(() => {
    const f = filter.trim().toLowerCase();
    const list = f
      ? points.filter((p) => p.text.toLowerCase().includes(f) || p.label.toLowerCase().includes(f))
      : points;
    return { list: list.slice(0, 400), total: list.length };
  }, [points, filter]);

  const pinnedPoint = pinned !== null ? byId.get(pinned) : undefined;
  const pinnedVals = pinnedNeighbors.map((n) => n.s);
  const pinLo = pinnedVals.length ? Math.min(...pinnedVals) : 0;
  const pinHi = pinnedVals.length ? Math.max(...pinnedVals) : 0;
  const tipPoint = tipId !== null ? byId.get(tipId) : undefined;
  const tipNeighbors = useMemo(
    () => (tipId !== null ? neighborsOf(layout, tipId, 3, settings.metric, alive) : []),
    [tipId, layout, settings.metric, alive],
  );
  const hasMatrix = points.length >= 2 && !!layout;
  const metricText = metricLabel(settings.metric);

  const meta = points.length
    ? `${points.length} point${points.length === 1 ? "" : "s"}, ${dimsState} dims, ${modelNameState}`
    : "";

  return (
    <Page className="space-y-3">
      <PageHeader
        title="Embeddings"
        description="Embed text through the gateway, lay the points out in 2D, and compare them by similarity."
        actions={
          <>
            <StatusBadge health={status.kind} label={status.text} />
            <Button
              variant="secondary"
              size="sm"
              className="lg:hidden"
              onClick={() => setSideOpen((v) => !v)}
              aria-expanded={sideOpen}
              aria-controls="embed-settings"
            >
              <SlidersHorizontal aria-hidden />
              Settings
            </Button>
            <select
              aria-label="Load a sample dataset"
              className="h-8 rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
              value=""
              onChange={(e) => {
                const v = e.target.value;
                e.target.value = "";
                void loadSample(v);
              }}
            >
              <option value="">Load sample…</option>
              {Object.entries(SAMPLES).map(([k, s]) => (
                <option key={k} value={k}>
                  {s.label}
                </option>
              ))}
            </select>
            <Button variant="ghost" size="sm" onClick={() => importRef.current?.click()}>
              <Upload aria-hidden />
              Import
            </Button>
            <input
              ref={importRef}
              type="file"
              accept=".json,application/json"
              className="hidden"
              onChange={(e) => {
                const f = e.target.files?.[0];
                e.target.value = "";
                if (f) void importJson(f);
              }}
            />
            <Button variant="ghost" size="sm" onClick={exportJson}>
              <Download aria-hidden />
              Export
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={async () => {
                if (!pointsRef.current.length) return;
                const ok = await confirm({
                  title: `Remove all ${pointsRef.current.length} points?`,
                  body: "Cached embeddings are kept, so adding the same texts again is instant.",
                  confirmLabel: "Remove all",
                  danger: true,
                });
                if (ok) clearAll();
              }}
            >
              <Eraser aria-hidden />
              Clear
            </Button>
          </>
        }
      />

      <div className="grid min-h-[36rem] grid-cols-1 gap-3 lg:grid-cols-[17rem_minmax(0,1fr)]">
        <aside
          id="embed-settings"
          className={cn(
            "min-h-0 space-y-1 overflow-y-auto rounded-panel border border-hairline bg-raised p-3 lg:block lg:max-h-[calc(100dvh-13rem)]",
            sideOpen ? "block" : "hidden",
          )}
          aria-label="Playground settings"
        >
          <Section title="Connection">
            <label className="grid gap-1">
              <span className="text-micro text-ink-muted">Server type</span>
              <select
                className="h-8 rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
                value={settings.provider}
                onChange={(e) => {
                  setSetting("provider", e.target.value as Settings["provider"]);
                  if (e.target.value !== "demo") void loadModels(true);
                }}
              >
                <option value="vllm">vLLM</option>
                <option value="ollama">Ollama</option>
                <option value="openai">OpenAI</option>
                <option value="demo">Demo (offline)</option>
              </select>
            </label>
            {settings.provider !== "demo" && (
              <>
                <label className="grid gap-1">
                  <span className="flex items-center justify-between text-micro text-ink-muted">
                    Model
                    <button
                      type="button"
                      className="text-accent-fg"
                      aria-label="Load models from the gateway's servers"
                      onClick={() => void loadModels(false)}
                    >
                      <RefreshCw aria-hidden className="size-3.5" />
                    </button>
                  </span>
                  <input
                    list="embed-model-list"
                    className="h-8 rounded-control border border-hairline bg-inset px-2 font-mono text-caption text-ink"
                    placeholder="bge-m3"
                    spellCheck={false}
                    autoComplete="off"
                    value={settings.model}
                    onChange={(e) => setSettingQuiet("model", e.target.value)}
                    onBlur={(e) => setSetting("model", e.target.value.trim())}
                  />
                  <datalist id="embed-model-list">
                    {modelsOfType(servers.data ?? [], settings.provider).map((m) => (
                      <option key={m} value={m} />
                    ))}
                  </datalist>
                </label>
                <label className="grid gap-1">
                  <span className="text-micro text-ink-muted">Gateway API key (optional)</span>
                  <input
                    type="password"
                    autoComplete="off"
                    placeholder="Empty uses your sign-in"
                    className="h-8 rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                  />
                </label>
                <p className="text-micro text-ink-faint">
                  Empty runs as you. With a key, that project's rules apply.
                </p>
                <PlaygroundKeyShare
                  className="[&_label]:text-caption"
                  shared={keyShared}
                  onSharingChange={setPlaygroundKeySharing}
                />
              </>
            )}
            {settings.provider === "demo" && (
              <p className="text-micro text-ink-muted">
                Demo vectors come from character patterns, so they match similar spelling rather
                than meaning. Use them to try the page without a model server.
              </p>
            )}
            <div className="flex gap-2 pt-1">
              <Button
                variant="secondary"
                size="sm"
                className="flex-1"
                onClick={async () => {
                  setStatus({ kind: "warn", text: "Testing…" });
                  try {
                    const s = settingsRef.current;
                    const v =
                      s.provider === "demo"
                        ? [demoEmbed("test")]
                        : await apiEmbed(s, ["connection test"], apiKey);
                    setStatus({ kind: "ok", text: "Ready" });
                    toast.success(
                      `Connected. ${modelLabel(s)} returns ${v[0]!.length}-dimension vectors.`,
                    );
                  } catch (err) {
                    setStatus({ kind: "down", text: "Connection failed" });
                    toast.error((err as Error).message);
                  }
                }}
              >
                Test connection
              </Button>
              <Button
                variant={mismatch ? "primary" : "secondary"}
                size="sm"
                className="flex-1"
                onClick={() => void reembedAll()}
                disabled={busy}
              >
                Re-embed all
              </Button>
            </div>
            {mismatch && (
              <p className="rounded-control border border-warn/40 bg-warn-soft px-2 py-1.5 text-micro text-ink">
                Your points were embedded with {modelNameState}. New text can only be compared after
                you re-embed all points with {modelLabel(settings)}, or switch back.
              </p>
            )}
          </Section>

          <Section title="Layout">
            <Segmented
              label="Layout method"
              value={settings.method}
              options={[
                { value: "pca", label: "PCA" },
                { value: "tsne", label: "t-SNE" },
                { value: "umap", label: "UMAP" },
              ]}
              onChange={(v) => setSetting("method", v)}
            />
            {settings.method === "tsne" && (
              <Range
                label="Perplexity"
                value={settings.perplexity}
                min={2}
                max={50}
                onChange={(v) => setSettingQuiet("perplexity", v)}
                onCommit={() => applySettingEffect("perplexity")}
              />
            )}
            {settings.method === "umap" && (
              <Range
                label="Neighbors"
                value={settings.nNeighbors}
                min={2}
                max={50}
                onChange={(v) => setSettingQuiet("nNeighbors", v)}
                onCommit={() => applySettingEffect("nNeighbors")}
              />
            )}
            <p className="text-micro text-ink-faint">{METHOD_NOTES[settings.method]}</p>
          </Section>

          <Section title="Similarity">
            <label className="grid gap-1">
              <span className="text-micro text-ink-muted">Distance metric</span>
              <select
                className="h-8 rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
                value={settings.metric}
                onChange={(e) => setSetting("metric", e.target.value as Metric)}
              >
                <option value="cosine">Cosine similarity</option>
                <option value="dot">Dot product</option>
                <option value="euclidean">Euclidean (lower = closer)</option>
              </select>
            </label>
            <Segmented
              label="Lines between points"
              value={settings.edgeMode}
              options={[
                { value: "knn", label: "Nearest" },
                { value: "threshold", label: "Threshold" },
                { value: "off", label: "Off" },
              ]}
              onChange={(v) => setSetting("edgeMode", v)}
            />
            {settings.edgeMode === "knn" && (
              <Range
                label="Neighbours per point"
                value={settings.k}
                min={1}
                max={10}
                onChange={(v) => setSetting("k", v)}
              />
            )}
            {settings.edgeMode === "threshold" && (
              <Range
                label="Min cosine"
                value={settings.threshold}
                min={0}
                max={1}
                step={0.01}
                format={(v) => v.toFixed(2)}
                onChange={(v) => setSetting("threshold", v)}
              />
            )}
            {settings.edgeMode !== "off" && (
              <>
                <label className="flex items-center gap-2 text-micro text-ink-muted">
                  <input
                    type="checkbox"
                    checked={settings.edgeScores}
                    onChange={(e) => setSetting("edgeScores", e.target.checked)}
                    className="accent-accent"
                  />
                  Show scores on lines
                </label>
                <p className="text-micro text-ink-faint">
                  {edgeNote(edgeInfo, settings, alive, layout)}
                </p>
              </>
            )}
          </Section>

          <Section title="Colour">
            <Segmented
              label="Colour points by"
              value={settings.colorBy}
              options={[
                { value: "point", label: "Point" },
                { value: "label", label: "Label" },
                { value: "cluster", label: "Cluster" },
              ]}
              onChange={(v) => setSetting("colorBy", v)}
            />
            {settings.colorBy === "cluster" && (
              <Range
                label="Number of clusters"
                value={settings.clusterK}
                min={2}
                max={12}
                onChange={(v) => setSettingQuiet("clusterK", v)}
                onCommit={() => applySettingEffect("clusterK")}
              />
            )}
          </Section>

          <Section title="Display">
            <Range
              label="Point size"
              value={settings.pointSize}
              min={3}
              max={14}
              onChange={(v) => setSetting("pointSize", v)}
            />
            <div className="grid gap-1">
              <span className="text-micro text-ink-muted">Text labels</span>
              <Segmented
                label="Text labels"
                value={settings.labelMode}
                options={[
                  { value: "auto", label: "Auto" },
                  { value: "all", label: "All" },
                  { value: "none", label: "On hover" },
                ]}
                onChange={(v) => setSetting("labelMode", v)}
              />
            </div>
          </Section>

          <Section title={`Points · ${points.length}`}>
            <input
              className="h-8 w-full rounded-control border border-hairline bg-inset px-2 text-caption text-ink"
              placeholder="Filter points"
              aria-label="Filter points"
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
            />
            {points.length === 0 ? (
              <p className="text-micro text-ink-faint">Points you embed appear here.</p>
            ) : sidebarPoints.list.length === 0 ? (
              <p className="text-micro text-ink-faint">No points match that filter.</p>
            ) : (
              <ul className="space-y-0.5">
                {sidebarPoints.list.map((p) => (
                  <li
                    key={p.id}
                    className={cn(
                      "flex items-center gap-2 rounded-control px-1 py-0.5 text-caption",
                      pinned === p.id && "bg-inset",
                    )}
                  >
                    <button
                      type="button"
                      className="flex min-w-0 flex-1 items-center gap-2 text-left"
                      onClick={() => {
                        setView("map");
                        pin(p.id);
                        centerOn(p.id);
                      }}
                    >
                      <span
                        className="size-2 shrink-0 rounded-full"
                        style={{ background: colorOf(p) }}
                        aria-hidden
                      />
                      <span className="min-w-0 flex-1 truncate text-ink" title={p.text}>
                        {p.text}
                      </span>
                      {p.label && (
                        <span className="max-w-20 shrink-0 truncate text-micro text-ink-muted">
                          {p.label}
                        </span>
                      )}
                    </button>
                    <button
                      type="button"
                      className="grid size-5 shrink-0 place-items-center rounded-control text-ink-muted hover:text-down"
                      aria-label={`Remove ${p.text.slice(0, 30)}`}
                      onClick={() => removePoint(p.id)}
                    >
                      ×
                    </button>
                  </li>
                ))}
                {sidebarPoints.total > 400 && (
                  <li className="text-micro text-ink-faint">
                    Showing 400 of {sidebarPoints.total}. Filter to narrow the list.
                  </li>
                )}
              </ul>
            )}
            <button
              type="button"
              className="pt-2 text-micro text-ink-muted underline underline-offset-2 hover:text-ink"
              onClick={() => void clearCache()}
            >
              Clear embedding cache
            </button>
          </Section>
        </aside>

        <section
          className="flex min-h-0 min-w-0 flex-col overflow-hidden rounded-panel border border-hairline bg-raised"
          aria-label="Embedding views"
        >
          <div className="flex flex-wrap items-center gap-2 border-b border-hairline px-2 py-1.5">
            <Tabs
              label="View"
              value={view}
              onValueChange={setView}
              tabs={[
                { value: "map", label: "Map" },
                { value: "matrix", label: "Similarity matrix" },
                { value: "search", label: "Search" },
              ]}
              className="min-w-0 flex-1"
            />
            <span className="readout max-w-full truncate px-2 text-caption text-ink-muted">
              {meta}
            </span>
          </div>

          <div
            className={cn(
              "relative min-h-[26rem] flex-1 flex-col",
              view === "map" ? "flex" : "hidden",
            )}
          >
            <div className="flex flex-wrap items-center gap-3 border-b border-hairline px-3 py-1.5 text-micro text-ink-muted">
              <span>Click a point to see its closest matches</span>
              <span>Scroll to zoom, drag to pan</span>
              <span className="flex-1" />
              <Button variant="ghost" size="sm" onClick={fitView} title="Shortcut: F">
                Fit view
              </Button>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  if (!mapCanvasRef.current) return;
                  paintMap();
                  mapCanvasRef.current.toBlob((b) => b && download("embedding-map.png", b));
                }}
              >
                Save PNG
              </Button>
            </div>
            <div ref={mapWrapRef} className="relative min-h-[22rem] flex-1 overflow-hidden">
              <canvas
                ref={mapCanvasRef}
                role="img"
                aria-label="Map of embedded points"
                className="absolute inset-0 size-full cursor-grab touch-none [&.is-over]:cursor-pointer"
                onPointerDown={onMapDown}
                onPointerMove={onMapMove}
                onPointerUp={onMapUp}
                onPointerLeave={onMapLeave}
              />
              <div
                className="pointer-events-none absolute right-0 bottom-0 left-0 h-0.5 bg-accent transition-[width]"
                style={{
                  width: `${progress * 100}%`,
                  opacity: progress > 0 && progress < 1 ? 1 : 0,
                }}
                aria-hidden
              />
              <div
                ref={tipRef}
                className={cn(
                  "pointer-events-none absolute z-10 max-w-80 rounded-panel border border-hairline bg-raised/95 px-3 py-2 text-caption shadow-overlay",
                  tipPoint ? "block" : "hidden",
                )}
              >
                {tipPoint && (
                  <>
                    <p className="mb-1 font-semibold break-words text-ink">
                      {tipPoint.text.slice(0, 220)}
                    </p>
                    {tipPoint.label && <KV k="Label" v={tipPoint.label} />}
                    {settings.colorBy === "cluster" &&
                      layout?.clusters &&
                      layout.index.get(tipPoint.id) !== undefined && (
                        <KV
                          k="Cluster"
                          v={String((layout.clusters[layout.index.get(tipPoint.id) ?? 0] ?? 0) + 1)}
                        />
                      )}
                    {tipNeighbors.length > 0 && (
                      <>
                        <p className="mt-2 text-ink-muted">Closest by {metricText}</p>
                        {tipNeighbors.map((n) => (
                          <KV
                            key={n.id}
                            k={(byId.get(n.id)?.text ?? "").slice(0, 28)}
                            v={formatScore(n.s, settings.metric)}
                          />
                        ))}
                      </>
                    )}
                  </>
                )}
              </div>
              {layoutInfo && points.length > 0 && (
                <p className="pointer-events-none absolute bottom-3 left-3 z-[2] max-w-[min(560px,60%)] text-micro leading-relaxed text-ink-muted">
                  {layoutInfo}
                </p>
              )}
              {pinnedPoint && (
                <div className="absolute top-3 right-3 z-[4] max-h-[calc(100%-1.5rem)] w-72 max-w-[calc(100%-1.5rem)] overflow-auto rounded-panel border border-hairline bg-raised p-3 shadow-overlay">
                  <div className="flex items-start gap-2">
                    <span
                      className="mt-1.5 size-2.5 shrink-0 rounded-full"
                      style={{ background: colorOf(pinnedPoint) }}
                      aria-hidden
                    />
                    <p className="min-w-0 flex-1 text-sm font-semibold break-words text-ink">
                      {pinnedPoint.text}
                    </p>
                    <button
                      type="button"
                      className="grid size-6 place-items-center rounded-control text-ink-muted hover:text-ink"
                      aria-label="Close"
                      onClick={() => pin(null)}
                    >
                      ×
                    </button>
                  </div>
                  <div className="mt-2 flex flex-wrap gap-1">
                    {pinnedPoint.label && (
                      <span className="readout rounded-full border border-hairline bg-inset px-2 text-micro">
                        {pinnedPoint.label}
                      </span>
                    )}
                    {settings.colorBy === "cluster" &&
                      layout?.clusters &&
                      layout.index.get(pinnedPoint.id) !== undefined && (
                        <span className="readout rounded-full border border-hairline bg-inset px-2 text-micro">
                          Cluster{" "}
                          {(layout.clusters[layout.index.get(pinnedPoint.id) ?? 0] ?? 0) + 1}
                        </span>
                      )}
                  </div>
                  <h3 className="mt-3 text-micro font-semibold text-ink-muted">
                    Closest points by {metricText}
                    {higherIsCloser(settings.metric) ? "" : " (lower is closer)"}
                  </h3>
                  {pinnedNeighbors.length ? (
                    <ol className="mt-1 space-y-1">
                      {pinnedNeighbors.map((n) => (
                        <li key={n.id}>
                          <button
                            type="button"
                            className="grid w-full grid-cols-[1fr_auto] gap-x-2 rounded-control px-1.5 py-1 text-left text-caption hover:bg-inset"
                            onClick={() => {
                              pin(n.id);
                              centerOn(n.id);
                            }}
                          >
                            <span className="truncate text-ink">{byId.get(n.id)?.text}</span>
                            <span className="readout font-bold text-ink">
                              {formatScore(n.s, settings.metric)}
                            </span>
                            <span className="col-span-2 mt-1 h-0.5 rounded-full bg-hairline">
                              <span
                                className="block h-full rounded-full bg-accent"
                                style={{
                                  width: `${barFrac(n.s, pinLo, pinHi, settings.metric) * 100}%`,
                                }}
                              />
                            </span>
                          </button>
                        </li>
                      ))}
                    </ol>
                  ) : (
                    <p className="mt-1 text-micro text-ink-faint">
                      {points.length > 1 ? "Calculating…" : "Add more points to compare."}
                    </p>
                  )}
                  <div className="mt-3 flex gap-2">
                    <Button
                      variant="secondary"
                      size="sm"
                      className="flex-1"
                      onClick={() => {
                        setSearchQuery(pinnedPoint.text);
                        setSearchMode("meaning");
                        setView("search");
                        void runSearch(pinnedPoint.text, "meaning");
                      }}
                    >
                      Search with this text
                    </Button>
                    <Button
                      variant="danger"
                      size="sm"
                      className="flex-1"
                      onClick={() => removePoint(pinnedPoint.id)}
                    >
                      Remove
                    </Button>
                  </div>
                </div>
              )}
              {points.length === 0 && (
                <div className="absolute inset-0 z-[2] grid place-items-center p-6 text-center">
                  <div className="max-w-md space-y-3">
                    <h2 className="text-[1rem] leading-6 font-semibold text-ink">
                      Nothing embedded yet
                    </h2>
                    <p className="text-sm text-ink-muted">
                      Type text in the box below, one item per line, or start from a sample set.
                    </p>
                    <div className="flex flex-wrap justify-center gap-2">
                      {["tech", "topics", "multi"].map((k) => (
                        <Button
                          key={k}
                          variant="secondary"
                          size="sm"
                          onClick={() => void loadSample(k)}
                        >
                          {SAMPLES[k]!.label}
                        </Button>
                      ))}
                    </div>
                  </div>
                </div>
              )}
            </div>
          </div>

          <div
            className={cn("min-h-[26rem] flex-1 flex-col", view === "matrix" ? "flex" : "hidden")}
          >
            <div className="flex flex-wrap items-center gap-3 border-b border-hairline px-3 py-1.5 text-micro text-ink-muted">
              <Segmented
                label="Matrix order"
                value={settings.hmOrder}
                options={[
                  { value: "added", label: "Added" },
                  { value: "cluster", label: "Cluster" },
                  { value: "label", label: "Label" },
                ]}
                onChange={(v) => setSetting("hmOrder", v)}
              />
              <span className="readout truncate text-ink">{heatReadout}</span>
              <span className="flex-1" />
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  const L = latestRef.current?.layout;
                  if (!L || pointsRef.current.length < 2) {
                    toast.warning("Embed at least two points first.");
                    return;
                  }
                  const pmap = new Map(pointsRef.current.map((p) => [p.id, p]));
                  const idx = heatOrder(L, pmap, settingsRef.current.hmOrder);
                  const q = (s: string) => `"${s.replace(/"/g, '""')}"`;
                  const names = idx.map((i) => pmap.get(L.ids[i]!)?.text ?? "");
                  const rows = [["", ...names].map(q).join(",")];
                  idx.forEach((i, a) => {
                    rows.push(
                      [
                        q(names[a]!),
                        ...idx.map((j) => scoreAt(L, i, j, settingsRef.current.metric).toFixed(4)),
                      ].join(","),
                    );
                  });
                  download(
                    `similarity-matrix-${settingsRef.current.metric}.csv`,
                    new Blob([rows.join("\n")], { type: "text/csv" }),
                  );
                }}
              >
                Export CSV
              </Button>
            </div>
            <div ref={heatWrapRef} className="relative min-h-[22rem] flex-1">
              <canvas
                ref={heatCanvasRef}
                role="img"
                aria-label="Similarity matrix"
                className="absolute inset-0 size-full cursor-pointer"
                onMouseMove={(e) => {
                  const g = heatGeomRef.current;
                  if (!g) return;
                  const r = e.currentTarget.getBoundingClientRect();
                  const x = e.clientX - r.left - g.left;
                  const y = e.clientY - r.top - g.top;
                  const b = Math.floor(x / g.cell);
                  const a = Math.floor(y / g.cell);
                  const snap = latestRef.current;
                  if (!snap?.layout || a < 0 || b < 0 || a >= g.n || b >= g.n) {
                    setHeatReadout("Hover a cell to see the score");
                    return;
                  }
                  const L = snap.layout;
                  const order = heatOrder(
                    L,
                    new Map(snap.points.map((p) => [p.id, p])),
                    snap.settings.hmOrder,
                  );
                  const i = order[a]!;
                  const j = order[b]!;
                  const pa = snap.points.find((p) => p.id === L.ids[i]!);
                  const pb = snap.points.find((p) => p.id === L.ids[j]!);
                  setHeatReadout(
                    `${(pa?.text ?? "").slice(0, 40)}  vs  ${(pb?.text ?? "").slice(0, 40)}:  ${formatScore(scoreAt(L, i, j, snap.settings.metric), snap.settings.metric)}`,
                  );
                }}
                onClick={(e) => {
                  const g = heatGeomRef.current;
                  const snap = latestRef.current;
                  if (!g || !snap?.layout) return;
                  const r = e.currentTarget.getBoundingClientRect();
                  const a = Math.floor((e.clientY - r.top - g.top) / g.cell);
                  if (a < 0 || a >= g.n) return;
                  const order = heatOrder(
                    snap.layout,
                    new Map(snap.points.map((p) => [p.id, p])),
                    snap.settings.hmOrder,
                  );
                  locate(snap.layout.ids[order[a]!]!);
                }}
              />
              {!hasMatrix && (
                <div className="absolute inset-0 grid place-items-center p-6 text-center text-sm text-ink-muted">
                  {points.length < 2
                    ? "Embed at least two points to compare them here."
                    : "Calculating…"}
                </div>
              )}
            </div>
          </div>

          <div
            className={cn(
              "min-h-[26rem] flex-1 overflow-auto p-4",
              view === "search" ? "block" : "hidden",
            )}
          >
            <div className="flex flex-wrap gap-2">
              <input
                className="h-9 min-w-56 flex-1 rounded-control border border-hairline bg-inset px-3 text-sm text-ink"
                placeholder={
                  searchMode === "math"
                    ? "developer - code + servers"
                    : "Search your points by meaning"
                }
                aria-label="Search query"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void runSearch();
                }}
              />
              <select
                className="h-9 rounded-control border border-hairline bg-inset px-2 text-sm text-ink"
                aria-label="Search mode"
                value={searchMode}
                onChange={(e) => setSearchMode(e.target.value as "meaning" | "math")}
              >
                <option value="meaning">Meaning</option>
                <option value="math">Vector math</option>
              </select>
              <select
                className="h-9 rounded-control border border-hairline bg-inset px-2 text-sm text-ink"
                aria-label="Number of results"
                value={topN}
                onChange={(e) => setTopN(Number(e.target.value))}
              >
                {[5, 10, 20, 50].map((n) => (
                  <option key={n} value={n}>
                    Top {n}
                  </option>
                ))}
              </select>
              <Button variant="primary" onClick={() => void runSearch()}>
                <Search aria-hidden />
                Search
              </Button>
            </div>
            <p className="mt-3 max-w-2xl text-caption text-ink-muted">
              {searchMode === "math"
                ? "Add and subtract meanings, then see which points sit closest to the result. Put spaces around the signs, for example developer - code + servers. Points that appear in the expression are left out of the results."
                : "Find the points closest in meaning to your query, even when they share no words with it. The query is not added as a point. Matches are highlighted on the map."}
            </p>
            {searchRows && (
              <div className="mt-4 max-w-3xl">
                <div className="mb-2 flex items-center justify-between gap-3 text-caption text-ink-muted">
                  <span>
                    {searchRows.rows.length} closest to “{searchRows.query.slice(0, 60)}” by{" "}
                    {metricText}
                  </span>
                  <Button variant="secondary" size="sm" onClick={() => setView("map")}>
                    Show on map
                  </Button>
                </div>
                <ol className="space-y-1">
                  {searchRows.rows.map((row, i) => (
                    <li
                      key={row.p.id}
                      className="grid grid-cols-[1.75rem_minmax(0,1fr)_4rem_auto] items-center gap-3 rounded-control bg-inset px-3 py-2"
                    >
                      <span className="readout text-right text-ink-muted">{i + 1}</span>
                      <div className="min-w-0">
                        <p className="truncate text-sm text-ink" title={row.p.text}>
                          {row.p.text}
                          {row.p.label && (
                            <span className="ml-2 rounded-full border border-hairline px-1.5 text-micro text-ink-muted">
                              {row.p.label}
                            </span>
                          )}
                        </p>
                        <span className="mt-1 block h-0.5 rounded-full bg-hairline">
                          <span
                            className="block h-full rounded-full bg-accent"
                            style={{
                              width: `${barFrac(row.s, searchRows.lo, searchRows.hi, settings.metric) * 100}%`,
                            }}
                          />
                        </span>
                      </div>
                      <span className="readout text-right font-bold text-ink">
                        {formatScore(row.s, settings.metric)}
                      </span>
                      <Button variant="ghost" size="sm" onClick={() => locate(row.p.id)}>
                        Locate
                      </Button>
                    </li>
                  ))}
                </ol>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-2 border-t border-hairline bg-inset/50 p-3 md:flex-row">
            <textarea
              value={composer}
              onChange={(e) => setComposer(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                  e.preventDefault();
                  void embedComposer();
                }
              }}
              rows={3}
              placeholder="Enter text to embed. One item per line. Add a label after a bar, for example: kubernetes | tool"
              aria-label="Text to embed"
              className="min-h-16 flex-1 resize-y rounded-panel border border-hairline bg-raised px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus-visible:border-accent focus-visible:outline-none"
            />
            <div className="flex flex-row items-center justify-between gap-2 md:w-48 md:flex-col md:items-stretch md:justify-between">
              <div className="flex items-center justify-between gap-2 text-micro text-ink-muted">
                <label className="flex items-center gap-1.5">
                  <input
                    type="checkbox"
                    checked={settings.splitLines}
                    onChange={(e) => setSetting("splitLines", e.target.checked)}
                    className="accent-accent"
                  />
                  One per line
                </label>
                <button
                  type="button"
                  className="underline underline-offset-2 hover:text-ink"
                  onClick={() => uploadRef.current?.click()}
                >
                  Upload file
                </button>
                <input
                  ref={uploadRef}
                  type="file"
                  accept=".txt,.csv,.tsv,text/plain,text/csv"
                  className="hidden"
                  onChange={(e) => {
                    const f = e.target.files?.[0];
                    e.target.value = "";
                    if (f) void uploadFile(f);
                  }}
                />
              </div>
              <Button
                variant="primary"
                onClick={() => void embedComposer()}
                loading={busy}
                title="Ctrl + Enter"
              >
                <Plus aria-hidden />
                Embed
              </Button>
            </div>
          </div>
        </section>
      </div>
    </Page>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-2 border-b border-hairline py-3 last:border-b-0">
      <h2 className="text-micro font-bold tracking-wide text-ink uppercase">{title}</h2>
      {children}
    </section>
  );
}

function Range({
  label,
  value,
  min,
  max,
  step = 1,
  format,
  onChange,
  onCommit,
}: {
  label: string;
  value: number;
  min: number;
  max: number;
  step?: number;
  format?: (v: number) => string;
  onChange: (v: number) => void;
  onCommit?: () => void;
}) {
  const id = `range-${label.replace(/\W+/g, "-").toLowerCase()}`;
  return (
    <div className="grid gap-1">
      <label htmlFor={id} className="flex justify-between text-micro text-ink-muted">
        {label}
        <output className="readout font-semibold text-ink">{format ? format(value) : value}</output>
      </label>
      <input
        id={id}
        type="range"
        min={min}
        max={max}
        step={step}
        value={value}
        onChange={(e) => onChange(Number(e.target.value))}
        onPointerUp={() => onCommit?.()}
        onKeyUp={() => onCommit?.()}
        className="w-full accent-accent"
      />
    </div>
  );
}

function KV({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex items-center justify-between gap-4 text-ink-muted">
      <span className="truncate">{k}</span>
      <b className="readout shrink-0 font-semibold text-ink">{v}</b>
    </div>
  );
}

function edgeNote(
  info: { edges: Edge[]; capped: boolean },
  s: Settings,
  alive: ReadonlySet<number>,
  L: Layout | null,
): string {
  if (!L || !alive.size || s.edgeMode === "off") return "";
  const touched = new Set<number>();
  for (const e of info.edges) {
    touched.add(e.a);
    touched.add(e.b);
  }
  const alone = L.ids.filter((id, i) => alive.has(id) && !touched.has(i)).length;
  let text = `${info.edges.length.toLocaleString()} line${info.edges.length === 1 ? "" : "s"}.`;
  if (s.edgeMode === "threshold" && alone)
    text += ` ${alone} point${alone === 1 ? " has" : "s have"} no match at ${s.threshold.toFixed(2)} or above. Click one to see its best scores.`;
  if (info.capped) text += " Showing the 20,000 strongest.";
  return text;
}
