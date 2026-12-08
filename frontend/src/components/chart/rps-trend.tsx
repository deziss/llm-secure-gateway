/** 60-second per-second RPS sparkline (oldest → newest). Zero-series stays flat and dim. */
export function RpsTrend({ points }: { points?: number[] | null }) {
  const pts = points?.length ? points : null;
  const max = pts ? Math.max(...pts, 1) : 1;
  const live = pts ? pts.some((p) => p > 0) : false;
  const w = 120;
  const h = 24;
  const path = pts
    ? pts
        .map((p, i) => {
          const x = (i / Math.max(1, pts.length - 1)) * w;
          const y = h - 2 - (p / max) * (h - 4);
          return `${i === 0 ? "M" : "L"}${x.toFixed(1)} ${y.toFixed(1)}`;
        })
        .join("")
    : "";
  const last = pts ? (pts[pts.length - 1] ?? 0) : 0;
  return (
    <div className="flex items-center justify-end gap-1.5" title={`Peak ${max} req/s over 60 s`}>
      {pts ? (
        <svg
          width={w}
          height={h}
          className={live ? "text-accent-fg" : "text-ink-faint"}
          aria-hidden
        >
          <path
            d={path}
            fill="none"
            stroke="currentColor"
            strokeWidth={1.4}
            strokeLinejoin="round"
            vectorEffect="non-scaling-stroke"
          />
          <circle
            cx={w}
            cy={h - 2 - (last / max) * (h - 4)}
            r={1.8}
            fill="currentColor"
            opacity={live ? 1 : 0.35}
          />
        </svg>
      ) : (
        <span className="text-caption text-ink-faint">no traffic</span>
      )}
      {live && <span className="readout text-caption text-ink-muted">{max}</span>}
    </div>
  );
}
