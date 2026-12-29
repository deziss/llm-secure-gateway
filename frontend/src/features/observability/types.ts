import type { ObsLive, ObsModel } from "@/features/dashboard/fleet";

/** Full GET /admin/observability/live (and SSE stream) payload. */
export interface ObsPayload extends ObsLive {
  instance: string;
  replicas: string[];
  scope: "replica" | "cluster" | (string & {});
  process: ProcessSnapshot;
  groups: ObsGroup[];
  gpus: GpuHost[];
  nodes: NodeHost[];
  sinks: Sink[];
}

export interface ProcessSnapshot {
  pid?: number;
  rss_bytes?: number | null;
  threads?: { id: number; user_s: number; system_s: number }[];
  tracemalloc?: {
    enabled: boolean;
    top: { site: string; size_bytes: number; count: number }[];
    taken_at: string | null;
  };
  num_threads?: number | null;
  num_fds?: number | null;
  asyncio_tasks?: number | null;
  cpu_percent?: number | null;
  gc_counts?: number[];
}

export interface GpuProcess {
  pid: number | null;
  name: string | null;
  used_mib: number | null;
  engine: string | null;
  model_hint: string | null;
  engine_models?: string[] | null;
  server: string | null;
}

export interface GpuDevice {
  index: number | null;
  util_pct: number | null;
  mem_used_mib: number | null;
  mem_total_mib: number | null;
  temp_c: number | null;
  power_w: number | null;
  power_limit_w: number | null;
  processes: GpuProcess[] | null;
}

export interface GpuHost {
  name: string;
  source: string;
  url: string;
  enabled?: boolean;
  status?: string;
  error?: string | null;
  fetched_at?: string | null;
  gpus: GpuDevice[];
}

export interface NodeContainer {
  id: string;
  name: string;
  mem_used_bytes: number | null;
  cpu_seconds_total: number | null;
}

export interface NodeHost {
  name: string;
  source: string;
  url: string;
  nodename?: string | null;
  enabled?: boolean;
  status?: string;
  error?: string | null;
  fetched_at?: string | null;
  cpu_pct: number | null;
  cpu_count: number | null;
  load1: number | null;
  load5: number | null;
  load15: number | null;
  mem_used_pct: number | null;
  mem_used_bytes: number | null;
  mem_total_bytes: number | null;
  disk?: { size_bytes: number | null; avail_bytes: number | null } | null;
  net_rx_bytes_total: number | null;
  net_tx_bytes_total: number | null;
  uptime_s: number | null;
  kernel?: string | null;
  containers?: NodeContainer[];
  container_count?: number | null;
}

export interface ObsGroupInstance {
  server: string;
  model: string;
  server_type: string | null;
  rps_60s: number;
  tok_s_throughput: number | null;
  waiting: number | null;
  generating: number | null;
  server_waiting: number | null;
  gpu_attribution: string;
  gpu_note: string;
  has_traffic: boolean;
}

export interface ObsGroup {
  group: string;
  instances: ObsGroupInstance[];
  totals: {
    rps_60s: number;
    tok_s: number;
    waiting: number;
    generating: number;
    server_waiting: number | null;
    vram_used_mib: number | null;
    vram_total_mib: number | null;
    vram_pct: number | null;
    gpu_util_avg_pct: number | null;
    gpu_count: number;
    instance_count: number;
  };
}

export interface Sink {
  name: string;
  source?: string | null;
  signals?: string[];
  endpoint?: string | null;
  superseded?: boolean;
  last_ok?: string | null;
  last_error?: string | null;
  exported?: number | null;
  failed?: number | null;
}

/** GET /admin/observability/history point and summary. */
export interface HistoryPoint {
  timestamp: string;
  requests: number;
  errors: number;
  tokens: number;
  /** Streaming token chunks seen in this second (1 s window only). */
  deltas?: number;
  rps: number;
  tok_s: number;
  delta_s?: number;
  ttft_avg_ms?: number | null;
  ttft_p50_ms: number | null;
  ttft_p90_ms: number | null;
  itl_ms: number | null;
  server_running: number | null;
  server_waiting: number | null;
  kv_cache_pct: number | null;
}

