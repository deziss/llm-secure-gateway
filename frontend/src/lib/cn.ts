import { type ClassValue, clsx } from "clsx";
import { extendTailwindMerge } from "tailwind-merge";

// Custom tokens from styles/app.css must be declared, or tailwind-merge reads
// `text-caption` as a colour and drops it whenever `text-ink-muted` follows.
const twMerge = extendTailwindMerge({
  extend: {
    classGroups: {
      "font-size": [{ text: ["micro", "caption"] }],
      rounded: [{ rounded: ["control", "panel"] }],
    },
  },
});

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
