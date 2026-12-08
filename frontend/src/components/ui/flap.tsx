import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/cn";

export type FlapTone = "ok" | "warn" | "down" | "idle";

const tone: Record<FlapTone, string> = {
  ok: "text-ok",
  warn: "text-warn",
  down: "bg-down text-white",
  idle: "text-ink-faint",
};

/**
 * Split-flap status word: one cell per letter, read like a departures board.
 * The cells flip once when the word changes, never on a timer.
 */
export function Flap({ word, status, label }: { word: string; status: FlapTone; label?: string }) {
  const prev = useRef(word);
  const [flipping, setFlipping] = useState(false);
  useEffect(() => {
    if (prev.current === word) return;
    prev.current = word;
    setFlipping(true);
    const t = window.setTimeout(() => setFlipping(false), 260);
    return () => window.clearTimeout(t);
  }, [word]);

  return (
    <span className="inline-flex gap-0.5" role="img" aria-label={label ?? word}>
      {[...word.toUpperCase()].map((ch, i) => (
        <span
          // biome-ignore lint/suspicious/noArrayIndexKey: letters are positional
          key={i}
          aria-hidden
          style={{ transitionDelay: `${i * 30}ms` }}
          className={cn(
            "readout grid h-6 min-w-[1.125rem] place-items-center border-b border-black/40 bg-cell px-0.5 text-caption font-bold transition-transform duration-200 ease-out-expo [transform-origin:50%_50%]",
            tone[status],
            flipping && "[transform:rotateX(90deg)]",
          )}
        >
          {ch}
        </span>
      ))}
    </span>
  );
}