export interface HistoryModel {
  server: string;
  server_type: string | null;
  model: string;
  avg_rps: number;
  peak_rps: number;
  total_requests: number;
  errors: number;
  error_rate_pct: number;
  tok_s_throughput: number | null;
  tok_s_throughput_live?: number | null;
  total_tokens: number;
  itl_ms: number | null;
  series: HistoryPoint[];
  /** Why a field stays blank for this engine, keyed by point field (e.g. kv_cache_pct). */
  metric_notes?: Record<string, string>;
}

export interface History {
  timeframe: "1s" | "1m" | "1h" | "6h" | "12h" | "24h" | "7d" | "30d";
  bucket_interval_s: number;
  models: HistoryModel[];
}

export interface GpuHistoryPoint {
  timestamp: string;
  util_avg?: number | null;
  mem_pct_avg?: number | null;
  cpu_avg?: number | null;
  gpu_util_avg_pct?: number | null;
  vram_pct?: number | null;
  temp_c?: number | null;
  temp_avg?: number | null;
  power_w?: number | null;
  power_avg?: number | null;
  cpu_pct?: number | null;
  mem_used_pct?: number | null;
}

export interface GpuHistoryHost {
  name?: string;
  host?: string;
  gpu_index?: number;
  uuid?: string | null;
  kind?: "gpu" | "node" | string;
  series: GpuHistoryPoint[];
}

export interface GpuHistory {
  timeframe: string;
  bucket_interval_s?: number;
  hosts?: GpuHistoryHost[];
  gpus?: GpuHistoryHost[];
  nodes?: GpuHistoryHost[];
}

export interface HostTokenResponse {
  name?: string;
  token: string;
  push_url?: string;
}

export interface IntegrationField {
  key: string;
  label: string;
  secret: boolean;
  required: boolean;
  placeholder: string;
  help: string;
  type: "text" | "bool" | (string & {});
  /** Non-secret stored value. */
  value?: string;
  /** Secret fields: whether a value is stored. */
  set?: boolean;
}

export interface Integration {
  name: string;
  fields?: IntegrationField[];
  builtin: boolean;
  title: string;
  description: string;
  docs?: string;
  signals: string[];
  configured?: boolean;
  enabled: boolean;
  active?: boolean;
  mode?: string | null;
  status?: string | null;
  error?: string | null;
  env_configured?: boolean;
  scrape_config?: string;
  howto?: string[];
}

export interface IntegrationsResponse {
  integrations: Integration[];
  gated?: boolean;
}

export interface Trace {
  request_id: string;
  timestamp: string;
  owner_id?: string | null;
  model: string;
  provider?: string | null;
  status_code: number;
  duration_ms: number;
  ttft_ms: number | null;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  cost_usd: number;
  cache_hit: boolean;
  error_type: string | null;
  phases: Record<string, number>;
  /** "internal" = LLM call the gateway made itself (vision/audio/recovery/narration). */
  kind?: string;
}

export type Severity = "info" | "warning" | "critical" | (string & {});

export interface Incident {
  id: number;
  rule_id: string | null;
  rule_name: string;
  metric: string;
  target: string | null;
  severity: Severity;
  state: "firing" | "resolved" | (string & {});
  started_at: string | null;
  resolved_at: string | null;
  ack_by: string | null;
  ack_at: string | null;
  summary: string | null;
  detail: Record<string, unknown>;
  value: number | null;
}

export interface AlertRule {
  id: string;
  name: string;
  metric: string;
  comparator: string;
  threshold: number;
  window_s: number;
  severity: Severity;
  cooldown_s: number;
  target_kind: string;
  enabled: boolean;
  channels: string[];
  target_filter: string[];
  description: string;
  custom: boolean;
}

export interface AlertSummary {
  firing: number;
  resolved_24h: number;
  rules_enabled: number;
}

export interface PortPeer {
  ip: string;
  hits?: number;
  sockets?: number;
  count?: number;
  trusted?: boolean;
  gateway_routed?: boolean;
  explained?: boolean;
  verdict?: string;
  reasons?: string[];
  last_seen?: string | null;
  recent?: string | null;
  state?: string;
  tokens?: string[];
}

export interface PortRow {
  port: number;
  listening: boolean;
  gateway_routed: boolean;
  kind?: string | null;
  engines?: string[];
  models?: string[];
  hits?: number;
  hits_unapproved?: number;
  active_connections?: number;
  active_peers?: PortPeer[];
  recent_time_wait?: number;
  time_wait_peers?: PortPeer[];
}

