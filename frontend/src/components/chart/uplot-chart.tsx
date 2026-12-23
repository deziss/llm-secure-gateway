import { useEffect, useRef, useState } from "react";
import type uPlot from "uplot";
import type { AlignedData, Options } from "uplot";

type UPlotCtor = typeof uPlot;

let uPlotMod: UPlotCtor | null = null;
let uPlotPromise: Promise<UPlotCtor> | null = null;
let cachedBars: uPlot.Series.PathBuilder | undefined;
let cachedSmooth: uPlot.Series.PathBuilder | undefined;

function loadUPlot(): Promise<UPlotCtor> {
  if (uPlotMod) return Promise.resolve(uPlotMod);
  if (!uPlotPromise) {
    uPlotPromise = Promise.all([import("uplot"), import("uplot/dist/uPlot.min.css")])
      .then(([mod]) => {
        uPlotMod = mod.default;
        return mod.default;
      })
      .catch((err) => {
        uPlotPromise = null;
        throw err;
      });
  }
  return uPlotPromise;
}

/** Reads a design token at draw time so charts follow the theme. */
export const token = (name: string) =>
  getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();

/**
 * Converts a CSS color token (`#rgb`, `#rrggbb`, `#rrggbbaa`, `rgb(...)`, or
 * `rgba(...)`) into a Canvas-2D-safe `rgba(r, g, b, alpha)` string.
 */
export function rgbaToken(name: string, alpha: number): string {
  const a = Number.isFinite(alpha) ? Math.min(1, Math.max(0, alpha)) : 1;
  const raw = token(name);
  if (!raw) return `rgba(0, 0, 0, ${a})`;

  const hex = raw.match(/^#([0-9a-f]{3}|[0-9a-f]{6}|[0-9a-f]{8})$/i);
  const h = hex?.[1];
  if (h) {
    if (h.length === 3) {
      const r0 = h.charAt(0);
      const g0 = h.charAt(1);
      const b0 = h.charAt(2);
      const r = Number.parseInt(r0 + r0, 16);
      const g = Number.parseInt(g0 + g0, 16);
      const b = Number.parseInt(b0 + b0, 16);
      return `rgba(${r}, ${g}, ${b}, ${a})`;
    }
    const r = Number.parseInt(h.slice(0, 2), 16);
    const g = Number.parseInt(h.slice(2, 4), 16);
    const b = Number.parseInt(h.slice(4, 6), 16);
    return `rgba(${r}, ${g}, ${b}, ${a})`;
  }

  const rgb = raw.match(
    /^rgba?\(\s*([\d.]+)\s*[,\s]\s*([\d.]+)\s*[,\s]\s*([\d.]+)(?:\s*[,/]\s*[\d.%]+)?\s*\)$/i,
  );
  if (rgb) {
    return `rgba(${Number(rgb[1])}, ${Number(rgb[2])}, ${Number(rgb[3])}, ${a})`;
  }

  return raw;
}

/**
 * Validates and sanitizes uPlot AlignedData:
 * - guarantees a non-empty outer array with aligned series lengths
 * - drops indices where the x-value is non-finite
 * - replaces NaN/Infinity y-values with null
 */
function sanitizeData(raw: AlignedData): AlignedData {
  if (!Array.isArray(raw) || raw.length === 0) {
    return [[], []];
  }
  const xSeries = raw[0];
  if (!xSeries || typeof xSeries.length !== "number") {
    return [[], []];
  }

  const yCount = Math.max(1, raw.length - 1);
  const len = xSeries.length;
  const keepIndices: number[] = [];
  for (let i = 0; i < len; i++) {
    const x = xSeries[i];
    if (typeof x === "number" && Number.isFinite(x)) {
      keepIndices.push(i);
    }
  }

  const cleanX = keepIndices.map((i) => xSeries[i]);
  const cleanYs: (number | null | undefined)[][] = [];
  for (let s = 1; s < raw.length; s++) {
    const col = raw[s];
    const cleanCol: (number | null | undefined)[] = new Array(keepIndices.length);
    for (let k = 0; k < keepIndices.length; k++) {
      const idx = keepIndices[k];
      const v = col && idx !== undefined && idx < col.length ? col[idx] : null;
      cleanCol[k] = typeof v === "number" ? (Number.isFinite(v) ? v : null) : (v ?? null);
    }
    cleanYs.push(cleanCol);
  }

  if (cleanYs.length < yCount) {
    cleanYs.push(new Array<null>(cleanX.length).fill(null));
  }

  return [cleanX, ...cleanYs] as AlignedData;
}

/** Re-renders when `.dark` toggles on <html>. */
function useThemeKey() {
  const [key, setKey] = useState(0);
  useEffect(() => {
    const obs = new MutationObserver(() => setKey((k) => k + 1));
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["class"] });
    return () => obs.disconnect();
  }, []);
  return key;
}

