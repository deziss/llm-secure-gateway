/* biome-ignore-all lint/style/noNonNullAssertion: typed-array and index reads are bounded by the loop counters and sizes of the same function */
import type { LayoutInfo } from "./embed.worker";
import type { Method, Metric } from "./embed-math";

export type { Method, Metric };
export type ColorBy = "point" | "label" | "cluster";
export type EdgeMode = "knn" | "threshold" | "off";
export type LabelMode = "auto" | "all" | "none";
export type Provider = "vllm" | "ollama" | "openai" | "demo";

export const PALETTE = [
  "#60A5FA",
  "#F472B6",
  "#FBBF24",
  "#34D399",
  "#C084FC",
  "#F87171",
  "#22D3EE",
  "#FB923C",
  "#A3E635",
  "#818CF8",
  "#2DD4BF",
  "#E879F9",
];
export const NEUTRAL = "#A8A29E";
export const EDGE_LIMIT = 20000;
export const EMBED_BATCH = 64;
export const DEMO_DIMS = 384;

export interface Settings {
  provider: Provider;
  model: string;
  method: Method;
  perplexity: number;
  nNeighbors: number;
  metric: Metric;
  edgeMode: EdgeMode;
  k: number;
  threshold: number;
  edgeScores: boolean;
  colorBy: ColorBy;
  clusterK: number;
  pointSize: number;
  labelMode: LabelMode;
  splitLines: boolean;
  hmOrder: "added" | "cluster" | "label";
  searchMode: "meaning" | "math";
  topN: number;
}

export const DEFAULT_SETTINGS: Settings = {
  provider: "vllm",
  model: "",
  method: "pca",
  perplexity: 15,
  nNeighbors: 10,
  metric: "cosine",
  edgeMode: "knn",
  k: 2,
  threshold: 0.6,
  edgeScores: false,
  colorBy: "point",
  clusterK: 4,
  pointSize: 6,
  labelMode: "auto",
  splitLines: true,
  hmOrder: "added",
  searchMode: "meaning",
  topN: 10,
};

export interface Point {
  id: number;
  text: string;
  label: string;
  color: number;
  raw: Float32Array;
  vec: Float32Array;
}

export interface Layout {
  ids: number[];
  index: Map<number, number>;
  sim: Float32Array;
  m: Float32Array | null;
  metric: Metric | null;
  clusters: Int32Array | null;
  version: number;
}

export interface Edge {
  a: number;
  b: number;
  s: number;
  m: number;
}

// ---------------------------------------------------------------------------
// Input
// ---------------------------------------------------------------------------

export interface Item {
  text: string;
  label: string;
}

/** One item per line, or the whole text as one item. A label follows the last "|". */
export function parseInput(raw: string, split: boolean): Item[] {
  if (!split) {
    const t = raw.trim();
    return t ? [{ text: t, label: "" }] : [];
  }
  return raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => {
      const i = l.lastIndexOf("|");
      return i > 0
        ? { text: l.slice(0, i).trim(), label: l.slice(i + 1).trim() }
        : { text: l, label: "" };
    })
    .filter((x) => x.text);
}

/** RFC 4180-style CSV: quoted fields, doubled quotes, CR or LF rows. */
export function parseCsv(text: string, sep = ","): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let cur = "";
  let quoted = false;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          cur += '"';
          i++;
        } else quoted = false;
      } else cur += ch;
    } else if (ch === '"') quoted = true;
    else if (ch === sep) {
      row.push(cur);
      cur = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      row.push(cur);
      rows.push(row);
      row = [];
      cur = "";
    } else cur += ch;
  }
  if (cur || row.length) {
    row.push(cur);
    rows.push(row);
  }
  return rows.filter((r) => r.some((c) => c.trim()));
}

/** Items from an uploaded .txt, .csv or .tsv file. CSV uses a "text" header when present. */
export function itemsFromFile(name: string, text: string): Item[] {
  const ext = name.split(".").pop()?.toLowerCase() ?? "";
  if (ext !== "csv" && ext !== "tsv") return parseInput(text, true);
  const rows = parseCsv(text, ext === "tsv" ? "\t" : ",");
  if (!rows.length) return [];
  const head = rows[0]!.map((h) => h.trim().toLowerCase());
  const ti = head.indexOf("text");
  const li = head.indexOf("label");
  const body = ti >= 0 ? rows.slice(1) : rows;
  const tcol = Math.max(ti, 0);
  let lcol = ti >= 0 ? li : -1;
  if (ti < 0 && rows[0]!.length > 1) lcol = 1;
  return body
    .map((r) => ({ text: (r[tcol] ?? "").trim(), label: lcol >= 0 ? (r[lcol] ?? "").trim() : "" }))
    .filter((x) => x.text);
}

