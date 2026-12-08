/* biome-ignore-all lint/style/noNonNullAssertion: typed-array and index reads are bounded by the loop counters and sizes of the same function */
// Numeric core of the embedding playground. Pure functions over typed arrays,
// so the same code runs in the worker and in unit tests.

export type Metric = "cosine" | "dot" | "euclidean";
export type Method = "pca" | "tsne" | "umap";

/** Seeded PRNG (mulberry32), so layouts and clusters are repeatable. */
export function mulberry(seed: number): () => number {
  let a = seed | 0;
  return () => {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

export function normalize(v: Float32Array): Float32Array {
  let s = 0;
  for (let i = 0; i < v.length; i++) s += v[i]! * v[i]!;
  s = Math.sqrt(s);
  if (!s) return v;
  const o = new Float32Array(v.length);
  for (let i = 0; i < v.length; i++) o[i] = v[i]! / s;
  return o;
}

/** Cosine similarity matrix (n x n). `unit` holds unit-length rows of width d. */
export function computeSim(unit: Float32Array, n: number, d: number): Float32Array {
  const sim = new Float32Array(n * n);
  for (let i = 0; i < n; i++) {
    const oi = i * d;
    sim[i * n + i] = 1;
    for (let j = i + 1; j < n; j++) {
      const oj = j * d;
      let s = 0;
      for (let k = 0; k < d; k++) s += unit[oi + k]! * unit[oj + k]!;
      sim[i * n + j] = s;
      sim[j * n + i] = s;
    }
  }
  return sim;
}

/** Matrix for the chosen metric. Cosine reuses the similarity matrix; the others use raw vectors. */
export function metricMatrix(
  metric: Metric,
  sim: Float32Array,
  raw: Float32Array,
  n: number,
  d: number,
): Float32Array {
  if (metric === "cosine") return sim.slice();
  const m = new Float32Array(n * n);
  for (let i = 0; i < n; i++) {
    const oi = i * d;
    for (let j = i; j < n; j++) {
      const oj = j * d;
      let s = 0;
      if (metric === "dot") {
        for (let k = 0; k < d; k++) s += raw[oi + k]! * raw[oj + k]!;
      } else {
        for (let k = 0; k < d; k++) {
          const x = raw[oi + k]! - raw[oj + k]!;
          s += x * x;
        }
        s = Math.sqrt(s);
      }
      m[i * n + j] = s;
      m[j * n + i] = s;
    }
  }
  return m;
}

export interface PcaResult {
  coords: Float64Array;
  explained: number[];
}

/**
 * PCA through the double-centred Gram matrix (equal to cosine similarity for unit
 * vectors). Power iteration with deflation. Also reports each axis's share of variance.
 */
export function pca(sim: Float32Array, n: number, dims: number): PcaResult {
  const coords = new Float64Array(n * dims);
  if (n < 2) return { coords, explained: [] };
  const r = new Float64Array(n);
  let m = 0;
  for (let i = 0; i < n; i++) {
    let s = 0;
    for (let j = 0; j < n; j++) s += sim[i * n + j]!;
    r[i] = s / n;
    m += r[i]!;
  }
  m /= n;
  const G = new Float64Array(n * n);
  let trace = 0;
  for (let i = 0; i < n; i++)
    for (let j = 0; j < n; j++) G[i * n + j] = sim[i * n + j]! - r[i]! - r[j]! + m;
  for (let i = 0; i < n; i++) trace += G[i * n + i]!;

  const rand = mulberry(7);
  const vecs: Float64Array[] = [];
  const vals: number[] = [];
  for (let c = 0; c < dims; c++) {
    const v = new Float64Array(n);
    for (let i = 0; i < n; i++) v[i] = rand() - 0.5;
    let nv = 0;
    for (let i = 0; i < n; i++) nv += v[i]! * v[i]!;
    nv = Math.sqrt(nv) || 1;
    for (let i = 0; i < n; i++) v[i]! /= nv;
    let lambda = 0;
    const w = new Float64Array(n);
    for (let it = 0; it < 300; it++) {
      for (let i = 0; i < n; i++) {
        let s = 0;
        const o = i * n;
        for (let j = 0; j < n; j++) s += G[o + j]! * v[j]!;
        w[i] = s;
      }
      for (let k = 0; k < c; k++) {
        let dot = 0;
        for (let i = 0; i < n; i++) dot += vecs[k]![i]! * v[i]!;
        for (let i = 0; i < n; i++) w[i]! -= vals[k]! * dot * vecs[k]![i]!;
      }
      lambda = 0;
      for (let i = 0; i < n; i++) lambda += v[i]! * w[i]!;
      let nw = 0;
      for (let i = 0; i < n; i++) nw += w[i]! * w[i]!;
      nw = Math.sqrt(nw);
      if (nw < 1e-12) break;
      let diff = 0;
      for (let i = 0; i < n; i++) {
        const x = w[i]! / nw;
        diff += Math.abs(x - v[i]!);
        v[i] = x;
      }
      if (diff < 1e-10) break;
    }
    lambda = Math.max(lambda, 0);
    vecs.push(v);
    vals.push(lambda);
    const sq = Math.sqrt(lambda);
    for (let i = 0; i < n; i++) coords[i * dims + c] = v[i]! * sq;
  }
  return { coords, explained: vals.map((l) => (trace > 0 ? l / trace : 0)) };
}

/**
 * Exact t-SNE with a PCA start, so runs are repeatable. `post` receives the
 * current embedding every few iterations for progressive drawing.
 */
export function tsne(
  sim: Float32Array,
  n: number,
  perp: number,
  iters: number,
  post: (Y: Float64Array, frac: number) => void,
): Float64Array {
  const Dm = new Float64Array(n * n);
  for (let i = 0; i < n * n; i++) Dm[i] = Math.max(0, 2 - 2 * sim[i]!);
  const P = new Float64Array(n * n);
  const row = new Float64Array(n);
  const logU = Math.log(perp);
  for (let i = 0; i < n; i++) {
    let dmin = Number.POSITIVE_INFINITY;
    for (let j = 0; j < n; j++) if (j !== i && Dm[i * n + j]! < dmin) dmin = Dm[i * n + j]!;
    let beta = 1;
    let lo = Number.NEGATIVE_INFINITY;
    let hi = Number.POSITIVE_INFINITY;
    for (let t = 0; t < 100; t++) {
      let sum = 0;
      let dsum = 0;
      for (let j = 0; j < n; j++) {
        if (j === i) {
          row[j] = 0;
          continue;
        }
        const d = Dm[i * n + j]! - dmin;
        const v = Math.exp(-d * beta);
        row[j] = v;
        sum += v;
        dsum += d * v;
      }
      const H = Math.log(sum) + (beta * dsum) / sum;
      const diff = H - logU;
      if (Math.abs(diff) < 1e-5) break;
      if (diff > 0) {
        lo = beta;
        beta = hi === Number.POSITIVE_INFINITY ? beta * 2 : (beta + hi) / 2;
      } else {
        hi = beta;
        beta = lo === Number.NEGATIVE_INFINITY ? beta / 2 : (beta + lo) / 2;
      }
    }
    let sum = 0;
    for (let j = 0; j < n; j++) sum += row[j]!;
    for (let j = 0; j < n; j++) P[i * n + j] = row[j]! / (sum || 1);
  }
  const Ps = new Float64Array(n * n);
  for (let i = 0; i < n; i++)
    for (let j = 0; j < n; j++)
      if (i !== j) Ps[i * n + j] = Math.max((P[i * n + j]! + P[j * n + i]!) / (2 * n), 1e-12);

  const init = pca(sim, n, 2).coords;
  let sd = 0;
  for (let i = 0; i < n; i++) sd += init[2 * i]! * init[2 * i]!;
  sd = Math.sqrt(sd / n) || 1;
  const rand = mulberry(42);
  const Y = new Float64Array(n * 2);
  for (let i = 0; i < n * 2; i++) Y[i] = (init[i]! / sd) * 1e-4 + (rand() - 0.5) * 1e-6;

  const lr = Math.max(n / 12 / 4, 50);
  const gains = new Float64Array(n * 2).fill(1);
  const upd = new Float64Array(n * 2);
  const grad = new Float64Array(n * 2);
  const Q = new Float64Array(n * n);
  const early = Math.min(250, Math.floor(iters / 4));
  for (let it = 0; it < iters; it++) {
    const ex = it < early ? 12 : 1;
    const mom = it < early ? 0.5 : 0.8;
    let sumQ = 0;
    for (let i = 0; i < n; i++)
      for (let j = i + 1; j < n; j++) {
        const dx = Y[2 * i]! - Y[2 * j]!;
        const dy = Y[2 * i + 1]! - Y[2 * j + 1]!;
        const q = 1 / (1 + dx * dx + dy * dy);
        Q[i * n + j] = q;
        Q[j * n + i] = q;
        sumQ += 2 * q;
      }
    for (let i = 0; i < n; i++) {
      let gx = 0;
      let gy = 0;
      for (let j = 0; j < n; j++) {
        if (j === i) continue;
        const q = Q[i * n + j]!;
        const mm = (ex * Ps[i * n + j]! - q / sumQ) * q;
        gx += mm * (Y[2 * i]! - Y[2 * j]!);
        gy += mm * (Y[2 * i + 1]! - Y[2 * j + 1]!);
      }
      grad[2 * i] = 4 * gx;
      grad[2 * i + 1] = 4 * gy;
    }
    for (let d = 0; d < n * 2; d++) {
      const g = grad[d]!;
      gains[d] = Math.sign(g) !== Math.sign(upd[d]!) ? gains[d]! + 0.2 : gains[d]! * 0.8;
      if (gains[d]! < 0.01) gains[d] = 0.01;
      upd[d] = mom * upd[d]! - lr * gains[d]! * g;
      Y[d]! += upd[d]!;
    }
    let cx = 0;
    let cy = 0;
    for (let i = 0; i < n; i++) {
      cx += Y[2 * i]!;
      cy += Y[2 * i + 1]!;
    }
    cx /= n;
    cy /= n;
    for (let i = 0; i < n; i++) {
      Y[2 * i]! -= cx;
      Y[2 * i + 1]! -= cy;
    }
    if (it % 10 === 0 || it === iters - 1) post(Y, (it + 1) / iters);
  }
  return Y;
}

/** Spherical k-means with k-means++ seeding. Labels are renumbered by first appearance. */
export function kmeans(
  unit: Float32Array,
  sim: Float32Array,
  n: number,
  d: number,
  k: number,
  seed: number,
): Int32Array {
  k = Math.max(1, Math.min(k, n));
  const labels = new Int32Array(n).fill(-1);
  if (!n) return labels;
  const rand = mulberry(seed);
  const chosen = [Math.floor(rand() * n)];
  const dist = new Float64Array(n).fill(Number.POSITIVE_INFINITY);
  for (let c = 1; c < k; c++) {
    const last = chosen[c - 1]!;
    let tot = 0;
    for (let i = 0; i < n; i++) {
      const dd = Math.max(0, 1 - sim[i * n + last]!);
      if (dd < dist[i]!) dist[i] = dd;
      tot += dist[i]! * dist[i]!;
    }
    let pick = Math.floor(rand() * n);
    if (tot > 0) {
      let r = rand() * tot;
      for (let i = 0; i < n; i++) {
        r -= dist[i]! * dist[i]!;
        if (r <= 0) {
          pick = i;
          break;
        }
      }
    }
    chosen.push(pick);
  }
  const C = new Float64Array(k * d);
  chosen.forEach((p, c) => {
    for (let x = 0; x < d; x++) C[c * d + x] = unit[p * d + x]!;
  });
  const counts = new Int32Array(k);
  for (let iter = 0; iter < 60; iter++) {
    let changed = false;
    for (let i = 0; i < n; i++) {
      let best = 0;
      let bs = Number.NEGATIVE_INFINITY;
      for (let c = 0; c < k; c++) {
        let s = 0;
        for (let x = 0; x < d; x++) s += unit[i * d + x]! * C[c * d + x]!;
        if (s > bs) {
          bs = s;
          best = c;
        }
      }
      if (labels[i] !== best) {
        labels[i] = best;
        changed = true;
      }
    }
    if (!changed) break;
    C.fill(0);
    counts.fill(0);
    for (let i = 0; i < n; i++) {
      const c = labels[i]!;
      counts[c]! += 1;
      for (let x = 0; x < d; x++) C[c * d + x]! += unit[i * d + x]!;
    }
    for (let c = 0; c < k; c++) {
      if (!counts[c]) {
        const p = Math.floor(rand() * n);
        for (let x = 0; x < d; x++) C[c * d + x] = unit[p * d + x]!;
        continue;
      }
      let nn = 0;
      for (let x = 0; x < d; x++) nn += C[c * d + x]! * C[c * d + x]!;
      nn = Math.sqrt(nn) || 1;
      for (let x = 0; x < d; x++) C[c * d + x]! /= nn;
    }
  }
  const remap = new Map<number, number>();
  const out = new Int32Array(n);
  for (let i = 0; i < n; i++) {
    if (!remap.has(labels[i]!)) remap.set(labels[i]!, remap.size);
    out[i] = remap.get(labels[i]!) ?? 0;
  }
  return out;
}
