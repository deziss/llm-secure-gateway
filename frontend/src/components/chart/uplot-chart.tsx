import { useEffect, useRef, useState } from "react";
import uPlot, { type AlignedData, type Options } from "uplot";
import "uplot/dist/uPlot.min.css";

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
 * Thin uPlot wrapper: sizes to its container, rebuilds on theme change,
 * and updates data in place without recreating the plot.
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
    const width = el.clientWidth || 600;
    const opts = { ...buildRef.current({ width, height }), width, height } as Options;
    const u = new uPlot(opts, dataRef.current, el);
    plot.current = u;
    const ro = new ResizeObserver(([entry]) => {
      if (entry) u.setSize({ width: Math.floor(entry.contentRect.width), height });
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      u.destroy();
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

export const barsPath = uPlot.paths.bars?.({ size: [0.7, 48], radius: 0.15 });
export const smoothPath = uPlot.paths.spline?.();