// ---------------------------------------------------------------------------
// Demo vectors (offline): character n-grams and words hashed into 384 buckets.
// ---------------------------------------------------------------------------

export function fnv(s: string): number {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

export function demoEmbed(text: string): Float32Array {
  const v = new Float32Array(DEMO_DIMS);
  const t = ` ${text.toLowerCase().normalize("NFKC")} `;
  const add = (f: string, w: number) => {
    const h = fnv(f);
    v[h % DEMO_DIMS]! += (h & 0x80000000 ? -1 : 1) * w;
  };
  for (let n = 2; n <= 4; n++)
    for (let i = 0; i + n <= t.length; i++) add(`${n}:${t.slice(i, i + n)}`, 1 / n);
  for (const w of t.split(/[^\p{L}\p{N}]+/u)) if (w) add(`w:${w}`, 1.5);
  return v;
}

// ---------------------------------------------------------------------------
// Vector math
// ---------------------------------------------------------------------------

export const higherIsCloser = (metric: Metric) => metric !== "euclidean";

export function metricLabel(metric: Metric): string {
  return { cosine: "cosine similarity", dot: "dot product", euclidean: "euclidean distance" }[
    metric
  ];
}

export function formatScore(s: number, metric: Metric): string {
  return metric === "dot" && Math.abs(s) >= 10 ? s.toFixed(1) : s.toFixed(3);
}

/** Score between two points in the selected metric; cosine until the metric matrix arrives. */
export function scoreAt(L: Layout, i: number, j: number, metric: Metric): number {
  const n = L.ids.length;
  return L.m && L.metric === metric ? L.m[i * n + j]! : L.sim[i * n + j]!;
}

/** Bar width for a score, relative to the spread being shown. */
export function barFrac(s: number, lo: number, hi: number, metric: Metric): number {
  if (metric === "cosine") return Math.max(0, Math.min(1, s));
  if (!(hi > lo)) return 1;
  return higherIsCloser(metric) ? (s - lo) / (hi - lo) : (hi - s) / (hi - lo);
}

export interface Neighbor {
  id: number;
  s: number;
  cos: number;
}

/** Closest points to one id among the points still on the map. */
export function neighborsOf(
  L: Layout | null,
  id: number,
  k: number,
  metric: Metric,
  alive: ReadonlySet<number>,
): Neighbor[] {
  const i = L ? L.index.get(id) : undefined;
  if (!L || i === undefined) return [];
  const n = L.ids.length;
  const arr: Neighbor[] = [];
  for (let j = 0; j < n; j++) {
    if (j === i) continue;
    const jid = L.ids[j]!;
    if (alive.has(jid)) arr.push({ id: jid, s: scoreAt(L, i, j, metric), cos: L.sim[i * n + j]! });
  }
  arr.sort((a, b) => closerBy(metric, a.s, b.s));
  return arr.slice(0, k);
}

/** Sort comparator: best match first. */
export function closerBy(metric: Metric, a: number, b: number): number {
  return higherIsCloser(metric) ? b - a : a - b;
}

export function computeEdges(
  L: Layout | null,
  alive: ReadonlySet<number>,
  settings: Settings,
): { edges: Edge[]; capped: boolean; min: number; max: number } {
  const none = { edges: [] as Edge[], capped: false, min: 0, max: 1 };
  if (!L || settings.edgeMode === "off") return none;
  const n = L.ids.length;
  const S = L.sim;
  const isAlive = L.ids.map((id) => alive.has(id));
  const out: Edge[] = [];
  let capped = false;
  if (settings.edgeMode === "knn") {
    const seen = new Set<number>();
    for (let i = 0; i < n; i++) {
      if (!isAlive[i]) continue;
      const order: { j: number; s: number }[] = [];
      for (let j = 0; j < n; j++)
        if (j !== i && isAlive[j]) order.push({ j, s: scoreAt(L, i, j, settings.metric) });
      order.sort((x, y) => closerBy(settings.metric, x.s, y.s));
      for (let t = 0; t < Math.min(settings.k, order.length); t++) {
        const j = order[t]!.j;
        const a = Math.min(i, j);
        const b = Math.max(i, j);
        const key = a * n + b;
        if (!seen.has(key)) {
          seen.add(key);
          out.push({ a, b, s: S[a * n + b]!, m: scoreAt(L, a, b, settings.metric) });
        }
      }
    }
  } else {
    const t = settings.threshold;
    for (let i = 0; i < n; i++) {
      if (!isAlive[i]) continue;
      for (let j = i + 1; j < n; j++)
        if (isAlive[j] && S[i * n + j]! >= t)
          out.push({ a: i, b: j, s: S[i * n + j]!, m: scoreAt(L, i, j, settings.metric) });
    }
    if (out.length > EDGE_LIMIT) {
      out.sort((x, y) => y.s - x.s);
      out.length = EDGE_LIMIT;
      capped = true;
    }
  }
  let min = Number.POSITIVE_INFINITY;
  let max = Number.NEGATIVE_INFINITY;
  for (const e of out) {
    if (e.s < min) min = e.s;
    if (e.s > max) max = e.s;
  }
  return { edges: out, capped, min, max };
}

export function heatOrder(
  L: Layout,
  points: ReadonlyMap<number, Point>,
  mode: Settings["hmOrder"],
): number[] {
  const idx = L.ids.map((_, i) => i).filter((i) => points.has(L.ids[i]!));
  if (mode === "cluster" && L.clusters)
    idx.sort((a, b) => (L.clusters?.[a] ?? 0) - (L.clusters?.[b] ?? 0) || a - b);
  if (mode === "label")
    idx.sort(
      (a, b) =>
        (points.get(L.ids[a]!)?.label || "￿").localeCompare(points.get(L.ids[b]!)?.label || "￿") ||
        a - b,
    );
  return idx;
}

// ---------------------------------------------------------------------------
// Search expressions, layout descriptions, presets
// ---------------------------------------------------------------------------

export interface MathTerm {
  sign: 1 | -1;
  text: string;
}

/** "developer - code + servers" becomes signed terms. Signs need spaces around them. */
export function parseMathQuery(q: string): MathTerm[] {
  const parts = q.replace(/−/g, "-").split(/\s+([+-])\s+/);
  const terms: MathTerm[] = [{ sign: 1, text: (parts[0] ?? "").trim() }];
  for (let i = 1; i < parts.length; i += 2)
    terms.push({ sign: parts[i] === "-" ? -1 : 1, text: (parts[i + 1] ?? "").trim() });
  return terms.filter((t) => t.text);
}

export const effectivePerplexity = (perplexity: number, n: number) =>
  Math.max(1, Math.min(perplexity, Math.floor(((n - 1) / 3) * 10) / 10));
export const effectiveNeighbors = (nNeighbors: number, n: number) =>
  Math.max(2, Math.min(nNeighbors, n - 1));

export function describeLayout(
  info: LayoutInfo,
  n: number,
  perplexity: number,
  nNeighbors: number,
): string {
  let s = "";
  if (info.fallback) s = "UMAP could not load, so PCA is shown. ";
  if (info.small) s = "PCA is shown because t-SNE and UMAP need at least 4 points. ";
  if (info.explained?.length) {
    const [a, b] = info.explained.map((x) => Math.round(x * 100));
    s += `PCA: the horizontal axis captures ${a}% of the variation and the vertical axis ${b || 0}%.`;
  } else if (info.method === "tsne") {
    const p = effectivePerplexity(perplexity, n);
    s += `t-SNE with perplexity ${p}${p < perplexity ? `, lowered to suit ${n} points` : ""}.`;
  } else if (info.method === "umap") {
    s += `UMAP with ${effectiveNeighbors(nNeighbors, n)} neighbors.`;
  }
  if (n < 30 && info.method !== "pca" && !info.small && !info.fallback)
    s +=
      " With this few points, distances on the map are rough. The similarity matrix shows exact scores.";
  return s;
}

export const METHOD_NOTES: Record<Method, string> = {
  pca: "Keeps the overall spread honest. Fast and repeatable, but close groups can overlap.",
  tsne: "Pulls similar points into tight groups. Distances between groups mean little.",
  umap: "Groups like t-SNE but keeps more of the overall shape. Good for large sets.",
};

export interface Sample {
  label: string;
  items: [string, string][];
}

export const SAMPLES: Record<string, Sample> = {
  tech: {
    label: "Tech roles and tools",
    items: [
      ["developer", "role"],
      ["software engineer", "role"],
      ["devops engineer", "role"],
      ["site reliability engineer", "role"],
      ["data scientist", "role"],
      ["frontend developer", "role"],
      ["docker", "tool"],
      ["kubernetes", "tool"],
      ["terraform", "tool"],
      ["jenkins", "tool"],
      ["prometheus", "tool"],
      ["CI/CD pipeline", "practice"],
      ["infrastructure as code", "practice"],
      ["continuous deployment", "practice"],
      ["monitoring and alerting", "practice"],
      ["code review", "practice"],
      ["unit testing", "practice"],
    ],
  },
  animals: {
    label: "Animals and vehicles",
    items: [
      ["cat", "animal"],
      ["dog", "animal"],
      ["horse", "animal"],
      ["elephant", "animal"],
      ["tiger", "animal"],
      ["rabbit", "animal"],
      ["eagle", "animal"],
      ["dolphin", "animal"],
      ["car", "vehicle"],
      ["bus", "vehicle"],
      ["bicycle", "vehicle"],
      ["truck", "vehicle"],
      ["motorcycle", "vehicle"],
      ["airplane", "vehicle"],
      ["train", "vehicle"],
      ["boat", "vehicle"],
    ],
  },
  topics: {
    label: "Sentences on four topics",
    items: [
      ["Simmer the tomatoes with garlic for twenty minutes", "cooking"],
      ["Knead the dough until it is smooth and elastic", "cooking"],
      ["Season the soup with salt and fresh herbs", "cooking"],
      ["Roast the vegetables at a high temperature", "cooking"],
      ["The striker scored in the final minute of the match", "sports"],
      ["She trained for months before the marathon", "sports"],
      ["The team lost the championship on penalties", "sports"],
      ["He broke the national record in the 100 metres", "sports"],
      ["The function returns null when the list is empty", "programming"],
      ["We moved the API to a serverless backend", "programming"],
      ["Fix the memory leak before the next release", "programming"],
      ["Write a unit test for the login flow", "programming"],
      ["Interest rates rose for the third time this year", "finance"],
      ["The company reported strong quarterly earnings", "finance"],
      ["Diversify your portfolio to reduce risk", "finance"],
      ["The stock fell after the merger was cancelled", "finance"],
    ],
  },
  multi: {
    label: "Same meaning, four languages",
    items: [
      ["The weather is nice today", "weather"],
      ["आज मौसम अच्छा है", "weather"],
      ["Il fait beau aujourd'hui", "weather"],
      ["Hoy hace buen tiempo", "weather"],
      ["I love reading books", "reading"],
      ["मुझे किताबें पढ़ना बहुत पसंद है", "reading"],
      ["J'adore lire des livres", "reading"],
      ["Me encanta leer libros", "reading"],
      ["Where is the train station?", "station"],
      ["रेलवे स्टेशन कहाँ है?", "station"],
      ["Où est la gare ?", "station"],
      ["¿Dónde está la estación de tren?", "station"],
      ["My phone battery is dead", "battery"],
      ["मेरे फ़ोन की बैटरी ख़त्म हो गई है", "battery"],
      ["La batterie de mon téléphone est vide", "battery"],
      ["Mi teléfono se quedó sin batería", "battery"],
    ],
  },
  apple: {
    label: "Apple: fruit or company?",
    items: [
      ["apple pie recipe", "fruit"],
      ["banana smoothie", "fruit"],
      ["fresh oranges at the market", "fruit"],
      ["how to grow mango trees", "fruit"],
      ["Apple releases a new iPhone", "tech"],
      ["Microsoft Windows update", "tech"],
      ["Google search algorithm", "tech"],
      ["Apple stock price today", "tech"],
      ["apple", ""],
      ["orange", ""],
    ],
  },
};