export type BuildOptions = (size: {
  width: number;
  height: number;
}) => Omit<Options, "width" | "height">;

/**
 * Thin uPlot wrapper: dynamically imports `uplot` to keep it out of the entry
 * chunk, sizes to its container, rebuilds on theme change, and updates data
 * in place without recreating the plot.
 */
export function UPlotChart({
  data,
  build,
  height = 220,
  label,
}: {
  data: AlignedData;
  build: BuildOptions;
  height?: number;
  /** Accessible summary; the canvas itself is invisible to screen readers. */
  label: string;
}) {
  const host = useRef<HTMLDivElement>(null);
  const plot = useRef<uPlot | null>(null);
  const buildRef = useRef(build);
  buildRef.current = build;
  const dataRef = useRef<AlignedData>(sanitizeData(data));
  dataRef.current = sanitizeData(data);
  const themeKey = useThemeKey();
  const [error, setError] = useState<string | null>(null);

  // Recreate the plot only when size or theme changes; data updates in place below.
  // biome-ignore lint/correctness/useExhaustiveDependencies: themeKey is the rebuild trigger
  useEffect(() => {
    const el = host.current;
    if (!el) return;
    let cancelled = false;
    let ro: ResizeObserver | null = null;
    let instance: uPlot | null = null;
    setError(null);

    const initPlot = (UPlot: UPlotCtor, width: number) => {
      if (cancelled || instance || width <= 0 || !host.current) return;
      try {
        const opts = { ...buildRef.current({ width, height }), width, height } as Options;
        const safe = dataRef.current;
        const u = new UPlot(opts, safe, el);
        instance = u;
        plot.current = u;
      } catch {
        if (!cancelled) setError("Chart could not be rendered.");
      }
    };

    void loadUPlot()
      .then((UPlot) => {
        if (cancelled || !host.current) return;
        const initialWidth = Math.floor(el.clientWidth);
        if (initialWidth > 0) {
          initPlot(UPlot, initialWidth);
        }
        ro = new ResizeObserver(([entry]) => {
          if (cancelled || !entry) return;
          const nextWidth = Math.floor(entry.contentRect.width);
          // Ignore 0px measurements during tab/grid reflows so the canvas never collapses.
          if (nextWidth <= 0) return;
          if (!instance) {
            initPlot(UPlot, nextWidth);
            return;
          }
          try {
            instance.setSize({ width: nextWidth, height });
          } catch {
            // Keep existing canvas frame if resize hits an invalid transient state.
          }
        });
        ro.observe(el);
      })
      .catch(() => {
        if (!cancelled) setError("Chart module failed to load.");
      });

    return () => {
      cancelled = true;
      ro?.disconnect();
      instance?.destroy();
      plot.current = null;
    };
  }, [height, themeKey]);

  useEffect(() => {
    const u = plot.current;
    if (!u) return;
    try {
      u.setData(sanitizeData(data));
    } catch {
      setError("Chart data could not be updated.");
    }
  }, [data]);

  if (error) {
    return (
      <div
        role="img"
        aria-label={label}
        style={{ minHeight: height }}
        className="flex w-full min-w-0 items-center justify-center rounded-control border border-dashed border-hairline px-3 text-center text-caption text-ink-muted"
      >
        {error}
      </div>
    );
  }

  return (
    <div
      ref={host}
      role="img"
      aria-label={label}
      style={{ minHeight: height }}
      className="w-full min-w-0 overflow-hidden"
    />
  );
}

/** Shared axis styling from tokens. */
export function axis(extra: Partial<uPlot.Axis> = {}): uPlot.Axis {
  return {
    stroke: token("ink-faint"),
    grid: { stroke: token("hairline"), width: 1 },
    ticks: { show: false },
    font: "11px ui-sans-serif, system-ui, sans-serif",
    ...extra,
  };
}

export const barsPath: uPlot.Series.PathBuilder = (u, sidx, idx0, idx1) => {
  if (!uPlotMod || !u?.data?.[sidx] || u.data[0].length === 0 || idx0 > idx1) return null;
  if (!cachedBars) {
    cachedBars = uPlotMod.paths.bars?.({ size: [0.7, 48], radius: 0.15 });
  }
  try {
    return cachedBars ? cachedBars(u, sidx, idx0, idx1) : null;
  } catch {
    return null;
  }
};

export const smoothPath: uPlot.Series.PathBuilder = (u, sidx, idx0, idx1) => {
  if (!uPlotMod || !u?.data?.[sidx] || u.data[0].length === 0 || idx0 > idx1) return null;
  if (!cachedSmooth) {
    cachedSmooth = uPlotMod.paths.spline?.();
  }
  try {
    return cachedSmooth ? cachedSmooth(u, sidx, idx0, idx1) : null;
  } catch {
    return null;
  }
};
