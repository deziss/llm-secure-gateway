/** Contract for GET /admin/reports/data and POST /admin/reports/pdf.
 *
 * Memory objects carry `{mib, gib, label}`: the rollups store MiB, so the UI can
 * print MiB / GB / GiB from the same number (`label` is the backend's own pick,
 * GiB at >= 1024 MiB). Node absolute memory is not persisted anywhere, so node
 * `mem_used`/`mem_total` arrive as nulls — the UI shows the percentage instead.
 *
 * Timestamps are naive-UTC ISO strings, matching the rollup columns. */

export type ReportRange = "1h" | "24h" | "7d" | "30d" | "custom";

export interface ReportMem {
  mib: number | null;
  gib: number | null;
  label: string;
}

export interface ReportFilters {
  range: ReportRange;
  /** YYYY-MM-DD or YYYY-MM-DDTHH:MM (naive UTC); custom range only */
  start?: string;
  /** Date-only end means end-of-day; a future end is clamped to now */
  end?: string;
}

export interface ReportSummary {
  range: string;
  generated_at: string;
  requests: number;
  errors: number;
  error_rate: number | null;
  total_tokens: number;
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number | null;
  avg_ttft_ms: number | null;
  avg_duration_ms: number | null;
  servers: number;
  models: number;
  gpu_util_avg_pct: number | null;
  gpu_mem_used: ReportMem;
  gpu_mem_total: ReportMem;
  node_mem_used: ReportMem;
  node_mem_total: ReportMem;
  node_cpu_avg_pct: number | null;
}

export interface ReportServerRow {
  server: string;
  server_type: string | null;
  requests: number;
  errors: number;
  error_rate: number | null;
  total_tokens: number;
  cost_usd: number | null;
  avg_ttft_ms: number | null;
  avg_duration_ms: number | null;
  gpu_util_avg_pct: number | null;
  gpu_mem_used: ReportMem;
  gpu_mem_total: ReportMem;
  node_mem_used: ReportMem;
  node_mem_total: ReportMem;
}

export interface ReportModelRow {
  server: string;
  model: string;
  requests: number;
  errors: number;
  error_rate: number | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  cost_usd: number | null;
  avg_ttft_ms: number | null;
  p90_ttft_ms: number | null;
  avg_duration_ms: number | null;
  decode_tps: number | null;
}

export interface ReportGpuRow {
  host: string;
  gpu_index: number;
  uuid: string;
  util_avg_pct: number | null;
  util_max_pct: number | null;
  mem_used: ReportMem;
  mem_total: ReportMem;
  mem_pct_avg: number | null;
  temp_avg_c: number | null;
  power_avg_w: number | null;
  samples: number;
}

export interface ReportNodeRow {
  host: string;
  cpu_avg_pct: number | null;
  mem_used: ReportMem;
  mem_total: ReportMem;
  mem_pct_avg: number | null;
  disk_pct_avg: number | null;
  load_1m_avg: number | null;
  samples: number;
}

export interface ReportGenerator {
  server: string;
  model: string;
}

export interface ReportPayload {
  summary: ReportSummary;
  period_start: string;
  period_end: string;
  servers: ReportServerRow[];
  models: ReportModelRow[];
  gpus: ReportGpuRow[];
  nodes: ReportNodeRow[];
  generators: ReportGenerator[];
}

/** POST /admin/reports/pdf response. The PDF itself is base64 in `bytes`. */
export interface PdfResponse {
  filename: string;
  bytes: string;
  content_type: string;
  generated_by: string | null;
  mode: "llm" | "table";
}
