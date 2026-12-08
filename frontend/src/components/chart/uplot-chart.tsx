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
    uPlotPromise = Promise.all([import("uplot"), import("uplot/dist/uPlot.min.css")]).then(
      ([mod]) => {
        uPlotMod = mod.default;
        return mod.default;
      },
    );
  }
  return uPlotPromise;
}

/** Reads a design token at draw time so charts follow the theme. */
export const token = (name: string) =>
  getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim();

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
  const dataRef = useRef(data);
  dataRef.current = data;
  const themeKey = useThemeKey();

  // Recreate the plot only when size or theme changes; data updates in place below.
  // biome-ignore lint/correctness/useExhaustiveDependencies: themeKey is the rebuild trigger
  useEffect(() => {
    const el = host.current;
    if (!el) return;
    let cancelled = false;
    let ro: ResizeObserver | null = null;
    let instance: uPlot | null = null;

    void loadUPlot().then((UPlot) => {
      if (cancelled || !host.current) return;
      const width = el.clientWidth || 600;
      const opts = { ...buildRef.current({ width, height }), width, height } as Options;
      const u = new UPlot(opts, dataRef.current, el);
      instance = u;
      plot.current = u;
      ro = new ResizeObserver(([entry]) => {
        if (entry) u.setSize({ width: Math.floor(entry.contentRect.width), height });
      });
      ro.observe(el);
    });

    return () => {
      cancelled = true;
      ro?.disconnect();
      instance?.destroy();
      plot.current = null;
    };
  }, [height, themeKey]);

  useEffect(() => {
    plot.current?.setData(data);
  }, [data]);

  return (
    <div ref={host} role="img" aria-label={label} className="w-full min-w-0 overflow-hidden" />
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
  if (!cachedBars && uPlotMod) {
    cachedBars = uPlotMod.paths.bars?.({ size: [0.7, 48], radius: 0.15 });
  }
  return cachedBars ? cachedBars(u, sidx, idx0, idx1) : null;
};

export const smoothPath: uPlot.Series.PathBuilder = (u, sidx, idx0, idx1) => {
  if (!cachedSmooth && uPlotMod) {
    cachedSmooth = uPlotMod.paths.spline?.();
  }
  return cachedSmooth ? cachedSmooth(u, sidx, idx0, idx1) : null;
};
