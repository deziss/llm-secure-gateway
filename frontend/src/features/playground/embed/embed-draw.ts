/* biome-ignore-all lint/style/noNonNullAssertion: typed-array and index reads are bounded by the loop counters and sizes of the same function */
// Canvas drawing for the embedding playground: the 2D map and the similarity
// matrix. Pure with respect to React: callers pass everything in.

import {
  type Edge,
  formatScore,
  type LabelMode,
  type Layout,
  type Point,
  scoreAt,
} from "./embed-logic";
import type { Metric } from "./embed-math";

export interface Theme {
  dark: boolean;
  bg: string;
  ink: string;
  muted: string;
  grid: string;
  halo: string;
  line: (alpha: number) => string;
  /** Matrix colour ramp stops as [r, g, b]. */
  ramp: number[][];
}

export interface View {
  s: number;
  x: number;
  y: number;
}

export interface Pos {
  x: number;
  y: number;
}

export const INITIAL_VIEW: View = { s: 1, x: 0, y: 0 };

export function baseScale(W: number, H: number): number {
  return (Math.min(W, H) / 2) * 0.82;
}

export function toScreen(wx: number, wy: number, W: number, H: number, v: View): [number, number] {
  const b = baseScale(W, H) * v.s;
  return [W / 2 + v.x + wx * b, H / 2 + v.y - wy * b];
}

export function toWorld(sx: number, sy: number, W: number, H: number, v: View): [number, number] {
  const b = baseScale(W, H) * v.s;
  return [(sx - W / 2 - v.x) / b, -(sy - H / 2 - v.y) / b];
}

export interface MapScene {
  W: number;
  H: number;
  dpr: number;
  view: View;
  theme: Theme;
  points: Point[];
  positions: Map<number, Pos>;
  layout: Layout | null;
  edges: Edge[];
  edgeRange: { min: number; max: number };
  metric: Metric;
  pinned: number | null;
  /** The pinned point's closest matches, as scored in the selected metric. */
  pinnedNeighbors: { id: number; s: number }[];
  hover: number | null;
  highlight: Set<number> | null;
  colorOf: (p: Point) => string;
  pointSize: number;
  labelMode: LabelMode;
  edgeScores: boolean;
}

export type ScreenMap = Map<number, [number, number]>;

