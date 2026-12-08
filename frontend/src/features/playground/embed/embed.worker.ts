/// <reference lib="webworker" />
// Heavy embedding work runs here, off the main thread: similarity, the metric
// matrix, PCA, t-SNE, UMAP and k-means. The page terminates the worker when a
// new layout starts, so a job never has to check whether it was superseded.

import { UMAP } from "umap-js";
import {
  computeSim,
  kmeans,
  type Method,
  type Metric,
  metricMatrix,
  mulberry,
  pca,
  tsne,
} from "./embed-math";

export type WorkerIn =
  | {
      type: "layout";
      jobId: number;
      n: number;
      d: number;
      unit: Float32Array;
      raw: Float32Array;
      metric: Metric;
      method: Method;
      perplexity: number;
      nNeighbors: number;
      iters: number;
      clusterK: number;
    }
  | { type: "metric"; jobId: number; metric: Metric }
  | { type: "cluster"; jobId: number; k: number };

export type LayoutInfo = {
  method: Method;
  small?: boolean;
  fallback?: boolean;
  explained?: number[];
};

export type WorkerOut =
  | { type: "sim"; jobId: number; sim: Float32Array }
  | { type: "metric"; jobId: number; metric: Metric; m: Float32Array }
  | { type: "clusters"; jobId: number; labels: Int32Array }
  | { type: "progress"; jobId: number; coords: Float32Array; frac: number }
  | { type: "done"; jobId: number; coords: Float32Array; info: LayoutInfo }
  | { type: "error"; jobId: number; message: string };

const scope = self as unknown as DedicatedWorkerGlobalScope;
let U: Float32Array = new Float32Array(0);
let R: Float32Array = new Float32Array(0);
let N = 0;
let D = 0;
let SIM: Float32Array | null = null;

const post = (msg: WorkerOut, transfer: Transferable[] = []) => scope.postMessage(msg, transfer);

function umapLayout(
  k: number,
  progress: (coords: Float64Array, frac: number) => void,
): Float64Array {
  const X: number[][] = [];
  for (let i = 0; i < N; i++) X.push(Array.from(U.subarray(i * D, (i + 1) * D)));
  const u = new UMAP({ nComponents: 2, nNeighbors: k, minDist: 0.1, random: mulberry(42) });
  const epochs = u.initializeFit(X);
  for (let e = 0; e < epochs; e++) {
    u.step();
    if (e % 20 === 0) progress(flat(u.getEmbedding()), e / epochs);
  }
  return flat(u.getEmbedding());
}

function flat(emb: number[][]): Float64Array {
  const out = new Float64Array(emb.length * 2);
  emb.forEach((p, i) => {
    out[2 * i] = p[0] ?? 0;
    out[2 * i + 1] = p[1] ?? 0;
  });
  return out;
}

scope.onmessage = (e: MessageEvent<WorkerIn>) => {
  const m = e.data;
  try {
    if (m.type === "layout") {
      U = m.unit;
      R = m.raw;
      N = m.n;
      D = m.d;
      const sim = computeSim(U, N, D);
      SIM = sim;
      post({ type: "sim", jobId: m.jobId, sim: sim.slice() });
      post({
        type: "metric",
        jobId: m.jobId,
        metric: m.metric,
        m: metricMatrix(m.metric, sim, R, N, D),
      });
      post({ type: "clusters", jobId: m.jobId, labels: kmeans(U, sim, N, D, m.clusterK, 42) });

      const progress = (Y: Float64Array, frac: number) =>
        post({ type: "progress", jobId: m.jobId, coords: Float32Array.from(Y), frac }, []);
      const info: LayoutInfo = { method: m.method };
      let coords: Float64Array | null = null;
      if (N < 4 && m.method !== "pca") {
        info.small = true;
      } else if (m.method === "tsne") {
        coords = tsne(sim, N, m.perplexity, m.iters, (Y, frac) => progress(Y, frac));
      } else if (m.method === "umap") {
        try {
          coords = umapLayout(m.nNeighbors, progress);
        } catch {
          info.fallback = true;
        }
      }
      if (!coords) {
        const r = pca(sim, N, 2);
        coords = r.coords;
        info.explained = r.explained;
      }
      post({ type: "done", jobId: m.jobId, coords: Float32Array.from(coords), info });
    } else if (m.type === "metric" && SIM) {
      post({
        type: "metric",
        jobId: m.jobId,
        metric: m.metric,
        m: metricMatrix(m.metric, SIM, R, N, D),
      });
    } else if (m.type === "cluster" && SIM) {
      post({ type: "clusters", jobId: m.jobId, labels: kmeans(U, SIM, N, D, m.k, 42) });
    }
  } catch (err) {
    post({ type: "error", jobId: m.jobId, message: String((err as Error)?.message ?? err) });
  }
};
