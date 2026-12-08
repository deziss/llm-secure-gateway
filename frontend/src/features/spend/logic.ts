export const PROVIDERS = [
  "*",
  "openai",
  "anthropic",
  "gemini",
  "groq",
  "deepseek",
  "mistral",
  "ollama",
  "vllm",
  "llamacpp",
  "custom",
] as const;

/** Sample workload shown in the pricing form: 100K prompt tokens and 25K completion tokens. */
export const SAMPLE_INPUT_TOKENS = 100_000;
export const SAMPLE_OUTPUT_TOKENS = 25_000;

export interface PricingValues {
  model: string;
  provider: string;
  input: string;
  output: string;
  cached: string;
  description: string;
}

export const EMPTY_PRICING: PricingValues = {
  model: "",
  provider: "*",
  input: "",
  output: "",
  cached: "",
  description: "",
};

export type FormErrors = Partial<Record<keyof PricingValues, string>>;

/** Blank or non-numeric is "not set". Negative numbers are rejected by validation. */
export function parseRate(raw: string): number | null {
  const t = raw.trim();
  if (t === "") return null;
  const n = Number(t);
  return Number.isFinite(n) ? n : Number.NaN;
}

export function validatePricing(v: PricingValues, mode: "create" | "edit"): FormErrors {
  const e: FormErrors = {};
  if (mode === "create" && !v.model.trim())
    e.model = "Enter the model name exactly as clients send it.";
  const input = parseRate(v.input);
  const output = parseRate(v.output);
  const cached = parseRate(v.cached);
  if (input === null) e.input = "Enter the input price per 1M tokens. Use 0 for free.";
  else if (Number.isNaN(input) || input < 0) e.input = "Enter a number of 0 or more.";
  if (output === null) e.output = "Enter the output price per 1M tokens. Use 0 for free.";
  else if (Number.isNaN(output) || output < 0) e.output = "Enter a number of 0 or more.";
  if (cached !== null && (Number.isNaN(cached) || cached < 0))
    e.cached = "Enter a number of 0 or more, or leave blank.";
  return e;
}

/** Cost of one 1K tokens at a per-1M rate, e.g. 2.5 -> 0.0025. */
export const per1k = (per1m: number) => per1m / 1000;

/** Estimated cost of the sample workload at the given rates. */
export function sampleCost(inputPer1m: number, outputPer1m: number): number {
  return (
    (inputPer1m * SAMPLE_INPUT_TOKENS) / 1_000_000 +
    (outputPer1m * SAMPLE_OUTPUT_TOKENS) / 1_000_000
  );
}

/** Money with four decimals for the spend totals (the legacy page did the same). */
export const fmt4 = (n: number) =>
  new Intl.NumberFormat(undefined, {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 4,
    maximumFractionDigits: 4,
  }).format(n);

/** Per-1M rates: two decimals is enough for list prices. */
export const fmtRate = (n: number | null | undefined) =>
  n == null
    ? "—"
    : new Intl.NumberFormat(undefined, {
        style: "currency",
        currency: "USD",
        minimumFractionDigits: 2,
        maximumFractionDigits: 4,
      }).format(n);

export const fmtTokens = (n: number) =>
  new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format(n);
