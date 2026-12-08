// IndexedDB store for the embedding playground. The database name and store
// layout match the legacy page, so an existing vector cache and session carry over.
//   cache:   key "<provider|model>␟<text>" -> Float32Array
//   session: "current" -> { settings (never the key), points, model info }

import type { ColorBy, EdgeMode, LabelMode, Provider, Settings } from "./embed-logic";
import type { Method, Metric } from "./embed-math";

const DB_NAME = "llm-gateway-embeddings";
const DB_VERSION = 2;

let dbPromise: Promise<IDBDatabase> | null = null;

function openDb(): Promise<IDBDatabase> {
  if (!dbPromise) {
    dbPromise = new Promise((resolve, reject) => {
      if (!("indexedDB" in window)) {
        reject(new Error("IndexedDB unavailable"));
        return;
      }
      const req = indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (db.objectStoreNames.contains("vec")) db.deleteObjectStore("vec");
        if (!db.objectStoreNames.contains("cache")) db.createObjectStore("cache");
        if (!db.objectStoreNames.contains("session")) db.createObjectStore("session");
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }
  return dbPromise;
}

/** Storage is optional: every call degrades to "nothing cached" if IndexedDB is unavailable. */
export async function cacheGetMany(keys: string[]): Promise<(Float32Array | undefined)[]> {
  try {
    const db = await openDb();
    return await new Promise((resolve, reject) => {
      const t = db.transaction("cache", "readonly");
      const st = t.objectStore("cache");
      const out: (Float32Array | undefined)[] = new Array(keys.length);
      keys.forEach((k, i) => {
        const r = st.get(k);
        r.onsuccess = () => {
          out[i] = r.result instanceof Float32Array ? r.result : undefined;
        };
      });
      t.oncomplete = () => resolve(out);
      t.onerror = () => reject(t.error);
    });
  } catch {
    return new Array(keys.length);
  }
}

export async function cachePutMany(entries: [string, Float32Array][]): Promise<void> {
  try {
    const db = await openDb();
    await new Promise<void>((resolve, reject) => {
      const t = db.transaction("cache", "readwrite");
      const st = t.objectStore("cache");
      for (const [k, v] of entries) st.put(v, k);
      t.oncomplete = () => resolve();
      t.onerror = () => reject(t.error);
    });
  } catch {
    /* not cached this time */
  }
}

export async function cacheClear(): Promise<void> {
  try {
    const db = await openDb();
    await new Promise<void>((resolve, reject) => {
      const t = db.transaction("cache", "readwrite");
      t.objectStore("cache").clear();
      t.oncomplete = () => resolve();
      t.onerror = () => reject(t.error);
    });
  } catch {
    /* nothing to clear */
  }
}

export interface StoredPoint {
  id: number;
  text: string;
  label: string;
  color: number;
  raw: Float32Array;
}

export interface StoredSession {
  settings: Partial<Settings>;
  modelKey: string | null;
  modelName: string;
  dims: number;
  nextColor: number;
  points: StoredPoint[];
}

export async function saveSession(session: StoredSession): Promise<void> {
  try {
    const db = await openDb();
    await new Promise<void>((resolve, reject) => {
      const t = db.transaction("session", "readwrite");
      t.objectStore("session").put(session, "current");
      t.oncomplete = () => resolve();
      t.onerror = () => reject(t.error);
    });
  } catch {
    /* session is best effort */
  }
}

export async function loadSession(): Promise<StoredSession | null> {
  try {
    const db = await openDb();
    return await new Promise((resolve, reject) => {
      const t = db.transaction("session", "readonly");
      const req = t.objectStore("session").get("current");
      req.onsuccess = () => resolve((req.result as StoredSession | undefined) ?? null);
      t.onerror = () => reject(t.error);
    });
  } catch {
    return null;
  }
}

const PROVIDERS: Provider[] = ["vllm", "ollama", "openai", "demo"];
const METRICS: Metric[] = ["cosine", "dot", "euclidean"];
const METHODS: Method[] = ["pca", "tsne", "umap"];
const EDGE_MODES: EdgeMode[] = ["knn", "threshold", "off"];
const COLOR_BY: ColorBy[] = ["point", "label", "cluster"];
const LABEL_MODES: LabelMode[] = ["auto", "all", "none"];

/** Keeps only known values from a stored settings object, so a stale session cannot break the page. */
export function sanitizeSettings(raw: Partial<Settings> | undefined, base: Settings): Settings {
  const r = raw ?? {};
  const pick = <T extends string>(v: unknown, allowed: T[], fallback: T): T =>
    allowed.includes(v as T) ? (v as T) : fallback;
  const num = (v: unknown, fallback: number) =>
    typeof v === "number" && Number.isFinite(v) ? v : fallback;
  return {
    ...base,
    provider: pick(r.provider, PROVIDERS, base.provider),
    model: typeof r.model === "string" ? r.model : base.model,
    method: pick(r.method, METHODS, base.method),
    perplexity: num(r.perplexity, base.perplexity),
    nNeighbors: num(r.nNeighbors, base.nNeighbors),
    metric: pick(r.metric, METRICS, base.metric),
    edgeMode: pick(r.edgeMode, EDGE_MODES, base.edgeMode),
    k: num(r.k, base.k),
    threshold: num(r.threshold, base.threshold),
    edgeScores: typeof r.edgeScores === "boolean" ? r.edgeScores : base.edgeScores,
    colorBy: pick(r.colorBy, COLOR_BY, base.colorBy),
    clusterK: num(r.clusterK, base.clusterK),
    pointSize: num(r.pointSize, base.pointSize),
    labelMode: pick(r.labelMode, LABEL_MODES, base.labelMode),
    splitLines: typeof r.splitLines === "boolean" ? r.splitLines : base.splitLines,
    hmOrder: pick(r.hmOrder, ["added", "cluster", "label"] as const, base.hmOrder),
    searchMode: pick(r.searchMode, ["meaning", "math"] as const, base.searchMode),
    topN: num(r.topN, base.topN),
  };
}