export interface PortHost {
  host: string;
  url?: string | null;
  reporting: boolean;
  error?: string | null;
  note?: string | null;
  egress_ip?: string | null;
  trusted_ips?: string[];
  observed_at?: string | null;
  hits: number;
  hits_unexplained: number;
  gateway_hits: number;
  ports?: PortRow[];
}

export interface UnattributedGpuLoad {
  host: string;
  server?: string | null;
  model?: string | null;
  models?: string[];
  gpu_indices?: number[];
  util_pct?: number | null;
  power_w?: number | null;
  pids?: number[];
  gateway_inflight?: number | null;
  gateway_tok_s?: number | null;
  active_peers?: PortPeer[];
  reason?: string | null;
}

export interface DeployedServerPort {
  server: string;
  server_type?: string | null;
  kind?: string | null;
  status: string;
  url: string;
  host: string;
  port: number | null;
  access_mode: "nginx_proxy" | "direct" | (string & {});
  access_label: string;
  models: string[];
  docker_match?: {
    host: string;
    container: string;
    image?: string | null;
    engine?: string | null;
    ports: number[];
    models: string[];
  } | null;
  k8s_match?: {
    cluster?: string;
    namespace?: string;
    service?: string;
    pod?: string;
  } | null;
  port_watched: boolean;
  port_listening: boolean;
  port_hits: number;
  port_watch_hint?: string | null;
  cross_check_status: "matched" | "proxy_fronted" | "unverified" | (string & {});
}

export interface PortAccessTrace {
  trace_id: string;
  timestamp: string;
  ts?: number;
  event_type: "direct_port_hit" | "active_socket" | "unattributed_gpu_load" | (string & {});
  host: string;
  host_url?: string | null;
  port?: number | null;
  server?: string | null;
  models?: string[];
  peer_ip?: string | null;
  verdict: string;
  explained: boolean;
  severity?: string;
  access_mode?: string;
  gateway_routed?: boolean;
  reasons?: string[];
  hits_delta?: number;
  total_hits?: number;
  active_connections?: number;
  recent_time_wait?: number;
  socket_states?: string[];
  worker_pids?: number[];
  gpu_indices?: number[];
  util_pct?: number | null;
  power_w?: number | null;
  gateway_inflight?: number | null;
  gateway_tok_s?: number | null;
  routed_requests?: number | null;
  egress_ip?: string | null;
  tokens?: string[];
  detail?: string | null;
}

export interface PortTraceDiagnostics {
  hosts_total: number;
  hosts_reporting: number;
  ports_watched: number;
  ports_listening: number;
  active_socket_peers: number;
  routed_connections: number;
  direct_candidates: number;
  excluded_trusted: number;
  excluded_self_egress: number;
  excluded_gpu_noise: number;
  cooldown_suppressed: number;
  unexplained_connections: number;
  recorded_traces: number;
  last_snapshot_at: string | null;
  redis_replication: string;
}

export interface PortReport {
  severity: string;
  explanation: string;
  totals: {
    ports_watched: number;
    ports_listening: number;
    hits: number;
    hits_unexplained: number;
    routed_requests: number;
    direct_traces?: number;
  };
  hosts: PortHost[];
  deployed_servers?: DeployedServerPort[];
  unattributed_gpu_load?: UnattributedGpuLoad[];
  traces?: PortAccessTrace[];
  diagnostics?: PortTraceDiagnostics;
}

/** A live model row, including the fields the page reads beyond the fleet type. */
export type LiveModel = ObsModel & {
  tok_s_decode?: number | null;
  itl_ms?: number | null;
  inflight_bytes?: number | null;
  eff_prefix_hit_pct?: number | null;
  eff_spec_accept_pct?: number | null;
};

export interface GpuHostRow {
  name: string;
  url: string;
  source: "agent" | "dcgm" | "nvidia_smi_exporter" | "amd_exporter" | (string & {});
  mode?: "pull" | "push";
  enabled: boolean;
  created_at: string | null;
}