/** Draws the map and returns the screen position of every point (for hit testing). */
export function drawMap(c: CanvasRenderingContext2D, sc: MapScene): ScreenMap {
  const { W, H, view, theme } = sc;
  c.setTransform(sc.dpr, 0, 0, sc.dpr, 0, 0);
  c.fillStyle = theme.bg;
  c.fillRect(0, 0, W, H);

  let g = 64 * view.s;
  while (g < 32) g *= 2;
  while (g > 128) g /= 2;
  const ox = (((W / 2 + view.x) % g) + g) % g;
  const oy = (((H / 2 + view.y) % g) + g) % g;
  c.strokeStyle = theme.grid;
  c.lineWidth = 1;
  c.beginPath();
  for (let x = ox; x < W; x += g) {
    c.moveTo(Math.round(x) + 0.5, 0);
    c.lineTo(Math.round(x) + 0.5, H);
  }
  for (let y = oy; y < H; y += g) {
    c.moveTo(0, Math.round(y) + 0.5);
    c.lineTo(W, Math.round(y) + 0.5);
  }
  c.stroke();

  const screen: ScreenMap = new Map();
  for (const p of sc.points) {
    const q = sc.positions.get(p.id);
    if (q) screen.set(p.id, toScreen(q.x, q.y, W, H, view));
  }

  const { layout: L, pinned, highlight: hl, hover } = sc;
  const focus: Set<number> | null =
    pinned !== null ? new Set([pinned, ...sc.pinnedNeighbors.map((n) => n.id)]) : null;
  if (focus && L)
    for (const e of sc.edges) {
      const a = L.ids[e.a]!;
      const b = L.ids[e.b]!;
      if (a === pinned) focus.add(b);
      else if (b === pinned) focus.add(a);
    }
  const dimOthers = focus !== null || hl !== null;

  const scoreLabels: [number, number, number, boolean][] = [];
  if (L && sc.edges.length) {
    const { min, max } = sc.edgeRange;
    const showAll = sc.edgeScores && sc.edges.length <= 200;
    for (const e of sc.edges) {
      const a = L.ids[e.a]!;
      const b = L.ids[e.b]!;
      const pa = screen.get(a);
      const pb = screen.get(b);
      if (!pa || !pb) continue;
      const t = max > min ? (e.s - min) / (max - min) : 1;
      const involved = pinned !== null && (a === pinned || b === pinned);
      if (involved) {
        c.strokeStyle = `rgba(22,163,74,${0.55 + 0.4 * t})`;
        c.lineWidth = 1.4 + 1.6 * t;
      } else {
        c.strokeStyle = theme.line((0.1 + 0.4 * t) * (dimOthers ? 0.35 : 1));
        c.lineWidth = 0.6 + 1.3 * t;
      }
      c.beginPath();
      c.moveTo(pa[0], pa[1]);
      c.lineTo(pb[0], pb[1]);
      c.stroke();
      if (involved || showAll)
        scoreLabels.push([(pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2, e.m, involved]);
    }
  }
  // A pinned point always gets dashed lines to its top matches.
  if (pinned !== null && screen.has(pinned)) {
    const pp = screen.get(pinned) as [number, number];
    for (const nb of sc.pinnedNeighbors) {
      const q = screen.get(nb.id);
      if (!q) continue;
      const already = scoreLabels.some(
        (s) =>
          s[3] &&
          Math.abs(s[0] - (pp[0] + q[0]) / 2) < 0.5 &&
          Math.abs(s[1] - (pp[1] + q[1]) / 2) < 0.5,
      );
      if (already) continue;
      c.setLineDash([4, 4]);
      c.strokeStyle = "rgba(22,163,74,0.55)";
      c.lineWidth = 1.2;
      c.beginPath();
      c.moveTo(pp[0], pp[1]);
      c.lineTo(q[0], q[1]);
      c.stroke();
      c.setLineDash([]);
      scoreLabels.push([(pp[0] + q[0]) / 2, (pp[1] + q[1]) / 2, nb.s, true]);
    }
  }

  const r = sc.pointSize;
  const order = sc.points.filter((p) => screen.has(p.id));
  const rank = (p: Point) =>
    p.id === pinned || p.id === hover
      ? 2
      : (focus?.has(p.id) ?? false) || (hl?.has(p.id) ?? false)
        ? 1
        : 0;
  if (dimOthers || hover !== null) order.sort((a, b) => rank(a) - rank(b));
  for (const p of order) {
    const [x, y] = screen.get(p.id) as [number, number];
    const col = sc.colorOf(p);
    const faded = (hl !== null && !hl.has(p.id)) || (focus !== null && !focus.has(p.id));
    c.globalAlpha = faded ? 0.22 : 1;
    if (!faded) {
      c.fillStyle = `${col}2E`;
      c.beginPath();
      c.arc(x, y, r + 4, 0, Math.PI * 2);
      c.fill();
    }
    c.fillStyle = col;
    c.beginPath();
    c.arc(x, y, r, 0, Math.PI * 2);
    c.fill();
    c.globalAlpha = 1;
    if (p.id === pinned) {
      c.strokeStyle = theme.ink;
      c.lineWidth = 2;
      c.beginPath();
      c.arc(x, y, r + 4, 0, Math.PI * 2);
      c.stroke();
    } else if (p.id === hover) {
      c.strokeStyle = theme.muted;
      c.lineWidth = 1.5;
      c.beginPath();
      c.arc(x, y, r + 3, 0, Math.PI * 2);
      c.stroke();
    } else if (hl?.has(p.id)) {
      c.strokeStyle = "#16A34A";
      c.lineWidth = 2;
      c.beginPath();
      c.arc(x, y, r + 4, 0, Math.PI * 2);
      c.stroke();
    }
  }

  if (scoreLabels.length) {
    c.font = "700 11px system-ui, sans-serif";
    c.textAlign = "center";
    c.textBaseline = "middle";
    for (const [x, y, s, inv] of scoreLabels) {
      const txt = sc.metric === "cosine" ? s.toFixed(2) : formatScore(s, sc.metric);
      const w = c.measureText(txt).width + 10;
      c.fillStyle = inv
        ? "rgba(3,36,26,.92)"
        : theme.dark
          ? "rgba(9,15,30,.88)"
          : "rgba(255,255,255,.92)";
      roundRect(c, x - w / 2, y - 9, w, 18, 5);
      c.fill();
      c.fillStyle = inv ? "#22C55E" : theme.ink;
      c.fillText(txt, x, y + 0.5);
    }
  }

  if (sc.labelMode !== "none" || hover !== null || pinned !== null) {
    const n = sc.points.length;
    const showAll =
      sc.labelMode === "all" || (sc.labelMode === "auto" && n <= Math.max(60, 60 * view.s));
    c.font = "600 12px system-ui, sans-serif";
    c.textAlign = "left";
    c.textBaseline = "middle";
    c.lineJoin = "round";
    for (const p of order) {
      const special =
        p.id === hover ||
        p.id === pinned ||
        (focus?.has(p.id) ?? false) ||
        (hl?.has(p.id) ?? false);
      if (!(special || (showAll && sc.labelMode !== "none"))) continue;
      const [x, y] = screen.get(p.id) as [number, number];
      const faded = (hl !== null && !hl.has(p.id)) || (focus !== null && !focus.has(p.id));
      const txt = p.text.length > 30 ? `${p.text.slice(0, 29)}…` : p.text;
      c.globalAlpha = faded ? 0.3 : 1;
      c.strokeStyle = theme.halo;
      c.lineWidth = 4;
      c.strokeText(txt, x + r + 6, y);
      c.fillStyle = theme.dark ? sc.colorOf(p) : theme.ink;
      c.fillText(txt, x + r + 6, y);
    }
    c.globalAlpha = 1;
  }
  return screen;
}

function roundRect(
  c: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  r: number,
) {
  c.beginPath();
  c.moveTo(x + r, y);
  c.arcTo(x + w, y, x + w, y + h, r);
  c.arcTo(x + w, y + h, x, y + h, r);
  c.arcTo(x, y + h, x, y, r);
  c.arcTo(x, y, x + w, y, r);
  c.closePath();
}

/** The point under the cursor, if any (closest within pointSize + 5 px). */
export function hitTest(
  screen: ScreenMap,
  mx: number,
  my: number,
  pointSize: number,
): number | null {
  let best: number | null = null;
  let bd = Math.max(pointSize + 5, 10) ** 2;
  for (const [id, [x, y]] of screen) {
    const d = (x - mx) ** 2 + (y - my) ** 2;
    if (d < bd) {
      bd = d;
      best = id;
    }
  }
  return best;
}

export interface HeatScene {
  W: number;
  H: number;
  dpr: number;
  layout: Layout | null;
  order: number[];
  metric: Metric;
  theme: Theme;
  labelOf: (layoutIndex: number) => string;
}

export interface HeatGeometry {
  left: number;
  top: number;
  cell: number;
  n: number;
  min: number;
  max: number;
  inverted: boolean;
}

const cmap = (t: number, ramp: number[][]): [number, number, number] => {
  const x = Math.max(0, Math.min(1, t)) * (ramp.length - 1);
  const i = Math.min(ramp.length - 2, Math.floor(x));
  const f = x - i;
  const a = ramp[i]!;
  const b = ramp[i + 1]!;
  return [a[0]! + (b[0]! - a[0]!) * f, a[1]! + (b[1]! - a[1]!) * f, a[2]! + (b[2]! - a[2]!) * f];
};

/** Draws the similarity matrix. Returns geometry for hover and click, or null when there is nothing to draw. */
export function drawHeatmap(
  c: CanvasRenderingContext2D,
  sc: HeatScene,
  textFor: (layoutIndex: number, score: number) => string,
): HeatGeometry | null {
  const { W, H, dpr, theme, layout: L, order, metric } = sc;
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.fillStyle = theme.bg;
  c.fillRect(0, 0, W, H);
  const n = order.length;
  if (!L || n < 2) {
    c.fillStyle = theme.muted;
    c.font = "600 14px system-ui, sans-serif";
    c.textAlign = "center";
    c.fillText(
      n < 2 ? "Embed at least two points to compare them here." : "Calculating…",
      W / 2,
      H / 2,
    );
    return null;
  }
  const inv = metric === "euclidean";
  let min = Number.POSITIVE_INFINITY;
  let max = Number.NEGATIVE_INFINITY;
  for (const i of order)
    for (const j of order)
      if (i !== j) {
        const v = scoreAt(L, i, j, metric);
        if (v < min) min = v;
        if (v > max) max = v;
      }
  if (!(max > min)) min = max - 1;
  const norm = (v: number) => {
    const t = (v - min) / (max - min);
    return inv ? 1 - t : t;
  };
  const labels = n <= 40;
  const left = labels ? Math.min(170, W * 0.28) : 20;
  const top = labels ? 120 : 20;
  const size = Math.max(40, Math.min(W - left - 20, H - top - 20));
  const cell = size / n;

  const off = document.createElement("canvas");
  off.width = n;
  off.height = n;
  const octx = off.getContext("2d");
  if (octx) {
    const img = octx.createImageData(n, n);
    for (let a = 0; a < n; a++)
      for (let b = 0; b < n; b++) {
        const t = a === b ? 1 : norm(scoreAt(L, order[a]!, order[b]!, metric));
        const [R, G, B] = cmap(t, theme.ramp);
        const o = (a * n + b) * 4;
        img.data[o] = R;
        img.data[o + 1] = G;
        img.data[o + 2] = B;
        img.data[o + 3] = 255;
      }
    octx.putImageData(img, 0, 0);
    c.imageSmoothingEnabled = false;
    c.drawImage(off, left, top, size, size);
  }

  if (labels) {
    c.font = "600 11px system-ui, sans-serif";
    c.fillStyle = theme.ink;
    c.textAlign = "right";
    c.textBaseline = "middle";
    order.forEach((i, a) => {
      c.fillText(sc.labelOf(i), left - 8, top + (a + 0.5) * cell);
    });
    c.textAlign = "left";
    order.forEach((i, a) => {
      c.save();
      c.translate(left + (a + 0.5) * cell, top - 8);
      c.rotate(-Math.PI / 4);
      c.fillText(sc.labelOf(i).slice(0, 18), 0, 0);
      c.restore();
    });
    if (cell >= 26) {
      c.font = "700 10px system-ui, sans-serif";
      c.textAlign = "center";
      for (let a = 0; a < n; a++)
        for (let b = 0; b < n; b++) {
          if (a === b) continue;
          const v = scoreAt(L, order[a]!, order[b]!, metric);
          const t = norm(v);
          c.fillStyle = t > 0.6 ? (theme.dark ? "#03241A" : "#FFFFFF") : theme.ink;
          c.fillText(textFor(order[a]!, v), left + (b + 0.5) * cell, top + (a + 0.5) * cell);
        }
    }
  }
  return { left, top, cell, n, min, max, inverted: inv };
}

function hexRgb(value: string, fallback: [number, number, number]): [number, number, number] {
  const raw = value.trim().replace(/^#/, "");
  const full =
    raw.length === 3
      ? raw
          .split("")
          .map((ch) => ch + ch)
          .join("")
      : raw;
  if (!/^[0-9a-f]{6}$/i.test(full)) return fallback;
  return [
    parseInt(full.slice(0, 2), 16),
    parseInt(full.slice(2, 4), 16),
    parseInt(full.slice(4, 6), 16),
  ];
}

/** Reads the app's colour tokens. Canvas cannot use CSS variables, so the values are resolved here. */
export function readTheme(): Theme {
  const cs = getComputedStyle(document.documentElement);
  const token = (name: string, fallback: string) =>
    hexRgb(cs.getPropertyValue(name), hexRgb(fallback, [128, 128, 128]));
  const dark = document.documentElement.classList.contains("dark");
  const raised = token("--surface-raised", "#ffffff");
  const ink = token("--ink", "#16181b");
  const muted = token("--ink-muted", "#55585d");
  const css = (c: [number, number, number], a?: number) =>
    a === undefined ? `rgb(${c.join(",")})` : `rgba(${c.join(",")},${a})`;
  return {
    dark,
    bg: css(raised),
    ink: css(ink),
    muted: css(muted),
    grid: css(muted, dark ? 0.06 : 0.09),
    halo: css(raised),
    line: (alpha: number) => css(muted, alpha),
    // Matrix colour ramp: page surface, then amber, green and deep green.
    ramp: [
      raised,
      dark ? [120, 53, 15] : [253, 230, 138],
      dark ? [34, 197, 94] : [22, 163, 74],
      dark ? [187, 247, 208] : [20, 83, 45],
    ],
  };
}