export interface NodeHostRow {
  name: string;
  url: string;
  source: "node_exporter" | "cadvisor" | "linux_agent" | (string & {});
  mode?: "pull" | "push";
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface K8sCluster {
  name: string;
  api_url: string;
  token: string | null;
  has_ca_cert: boolean;
  verify_tls: boolean;
  namespaces: string[];
  scrape_metrics: boolean;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
}

export interface ProbeResult {
  ok: boolean;
  status?: string;
  error?: string | null;
  message?: string;
  latency_ms?: number;
  stage?: string;
  status_code?: number;
  warnings?: string[] | null;
}

export interface Com0Config {
  enabled: boolean;
  base_url: string;
  project_id: string;
  alert_channel: string;
  recipients: string;
  inbox_workflow: string;
  sender: string;
  has_api_key: boolean;
  configured: boolean;
  channels: string[];
}

/** The inbox shape is read defensively: the legacy page used these keys. */
export interface InboxItem {
  id: string | number;
  subject?: string;
  title?: string;
  body?: string;
  text?: string;
  message?: string;
  createdAt?: string;
  created_at?: string;
  readAt?: string | null;
  read?: boolean;
  isRead?: boolean;
}

export interface InboxFeed {
  items?: InboxItem[];
  counts?: { unread?: number };
}

export interface AgentRun {
  run_id: string;
  agent: string;
  parent_agent: string | null;
  status: string;
  requests: number;
  errors: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  first_ts: string | null;
  last_ts: string | null;
  handoffs: string[];
}

export interface AgentStep {
  seq: number;
  ts: string | null;
  kind: string;
  agent: string | null;
  model: string | null;
  server: string | null;
  status: string | null;
  dur_ms: number | null;
  ttft_ms: number | null;
  tokens_in: number | null;
  tokens_out: number | null;
  tool: string | null;
  error: string | null;
}

export interface AgentRunDetail {
  run: AgentRun;
  steps: AgentStep[];
}

export interface TimelineStep {
  seq: number;
  ts: string | null;
  offset_ms: number;
  dur_ms: number;
  pct_of_total: number;
  kind: string;
  agent: string | null;
  model: string;
  server: string | null;
  tool: string | null;
  status: string;
  ttft_ms: number | null;
  tokens_in: number;
  tokens_out: number;
  error: string | null;
  model_switched_from: string | null;
}

export interface TimelineEvent {
  type: "model_switch" | "compaction" | "handoff" | "error" | (string & {});
  ts: string | null;
  seq?: number;
  offset_ms: number;
  agent?: string | null;
  from_model?: string;
  to_model?: string;
  from_agent?: string;
  to_agent?: string;
  tool?: string | null;
  dur_ms?: number;
  status?: string;
  kind?: string;
  model?: string;
  error?: string | null;
  detail: string | null;
}

export interface TimelineSummary {
  total_steps: number;
  total_duration_ms: number;
  llm_ms: number;
  mcp_ms: number;
  tool_ms: number;
  db_ms: number;
  other_ms: number;
  llm_calls: number;
  mcp_calls: number;
  tool_calls: number;
  model_switches: number;
  errors: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  models_used: string[];
}

export interface TimelineChildRun extends AgentRun {
  duration_ms: number;
}

export interface AgentRunTimeline {
  run: AgentRun;
  children: TimelineChildRun[];
  timeline: TimelineStep[];
  events: TimelineEvent[];
  summary: TimelineSummary;
}

export interface AgentSummary {
  active_runs: number;
  runs_1h: number;
  agents: {
    agent: string;
    runs_1h: number;
    errors_1h: number;
    tokens_1h: number;
    cost_1h_usd: number;
  }[];
}

export interface AgentAnomaly {
  run_id?: string;
  type: string;
  note?: string | null;
}

export interface AgentInsights {
  anomalies?: Record<string, AgentAnomaly[]> | AgentAnomaly[];
  leaderboards?: {
    window_h: number;
    tools: {
      tool: string;
      kind: string;
      calls: number;
      share_pct: number;
      success_rate: number | null;
      p50_ms: number | null;
      p95_ms: number | null;
      top_error: string | null;
    }[];
    spend_by_agent: SpendRow[];
    model_reliability: {
      agent: string;
      model: string;
      llm_calls: number;
      success_rate: number | null;
      runs_with_failure: number;
    }[];
    totals: { runs: number; cost_usd: number; wasted_spend_usd: number };
  };
}

export interface SpendRow {
  key: string;
  cost_usd: number;
  tokens: number;
  runs: number;
  cost_per_completed_run_usd?: number | null;
  wasted_spend_usd?: number | null;
}

export interface AgentCompare {
  run_id: string;
  [k: string]: unknown;
}
