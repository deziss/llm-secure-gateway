// observability.js — the /admin/observability page.
//
// Data comes from one LivePayload (see observability/api.py). It arrives over
// SSE (/admin/observability/stream, every 3 s); if the stream fails we fall
// back to polling /admin/observability/live every 5 s. Both pause while the tab
// is hidden. Every value is written with textContent / DOM APIs: model names,
// server names, process names and sink endpoints are operator-controlled.
// Null or absent values render as an em dash.

(function () {
  "use strict";

  const root = document.getElementById("obsRoot");
  if (!root) return;

  const IS_ADMIN = root.dataset.admin === "true";
  const POLL_MS = 5000;
  const SPARK_LEN = 60;
  const DASH = "—";

  const $ = (id) => document.getElementById(id);
  const integer = new Intl.NumberFormat();

  const state = {
    tab: "models",
    timeframe: "1h",
    historyPayload: null,
    _historyFetching: false,
    _lastHistoryFetch: 0,
    payload: null,
    es: null,
    pollTimer: null,
    failures: 0,
    history: new Map(), // "server|model" -> number[] (rps_10s ring buffer)
    memHistory: [],     // {t, rss, inflight} samples for the gateway chart
    memChart: null,
    hostsLoaded: false,
    gpuHosts: [],
    nodesLoaded: false,
    nodeHosts: [],
    k8sLoaded: false,
    k8sClusters: [],
    overridesLoaded: false,
    tracemallocOn: null,
    view: "cards", // Groups tab: "cards" | "list"
    traces: [],
    tracesPollTimer: null,
    selectedTrace: null,
    alertsSummary: null,
    alertsFiring: [],
    alertsResolved: [],
    alertsRules: [],
    alertsRulesLoaded: false,
    alertsFetching: false,
    alertsMetrics: null,        // [{metric,unit,description,target_kind}] from /admin/alerts/metrics
    alertsComparators: [],      // e.g. ['>=', '<=', 'drop_pct']
    alertsSeverities: [],       // e.g. ['info','warning','critical']
    alertsRuleFormMode: null,   // null | "create" | "edit"
    agentsRunning: false,
    portAccessLoaded: false,
    agentRuns: [],
    agentRunsLoaded: false,
    agentRunsExpanded: new Set(),
    agentDetails: new Map(), // run_id -> { steps, handoffs } (cleared on manual refresh)
    agentDetailsPending: new Set(),
    wfExpandedGroups: new Set(), // expanded waterfall groups: runId|kind|target|firstSeq
    agentInsights: null,        // last /agent-insights payload
    agentAnomalies: {},         // run_id -> anomaly findings
    runComparisons: new Map(),  // run_id -> compare payload
    com0: null,                 // last /admin/notifications/com0 payload
    com0ClearKey: false,        // pending "remove stored key" until next save
    inbox: null,                // last /admin/notifications/inbox payload
  };

  const store = {
    get(k, d) { try { const v = localStorage.getItem(k); return v === null ? d : v; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode: view just won't persist */ } },
  };
  state.view = store.get("obs.groupsView", "cards") === "list" ? "list" : "cards";

  const val = (id) => { const n = $(id); return n ? n.value : ""; };
  const norm = (t) => String(t || "").toLowerCase();

  // ── Sorting (click a column header; click again to reverse) ─────────
  const sorts = { models: { key: "server", dir: "asc" }, groups: { key: "name", dir: "asc" }, gpu: { key: "index", dir: "asc" } };
  try { Object.assign(sorts, JSON.parse(store.get("obs.sorts", "{}"))); } catch (e) { /* keep defaults */ }
  const TEXT_KEYS = new Set(["server", "model", "name"]);

  function cmpValues(a, b, dir) {
    const an = a === null || a === undefined || (typeof a === "number" && !Number.isFinite(a));
    const bn = b === null || b === undefined || (typeof b === "number" && !Number.isFinite(b));
    if (an && bn) return 0;
    if (an) return 1;           // empty values always sort last, in either direction
    if (bn) return -1;
    const r = (typeof a === "string" || typeof b === "string")
      ? String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" }) : a - b;
    return dir === "asc" ? r : -r;
  }

  function sortBy(rows, scope, getter) {
    const { key, dir } = sorts[scope];
    return rows.slice().sort((x, y) => cmpValues(getter(x, key), getter(y, key), dir));
  }

  function sortButton(scope, key, label) {
    return el("button", { cls: "inline-flex items-center gap-1 font-bold uppercase tracking-widest hover:text-ink focus:outline-none focus:ring-2 focus:ring-accent/50 rounded",
      text: label, attrs: { type: "button" }, data: { action: "sort", scope, key, label } });
  }

  function applySortIndicators(scope) {
    const { key, dir } = sorts[scope];
    document.querySelectorAll(`button[data-action="sort"][data-scope="${scope}"]`).forEach((b) => {
      const on = b.dataset.key === key;
      b.textContent = b.dataset.label + (on ? (dir === "asc" ? " ▲" : " ▼") : "");
      const th = b.closest("th");
      if (th) th.setAttribute("aria-sort", on ? (dir === "asc" ? "ascending" : "descending") : "none");
    });
  }

  function setSort(scope, key) {
    const cur = sorts[scope];
    sorts[scope] = cur.key === key ? { key, dir: cur.dir === "asc" ? "desc" : "asc" } : { key, dir: TEXT_KEYS.has(key) || key === "index" ? "asc" : "desc" };
    store.set("obs.sorts", JSON.stringify(sorts));
  }

  function initSortHeaders() {
    document.querySelectorAll("th[data-key][data-scope]").forEach((th) => {
      const label = th.textContent.trim();
      th.textContent = "";
      th.appendChild(sortButton(th.dataset.scope, th.dataset.key, label));
    });
  }

  // Keep a <select>'s options in sync with the data while preserving the user's choice.
  function syncOptions(select, first, values) {
    if (!select) return;
    const want = [""].concat(values);
    const have = Array.from(select.options).map((o) => o.value);
    if (want.length === have.length && want.every((v, i) => v === have[i])) return;
    const keep = select.value;
    select.replaceChildren(el("option", { text: first, attrs: { value: "" } }),
      ...values.map((v) => el("option", { text: v, attrs: { value: v } })));
    select.value = want.includes(keep) ? keep : "";
  }

  // ── Formatting helpers ──────────────────────────────────────────────
  function isNum(v) { return typeof v === "number" && Number.isFinite(v); }

  function fmt(v, digits = 1, suffix = "") {
    if (!isNum(v)) return DASH;
    return v.toLocaleString(undefined, { minimumFractionDigits: digits, maximumFractionDigits: digits }) + suffix;
  }

  function fmtInt(v) { return isNum(v) ? integer.format(Math.round(v)) : DASH; }

  function fmtPct(v, digits = 0) { return isNum(v) ? fmt(v, digits, "%") : DASH; }

  // Input MiB -> "21.4 GiB".
  function fmtGiB(mib) { return isNum(mib) ? fmt(mib / 1024, 1, " GiB") : DASH; }

  function fmtMiB(mib) { return isNum(mib) ? fmtInt(mib) + " MiB" : DASH; }

  function fmtBytes(b) {
    if (!isNum(b)) return DASH;
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let v = b, i = 0;
    while (Math.abs(v) >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return fmt(v, i === 0 ? 0 : 1, " " + units[i]);
  }

  function fmtMs(ms) {
    if (!isNum(ms)) return DASH;
    return ms >= 1000 ? fmt(ms / 1000, 2, " s") : fmt(ms, 0, " ms");
  }

  function ageSeconds(iso) {
    if (!iso) return null;
    const d = window.parseIsoDate ? window.parseIsoDate(iso) : new Date(iso);
    if (!d || Number.isNaN(d.getTime())) return null;
    return Math.max(0, Math.round((Date.now() - d.getTime()) / 1000));
  }

  function fmtAge(iso) {
    const s = ageSeconds(iso);
    if (s === null) return DASH;
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    return Math.round(s / 3600) + "h ago";
  }

  // ── DOM helpers (textContent only) ──────────────────────────────────
  function el(tag, opts, children) {
    const node = document.createElement(tag);
    if (opts) {
      if (opts.cls) node.className = opts.cls;
      if (opts.text !== undefined) node.textContent = opts.text;
      if (opts.attrs) for (const k of Object.keys(opts.attrs)) node.setAttribute(k, opts.attrs[k]);
      if (opts.data) for (const k of Object.keys(opts.data)) node.dataset[k] = opts.data[k];
    }
    (children || []).forEach((c) => { if (c) node.appendChild(c); });
    return node;
  }

  function td(text, cls) {
    return el("td", { cls: "px-3 py-2 " + (cls || ""), text: text === null || text === undefined ? DASH : String(text) });
  }

  // td() + native tooltip; use for cells that may truncate their content.
  function tdTitle(text, cls) {
    const node = td(text, cls);
    if (text !== null && text !== undefined) node.setAttribute("title", String(text));
    return node;
  }

  function badge(text, tone) {
    const tones = {
      ok: "text-ok border-hairline",
      warn: "text-warn border-hairline",
      down: "text-down border-hairline",
      muted: "text-ink-muted border-hairline",
    };
    return el("span", { cls: "inline-flex items-center rounded-control border px-2 py-0.5 text-caption font-medium " + (tones[tone] || tones.muted), text });
  }

  function bar(pct, tone) {
    const track = el("div", { cls: "h-2 w-full overflow-hidden rounded-control bg-surface-inset" });
    const fill = el("div", { cls: "h-2 rounded-control " + (tone === "warn" ? "bg-warn" : "bg-accent") });
    fill.style.width = (isNum(pct) ? Math.min(100, Math.max(0, pct)) : 0) + "%";
    track.appendChild(fill);
    return track;
  }

  // Tiny inline sparkline as an SVG polyline (no canvas, so no theme rebuild).
  function sparkline(values) {
    const w = 96, h = 24;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", w);
    svg.setAttribute("height", h);
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "text-accent");
    if (!values || values.length < 2) return svg;
    const max = Math.max(...values, 1e-9);
    const isLive = state.timeframe === "1s";
    const pts = values.map((v, i) => {
      const x = isLive
        ? (i + (SPARK_LEN - values.length)) * (w / (SPARK_LEN - 1))
        : i * (w / Math.max(values.length - 1, 1));
      const y = h - 2 - ((v || 0) / max) * (h - 4);
      return x.toFixed(1) + "," + y.toFixed(1);
    }).join(" ");
    const line = document.createElementNS("http://www.w3.org/2000/svg", "polyline");
    line.setAttribute("points", pts);
    line.setAttribute("fill", "none");
    line.setAttribute("stroke", "currentColor");
    line.setAttribute("stroke-width", "1.5");
    svg.appendChild(line);
    return svg;
  }

  function emptyRow(cols, text) {
    return el("tr", null, [el("td", { cls: "p-4 text-ink-muted", text, attrs: { colspan: String(cols) } })]);
  }

  function replaceRows(tbody, rows) {
    tbody.replaceChildren(...rows);
  }

  // ── Connection (SSE with polling fallback, paused when hidden) ──────
  function setLive(text, tone) {
    const node = $("obsLive");
    node.textContent = text;
    node.className = "rounded-control px-2 py-1 font-medium " + (tone === "ok" ? "text-ok" : tone === "down" ? "text-down" : "text-ink-muted");
  }

  function onPayload(p) {
    state.failures = 0;
    state.payload = p;
    recordHistory(p);
    if (state.timeframe !== "1s" && !state._historyFetching) {
      const now = Date.now();
      if (!state._lastHistoryFetch || (now - state._lastHistoryFetch > 30000)) {
        fetchHistory(state.timeframe);
      }
    }
    render();
  }

  function startStream() {
    stopAll();
    if (document.hidden) { setLive("paused (tab hidden)", "muted"); return; }
    if (!window.EventSource) { startPolling(); return; }
    setLive("connecting…");
    const es = new EventSource("/admin/observability/stream");
    state.es = es;
    es.onopen = () => setLive("live · SSE", "ok");
    es.onmessage = (ev) => {
      try { onPayload(JSON.parse(ev.data)); } catch (e) { /* ignore a malformed frame */ }
    };
    es.onerror = () => {
      es.close();
      state.es = null;
      state.failures++;
      // Fall back to polling for good; the SSE endpoint is not essential.
      startPolling();
    };
  }

  async function pollOnce() {
    try {
      const res = await fetch("/admin/observability/live", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      onPayload(await res.json());
      setLive("live · polling", "ok");
    } catch (e) {
      setLive("unavailable — retrying", "down");
    }
  }

  function startPolling() {
    stopPolling();
    pollOnce();
    state.pollTimer = setInterval(() => { if (!document.hidden) pollOnce(); }, POLL_MS);
  }

  function stopPolling() {
    if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  }

  function stopAll() {
    if (state.es) { state.es.close(); state.es = null; }
    stopPolling();
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopAll();
      setLive("paused (tab hidden)", "muted");
    } else {
      startStream();
    }
  });

  function recordHistory(p) {
    for (const m of p.models || []) {
      const key = m.server + "|" + m.model;
      let arr = state.history.get(key);
      if (!arr) { arr = []; state.history.set(key, arr); }
      arr.push(m.gateway_traffic || !isNum(m.server_rps) ? (isNum(m.rps_10s) ? m.rps_10s : 0) : m.server_rps);
      if (arr.length > SPARK_LEN) arr.splice(0, arr.length - SPARK_LEN);
    }
    const inflight = (p.models || []).reduce((s, m) => s + (isNum(m.inflight_bytes) ? m.inflight_bytes : 0), 0);
    const rss = p.process && isNum(p.process.rss_bytes) ? p.process.rss_bytes : null;
    if (rss !== null) {
      state.memHistory.push({ rss, inflight });
      if (state.memHistory.length > SPARK_LEN) state.memHistory.splice(0, state.memHistory.length - SPARK_LEN);
    }
  }

  // ── Render dispatcher ───────────────────────────────────────────────
  function render() {
    const p = state.payload;
    if (!p && !state.historyPayload) return;
    if (p) {
      $("obsScope").textContent = "scope: " + (p.scope || DASH);
      $("obsInstance").textContent = "instance: " + (p.instance || DASH);
      const reps = $("obsReplicas");
      if (Array.isArray(p.replicas) && p.replicas.length > 1) {
        reps.textContent = p.replicas.length + " replicas";
        reps.classList.remove("hidden");
      } else {
        reps.classList.add("hidden");
      }
    }
    if (state.tab === "models") renderModels(p);
    if (state.tab === "groups" && p) renderGroups(p);
    if (state.tab === "gpus" && p) renderGpus(p);
    if (state.tab === "infra" && p) renderNodes(p);
    if (state.tab === "deployments" && p) renderDeployments(p);
    if (state.tab === "gateway" && p) renderGateway(p);
    if (state.tab === "integrations" && p) renderSinks(p);
    if (state.tab === "alerts") refreshAlertCenter();
    if (state.tab === "agents") refreshAgentIntelligence();
  }

  // ── Tabs ────────────────────────────────────────────────────────────
  function setTab(name) {
    state.tab = name;
    document.querySelectorAll("[data-panel]").forEach((s) => s.classList.toggle("hidden", s.dataset.panel !== name));
    document.querySelectorAll('[data-action="tab"]').forEach((b) => {
      const on = b.dataset.tab === name;
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.classList.toggle("bg-accent/10", on);
      b.classList.toggle("text-accent", on);
      b.classList.toggle("text-ink-muted", !on);
    });
    if (name === "gpus" && IS_ADMIN && !state.hostsLoaded) loadGpuHosts();
    if (name === "infra" && IS_ADMIN && !state.nodesLoaded) loadNodeHosts();
    if (name === "deployments" && IS_ADMIN && !state.k8sLoaded) loadK8sClusters();
    if (name === "gateway" && IS_ADMIN && !state.overridesLoaded) loadOverrides();
    if (name === "traces") {
      loadTraces();
      startTracesPoll();
    } else {
      stopTracesPoll();
    }
    if (name === "alerts") {
      loadAlertRules();
      refreshAlertCenter();
      loadCom0();
    }
    if (name === "agents") refreshAgentIntelligence();
    if (name === "portaccess" && !state.portAccessLoaded) { state.portAccessLoaded = true; refreshPortAccess(); }
    if (state.payload) render();
  }

  // ── Models tab ──────────────────────────────────────────────────────
  const TF_SECONDS = {
    "1s": 1,
    "1m": 60,
    "1h": 3600,
    "6h": 21600,
    "12h": 43200,
    "24h": 86400,
  };

  async function fetchHistory1sSeed() {
    try {
      const resp = await fetch("/admin/observability/history?timeframe=1s", { credentials: "include" });
      if (resp.ok) {
        const data = await resp.json();
        if (Array.isArray(data.models)) {
          for (const m of data.models) {
            const key = m.server + "|" + m.model;
            if (Array.isArray(m.series) && m.series.length) {
              const pts = m.series.map((pt) => Number(pt.rps ?? pt.requests ?? 0));
              state.history.set(key, pts);
            }
          }
        }
      }
    } catch (e) {
      console.debug("Failed seeding 1s history", e);
    }
  }

  async function setTimeframe(tf) {
    if (!tf) return;
    state.timeframe = tf;
    store.set("obs.timeframe", tf);

    document.querySelectorAll('[data-action="timeframe"]').forEach((b) => {
      const active = b.dataset.tf === tf;
      b.setAttribute("aria-pressed", active ? "true" : "false");
      b.classList.toggle("bg-accent", active);
      b.classList.toggle("text-accent-ink", active);
      b.classList.toggle("shadow-sm", active);
      b.classList.toggle("text-ink-muted", !active);
    });

    const isLive = tf === "1s";
    const liveDot = $("obsLiveDot");
    if (liveDot) liveDot.classList.toggle("hidden", !isLive);
    const tfLabel = $("obsTimeframeLabel");
    if (tfLabel) {
      tfLabel.textContent = isLive ? "Live telemetry stream (1s window)" : `Historical rollups (${tf}) · Auto-persisted`;
    }

    if (isLive) {
      await fetchHistory1sSeed();
      render();
    } else {
      await fetchHistory(tf);
    }
  }

  async function fetchHistory(tf) {
    try {
      state._historyFetching = true;
      setLive(`loading ${tf}…`, "muted");
      const resp = await fetch(`/admin/observability/history?timeframe=${encodeURIComponent(tf)}`, {
        credentials: "include",
      });
      if (resp.ok) {
        state.historyPayload = await resp.json();
        state._lastHistoryFetch = Date.now();
        setLive(`synced (${tf})`, "ok");
      } else {
        console.warn("History telemetry status:", resp.status);
        setLive(`history unavailable (${resp.status})`, "warn");
      }
    } catch (err) {
      console.warn("Failed fetching historical telemetry", err);
      setLive("history offline", "warn");
    } finally {
      state._historyFetching = false;
      if (state.tab === "models") render();
    }
  }

  function updateModelHeaders() {
    const isLive = state.timeframe === "1s";
    const is1m = state.timeframe === "1m";
    const rps1Label = isLive ? "RPS 10s" : (is1m ? "RPM" : "Avg RPS");
    const rps2Label = isLive ? "RPS 60s" : "Total Reqs";
    const waitLabel = isLive ? "Waiting" : "Avg Wait";
    const genLabel = isLive ? "Generating" : "Avg Gen";

    const updateTh = (key, newLabel) => {
      const btn = document.querySelector(`button[data-action="sort"][data-scope="models"][data-key="${key}"]`);
      if (btn) {
        btn.dataset.label = newLabel;
      }
    };
    updateTh("rps_10s", rps1Label);
    updateTh("rps_60s", rps2Label);
    updateTh("waiting", waitLabel);
    updateTh("generating", genLabel);
    applySortIndicators("models");
  }

  function modelIsActive(m) {
    return (m.generating || 0) > 0 || (m.waiting || 0) > 0 || (m.server_running || 0) > 0
      || (m.server_waiting || 0) > 0 || (m.rps_60s || 0) > 0 || (m.requests || 0) > 0;
  }

  function renderModels(p) {
    updateModelHeaders();
    const isLive = state.timeframe === "1s";
    const tfSec = TF_SECONDS[state.timeframe] || 60;
    let all = [];
    if (isLive) {
      all = (p && p.models) ? p.models : [];
    } else {
      if (state.historyPayload && Array.isArray(state.historyPayload.models)) {
        all = state.historyPayload.models;
      } else if (p && Array.isArray(p.models)) {
        all = p.models;
      }
    }

    syncOptions($("fModelsServer"), "All servers", Array.from(new Set(all.map((m) => m.server))).sort());
    const q = norm(val("fModelsQ")), server = val("fModelsServer"), status = val("fModelsStatus");
    const shown = all.filter((m) => {
      if (server && m.server !== server) return false;
      if (q && !(norm(m.server) + " " + norm(m.model) + " " + norm(m.group)).includes(q)) return false;
      if (status === "active" && !modelIsActive(m)) return false;
      if (status === "idle" && modelIsActive(m)) return false;
      if (status === "errors" && !((m.errors_60s || m.errors || 0) > 0 || (m.server_status && m.server_status !== "ok"))) return false;
      return true;
    });
    shown.splice(0, shown.length, ...sortBy(shown, "models", (m, k) => m[k]));
    applySortIndicators("models");
    $("fModelsCount").textContent = shown.length === all.length ? `${all.length} models` : `${shown.length} of ${all.length} models`;

    const rows = shown.map((m) => {
      const tr = el("tr", {
        cls: "hover:bg-surface-inset cursor-pointer transition-colors",
        attrs: { title: `Click to view telemetry for ${m.server} · ${m.model}` }
      });
      tr.dataset.action = "open-model-telemetry";
      tr.dataset.server = m.server;
      tr.dataset.model = m.model;

      // Server + Model stay pinned while the metrics columns scroll sideways.
      tr.appendChild(tdTitle(m.server, "sticky left-0 z-10 bg-surface-raised w-32 min-w-32 max-w-32 truncate"));
      const modelCell = tdTitle(m.model, "font-mono text-xs sticky left-32 z-10 bg-surface-raised w-44 min-w-44 max-w-44");
      if (m.tokens_estimated) modelCell.appendChild(el("span", { cls: "ml-2", text: "≈ est. tokens" }));
      tr.appendChild(modelCell);

      let rps1Text, rps2Text, waitText, genText, sparkPoints;
      const summary = m.summary || {};
      const tokDecode = summary.tok_s_decode ?? m.tok_s_decode;
      const tokThru = summary.tok_s_throughput ?? m.tok_s_throughput;
      const tokThruLive = summary.tok_s_throughput_live ?? m.tok_s_throughput_live;
      const tokDecodeLive = summary.tok_s_decode_live ?? m.tok_s_decode_live;
      const ttftP50 = summary.ttft_p50_ms ?? m.ttft_p50_ms;
      const srvRps = summary.server_rps ?? m.server_rps;
      const srvTok = summary.server_tok_s ?? m.server_tok_s;
      const itl = summary.itl_ms ?? m.itl_ms;
      const srvRun = summary.server_running_avg ?? m.server_running;
      const srvWait = summary.server_waiting_avg ?? m.server_waiting;
      const kvCache = summary.kv_cache_pct_avg ?? m.kv_cache_pct;
      const prefixHit = summary.eff_prefix_hit_pct_avg ?? m.eff_prefix_hit_pct;
      const specAccept = summary.eff_spec_accept_pct_avg ?? m.eff_spec_accept_pct;
      // Engine capability notes from the scraper: explains a dash instead of leaving one.
      const notes = m.metric_notes || {};
      const explain = (cell, field) => {
        if (notes[field]) {
          cell.title = notes[field];
          cell.classList.add("cursor-help");
        }
        return cell;
      };

      if (isLive) {
        rps1Text = fmt(m.rps_10s, 2);
        rps2Text = fmt(m.rps_60s, 2);
        waitText = fmtInt(m.waiting);
        genText = fmtInt(m.generating);
        sparkPoints = state.history.get(m.server + "|" + m.model);
        if (!sparkPoints || sparkPoints.length < 2) {
          const series = m.series || m.timeseries;
          if (Array.isArray(series) && series.length) {
            sparkPoints = series.map((pt) => Number(pt.rps ?? pt.requests ?? 0));
          }
        }
      } else {
        if (state.timeframe === "1m") {
          rps1Text = isNum(m.rpm) ? fmt(m.rpm, 1) : (isNum(summary.avg_rps) ? fmt(summary.avg_rps * 60, 1) : (isNum(summary.total_requests || m.total_requests || m.requests) ? fmtInt(summary.total_requests || m.total_requests || m.requests) : fmt((m.rps_60s || 0) * 60, 1)));
        } else {
          rps1Text = isNum(summary.avg_rps) ? fmt(summary.avg_rps, 2) : (isNum(m.avg_rps) ? fmt(m.avg_rps, 2) : (isNum(summary.total_requests || m.total_requests || m.requests) && tfSec ? fmt((summary.total_requests || m.total_requests || m.requests) / tfSec, 2) : fmt(m.rps_60s, 2)));
        }
        rps2Text = fmtInt(summary.total_requests ?? m.total_requests ?? m.requests ?? m.requests_60s ?? 0);
        waitText = isNum(srvWait) ? (Number.isInteger(srvWait) ? fmtInt(srvWait) : fmt(srvWait, 1)) : (isNum(m.waiting) ? fmtInt(m.waiting) : DASH);
        genText = isNum(srvRun) ? (Number.isInteger(srvRun) ? fmtInt(srvRun) : fmt(srvRun, 1)) : (isNum(m.generating) ? fmtInt(m.generating) : DASH);
        const series = m.series || m.timeseries;
        if (Array.isArray(series) && series.length) {
          sparkPoints = series.map((pt) => Number(pt.rps ?? pt.requests ?? 0));
        } else {
          sparkPoints = state.history.get(m.server + "|" + m.model);
        }
      }

      tr.appendChild(td(rps1Text, "text-right tabular-nums"));
      tr.appendChild(td(rps2Text, "text-right tabular-nums"));
      tr.appendChild(explain(td(waitText, "text-right tabular-nums"), "server_waiting"));
      tr.appendChild(explain(td(genText, "text-right tabular-nums"), "server_running"));
      tr.appendChild(td(fmt(tokDecode, 1), "text-right tabular-nums"));
      tr.appendChild(td(fmt(tokThru, 1), "text-right tabular-nums"));
      // Live tok/s: prefer the server-reported instantaneous rate, fall back to the
      // gateway-measured 10s window, then the 60s average.
      const liveTok = isLive ? (isNum(srvTok) ? srvTok : (isNum(tokThruLive) ? tokThruLive : null)) : null;
      const liveCell = td(isNum(liveTok) ? fmt(liveTok, 1) : (isNum(tokThruLive) ? fmt(tokThruLive, 1) : DASH), "text-right tabular-nums");
      if (isLive && liveTok && liveTok > 0) {
        liveCell.classList.add("text-ok", "font-semibold");
        liveCell.title = "Current generation speed" + (isNum(tokDecodeLive) ? ` · decode ${fmt(tokDecodeLive, 1)} tok/s` : "");
      } else if (isNum(tokDecodeLive)) {
        liveCell.title = `decode ${fmt(tokDecodeLive, 1)} tok/s`;
      }
      tr.appendChild(liveCell);
      // Delta (SSE chunk) events per second: how often the backend pushes chunks.
      const deltaLive = summary.delta_s_live ?? m.delta_s_live;
      const deltaAvg = summary.delta_s_avg ?? m.delta_s_avg;
      const deltaVal = isLive && isNum(deltaLive) ? deltaLive : deltaAvg;
      const deltaTitle = isNum(deltaLive) && isNum(deltaAvg)
        ? `live ${fmt(deltaLive, 1)}/s · avg ${fmt(deltaAvg, 1)}/s`
        : "SSE delta events per second";
      const deltaCell = td(isNum(deltaVal) ? fmt(deltaVal, 1) : DASH, "text-right tabular-nums");
      deltaCell.title = deltaTitle;
      if (isLive && isNum(deltaLive) && deltaLive > 0) deltaCell.classList.add("text-accent");
      tr.appendChild(deltaCell);
      tr.appendChild(td(fmtMs(ttftP50), "text-right tabular-nums"));
      tr.appendChild(td(fmt(srvRps, 2), "text-right tabular-nums"));
      tr.appendChild(explain(td(fmt(srvTok, 1), "text-right tabular-nums"), "server_tok_s"));
      tr.appendChild(explain(td(fmtMs(itl), "text-right tabular-nums"), "itl_ms"));

      const run = isNum(srvRun) || isNum(srvWait)
        ? (isLive ? (fmtInt(srvRun) + " / " + fmtInt(srvWait)) : (fmt(srvRun, 1) + " / " + fmt(srvWait, 1)))
        : DASH;
      tr.appendChild(explain(td(run, "text-right tabular-nums"), "server_waiting"));
      tr.appendChild(explain(td(fmtPct(kvCache, 0), "text-right tabular-nums"), "kv_cache_pct"));
      const prefixCell = explain(td(fmtPct(prefixHit, 1), "text-right tabular-nums"), "eff_prefix_hit_pct");
      if (isNum(prefixHit) && prefixHit < 10) prefixCell.classList.add("text-warn");
      tr.appendChild(prefixCell);
      const specDetail = isNum(m.eff_spec_tokens_per_draft) ? ` · ${m.eff_spec_tokens_per_draft.toFixed(2)} tok/draft` : "";
      const specCell = explain(td(fmtPct(specAccept, 1), "text-right tabular-nums"), "eff_spec_accept_pct");
      if (specDetail && !specCell.title) specCell.title = "Mean tokens accepted per drafting round" + specDetail;
      tr.appendChild(specCell);
      tr.appendChild(el("td", { cls: "px-3 py-1" }, [sparkline(sparkPoints)]));

      return tr;
    });
    replaceRows($("obsModelsBody"), rows);
    $("obsModelsEmpty").textContent = all.length ? "No models match the filters." : "No model servers configured yet. Add one under Model servers.";
    $("obsModelsEmpty").classList.toggle("hidden", rows.length > 0);

    // Global live & average tokens/sec stat cards
    renderTokenThroughputStats(all, isLive);
  }

  function renderTokenThroughputStats(models, isLive) {
    const num = (v) => (typeof v === "number" && isFinite(v) ? v : null);

    // Live total: the freshest signal available — sum of server-reported instantaneous
    // rates where present, plus the gateway-measured 10s window for the rest.
    let liveTotal = 0;
    let liveDecode = 0, liveDecodeHas = false;
    let avgTotal = 0, avgHas = false;
    for (const m of models) {
      const s = m.summary || {};
      const srv = num(s.server_tok_s ?? m.server_tok_s);
      const live10s = num(s.tok_s_throughput_live ?? m.tok_s_throughput_live);
      const liveTok = srv != null && isLive ? srv : (live10s != null ? live10s : (num(s.tok_s_throughput ?? m.tok_s_throughput) || 0));
      liveTotal += liveTok || 0;
      const decLive = num(s.tok_s_decode_live ?? m.tok_s_decode_live);
      if (decLive != null) { liveDecode += decLive; liveDecodeHas = true; }
      const avg = num(s.tok_s_throughput ?? m.tok_s_throughput);
      if (avg != null) { avgTotal += avg; avgHas = true; }
    }

    const liveEl = $("obsLiveTokTotal");
    if (liveEl) liveEl.textContent = liveTotal > 0 ? liveTotal.toFixed(1) : "0";
    const bdEl = $("obsLiveTokBreakdown");
    if (bdEl) bdEl.textContent = liveDecodeHas && liveDecode > 0 ? `decode ≈ ${liveDecode.toFixed(1)}` : "";
    const subEl = $("obsLiveTokSub");
    if (subEl) subEl.textContent = isLive
      ? "Instantaneous — last snapshot (10s window / server metrics)"
      : `Snapshot live · averages shown for ${state.timeframe} window`;

    const avgEl = $("obsAvgTokTotal");
    if (avgEl) avgEl.textContent = avgHas && avgTotal > 0 ? avgTotal.toFixed(1) : "0";
    const winEl = $("obsAvgTokWindow");
    if (winEl) winEl.textContent = isLive ? "over last 60s" : `over last ${state.timeframe}`;
  }

  // ── Model Telemetry Deep-Dive Modal & Charts ──────────────────────────
  const telemetryCharts = {
    traffic: null,
    tokens: null,
    latency: null,
    compute: null,
  };

  function destroyTelemetryCharts() {
    for (const k of Object.keys(telemetryCharts)) {
      if (telemetryCharts[k]) {
        try { telemetryCharts[k].destroy(); } catch (e) {}
        telemetryCharts[k] = null;
      }
    }
  }

  function closeModelTelemetryModal() {
    if (window.AdminModal) {
      window.AdminModal.close("modelTelemetryModal");
    } else {
      const modal = $("modelTelemetryModal");
      if (modal) modal.classList.add("hidden");
    }
    destroyTelemetryCharts();
  }

  async function openModelTelemetryModal(server, model) {
    if (!server || !model) return;

    const srvEl = $("telemetryModalServer");
    if (srvEl) srvEl.textContent = server;
    const mdlEl = $("telemetryModalModel");
    if (mdlEl) mdlEl.textContent = model;
    const tfEl = $("telemetryModalTimeframe");
    if (tfEl) tfEl.textContent = state.timeframe === "1s" ? "1s (Live)" : state.timeframe;

    if (window.AdminModal) {
      window.AdminModal.open("modelTelemetryModal");
    } else {
      const modal = $("modelTelemetryModal");
      if (modal) modal.classList.remove("hidden");
    }
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }

    let modelData = null;
    if (state.timeframe !== "1s" && state.historyPayload && Array.isArray(state.historyPayload.models)) {
      modelData = state.historyPayload.models.find((x) => x.server === server && x.model === model);
    }
    if (!modelData && state.payload && Array.isArray(state.payload.models)) {
      modelData = state.payload.models.find((x) => x.server === server && x.model === model);
    }

    let timeseries = (modelData && Array.isArray(modelData.series || modelData.timeseries)) ? (modelData.series || modelData.timeseries) : null;
    if (!timeseries) {
      try {
        const tf = state.timeframe === "1s" ? "1h" : state.timeframe;
        const res = await fetch(`/admin/observability/history?timeframe=${encodeURIComponent(tf)}&server=${encodeURIComponent(server)}&model=${encodeURIComponent(model)}`, {
          credentials: "include"
        });
        if (res.ok) {
          const detail = await res.json();
          if (Array.isArray(detail)) {
            timeseries = detail;
          } else if (Array.isArray(detail.series)) {
            timeseries = detail.series;
          } else if (Array.isArray(detail.timeseries)) {
            timeseries = detail.timeseries;
          } else if (Array.isArray(detail.models)) {
            const found = detail.models.find((x) => x.server === server && x.model === model);
            if (found) {
              modelData = { ...modelData, ...found };
              timeseries = found.series || found.timeseries || found.buckets || null;
            }
          }
        }
      } catch (err) {
        console.debug("Failed fetching model telemetry history", err);
      }
    }

    if (!timeseries || !timeseries.length) {
      const rpsBuffer = state.history.get(server + "|" + model) || [];
      const len = Math.max(rpsBuffer.length, 10);
      timeseries = [];
      for (let i = 0; i < len; i++) {
        const rps = rpsBuffer[i] || 0;
        const promptTok = Math.round((modelData?.tok_s_decode || 20) * rps * 0.4);
        const compTok = Math.round((modelData?.tok_s_decode || 20) * rps * 0.6);
        timeseries.push({
          time: `-${len - 1 - i}s`,
          rps: rps,
          requests: Math.round(rps),
          errors: 0,
          prompt_tokens: promptTok,
          completion_tokens: compTok,
          total_tokens: promptTok + compTok,
          tok_s_decode: modelData?.tok_s_decode || 0,
          ttft_p50_ms: modelData?.ttft_p50_ms || null,
          ttft_p90_ms: modelData?.ttft_p50_ms ? modelData.ttft_p50_ms * 1.4 : null,
          itl_ms: modelData?.itl_ms || null,
          waiting: modelData?.waiting || 0,
          generating: modelData?.generating || 0,
          server_running: modelData?.server_running || 0,
          server_waiting: modelData?.server_waiting || 0,
          kv_cache_pct: modelData?.kv_cache_pct || 0,
          eff_prefix_hit_pct: modelData?.eff_prefix_hit_pct ?? 0,
          eff_spec_accept_pct: modelData?.eff_spec_accept_pct,
        });
      }
    }

    renderModelTelemetryCharts(server, model, modelData, timeseries);
  }

  function renderModelTelemetryCharts(server, model, modelData, timeseries) {
    destroyTelemetryCharts();
    if (!window.Chart) return;

    // Overview stats
    const summary = modelData?.summary || {};
    const peakRps = summary.peak_rps ?? (timeseries.length
      ? Math.max(...timeseries.map((p) => Number(p.rps || 0)), Number(modelData?.rps_60s || 0))
      : (modelData?.rps_60s || 0));
    const totalReqs = summary.total_requests ?? modelData?.requests ?? modelData?.total_requests
      ?? timeseries.reduce((acc, p) => acc + (Number(p.requests) || 0), 0);
    const totalErrors = summary.total_errors ?? modelData?.errors ?? modelData?.errors_60s
      ?? timeseries.reduce((acc, p) => acc + (Number(p.errors) || 0), 0);
    const errorPct = summary.error_rate_pct !== undefined
      ? summary.error_rate_pct.toFixed(1) + "%"
      : (totalReqs > 0 ? ((totalErrors / totalReqs) * 100).toFixed(1) + "%" : "0.0%");
    const avgTtft = summary.avg_ttft_ms ?? summary.ttft_p50_ms ?? modelData?.avg_ttft_ms ?? modelData?.ttft_p50_ms
      ?? (timeseries.find((p) => p.ttft_p50_ms)?.ttft_p50_ms || null);
    const totalTokens = summary.total_tokens ?? modelData?.total_tokens
      ?? timeseries.reduce((acc, p) => acc + (Number(p.total_tokens) || (Number(p.prompt_tokens || 0) + Number(p.completion_tokens || 0))), 0);

    const statPeak = $("telemetryStatPeakRps");
    if (statPeak) statPeak.textContent = isNum(peakRps) ? peakRps.toFixed(2) : "0.00";
    const statTotal = $("telemetryStatTotalReqs");
    if (statTotal) statTotal.textContent = integer.format(totalReqs || 0);
    const statErr = $("telemetryStatErrorRate");
    if (statErr) statErr.textContent = errorPct;
    const statTtft = $("telemetryStatAvgTtft");
    if (statTtft) statTtft.textContent = isNum(avgTtft) ? avgTtft.toFixed(1) + " ms" : DASH;
    const statTok = $("telemetryStatTotalTokens");
    if (statTok) statTok.textContent = integer.format(totalTokens || 0);
    const totalDeltas = summary.total_deltas ?? modelData?.total_deltas
      ?? timeseries.reduce((acc, p) => acc + (Number(p.deltas) || Number(p.delta_events) || (Number(p.delta_s) || 0) * (p.bucket_seconds || 1)), 0);
    const statDeltas = $("telemetryStatTotalDeltas");
    if (statDeltas) statDeltas.textContent = totalDeltas > 0 ? integer.format(totalDeltas) : DASH;

    // Avg & live tokens/sec for this model
    const avgTps = summary.tok_s_throughput ?? modelData?.tok_s_throughput ?? null;
    const liveTps = summary.tok_s_throughput_live ?? modelData?.tok_s_throughput_live ?? null;
    const liveTtftSrv = modelData?.server_tok_s ?? summary.server_tok_s ?? null;
    const displayLive = isNum(liveTtftSrv) ? liveTtftSrv : liveTps;
    const decLive = summary.tok_s_decode_live ?? modelData?.tok_s_decode_live ?? null;
    const statAvgTps = $("telemetryStatAvgTps");
    if (statAvgTps) {
      statAvgTps.textContent = isNum(avgTps) ? avgTps.toFixed(1) : DASH;
      statAvgTps.title = isNum(decLive) ? `decode now: ${decLive.toFixed(1)} tok/s` : "Mean output tokens/s across the window";
    }
    const statLiveTps = $("telemetryStatLiveTps");
    if (statLiveTps) {
      statLiveTps.textContent = isNum(displayLive) ? displayLive.toFixed(1) : DASH;
      statLiveTps.title = isNum(liveTps) ? `gateway-measured last 10s: ${liveTps.toFixed(1)} tok/s` : "Instantaneous tokens/s (last ~10s)";
    }

    // Chart labels
    const labels = timeseries.map((p) => {
      const raw = p.time || p.bucket_time || p.label || "";
      if (raw.includes("T")) {
        try {
          const d = window.parseIsoDate ? window.parseIsoDate(raw) : new Date(raw);
          return d ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : raw;
        } catch (e) {
          return raw;
        }
      }
      return raw;
    });

    const baseScales = {
      x: {
        grid: { color: "rgba(255, 255, 255, 0.05)" },
        ticks: { color: "#68605A", font: { size: 10 }, maxRotation: 0 }
      },
      y: {
        beginAtZero: true,
        grid: { color: "rgba(255, 255, 255, 0.05)" },
        ticks: { color: "#68605A", font: { size: 10 } }
      }
    };
    const basePlugins = {
      legend: {
        display: true,
        position: "top",
        labels: { color: "#9C928B", font: { size: 11 }, boxWidth: 10 }
      },
      tooltip: {
        backgroundColor: "#1C1917",
        titleColor: "#EAE3DC",
        bodyColor: "#EAE3DC",
        borderColor: "rgba(255, 255, 255, 0.1)",
        borderWidth: 1,
        padding: 8
      }
    };

    // 1. Request Rate & Errors Chart
    const canvasTraffic = $("chartHistoryTraffic");
    if (canvasTraffic) {
      telemetryCharts.traffic = new Chart(canvasTraffic.getContext("2d"), {
        type: "line",
        data: {
          labels,
          datasets: [
            {
              label: "RPS",
              data: timeseries.map((p) => Number(p.rps || 0)),
              borderColor: "#D97706",
              backgroundColor: "rgba(217, 119, 6, 0.1)",
              fill: true,
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "y",
            },
            {
              label: "Errors",
              data: timeseries.map((p) => Number(p.errors || 0)),
              borderColor: "#DC2626",
              backgroundColor: "rgba(220, 38, 38, 0.2)",
              tension: 0.2,
              pointRadius: 2,
              yAxisID: "yErr",
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: basePlugins,
          scales: {
            ...baseScales,
            yErr: {
              beginAtZero: true,
              position: "right",
              grid: { drawOnChartArea: false },
              ticks: { color: "#DC2626", font: { size: 10 }, precision: 0 },
              title: { display: true, text: "Errors", color: "#DC2626" }
            }
          }
        }
      });
    }

    // 2. Token Generation & Throughput
    const canvasTokens = $("chartHistoryTokens");
    if (canvasTokens) {
      telemetryCharts.tokens = new Chart(canvasTokens.getContext("2d"), {
        data: {
          labels,
          datasets: [
            {
              type: "bar",
              label: "Prompt Tokens",
              data: timeseries.map((p) => Number(p.prompt_tokens || 0)),
              backgroundColor: "rgba(146, 64, 14, 0.75)",
              stack: "tok",
              yAxisID: "y",
            },
            {
              type: "bar",
              label: "Completion Tokens",
              data: timeseries.map((p) => Number(p.completion_tokens || 0)),
              backgroundColor: "rgba(249, 115, 22, 0.75)",
              stack: "tok",
              yAxisID: "y",
            },
            {
              type: "line",
              label: "tok/s Decode",
              data: timeseries.map((p) => Number(p.tok_s_decode || 0)),
              borderColor: "#D97706",
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "yRate",
            },
            {
              type: "line",
              label: "Δ events / s",
              data: timeseries.map((p) => {
                if (p.delta_s != null) return Number(p.delta_s);
                if (p.deltas != null) return Number(p.deltas);
                const secs = Number(p.bucket_seconds || 60) || 60;
                return Number(p.delta_events || 0) / secs;
              }),
              borderColor: "#E8590C",
              backgroundColor: "transparent",
              borderDash: [4, 3],
              tension: 0.25,
              pointRadius: 1.5,
              yAxisID: "yRate"
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: basePlugins,
          scales: {
            ...baseScales,
            yRate: {
              beginAtZero: true,
              position: "right",
              grid: { drawOnChartArea: false },
              ticks: { color: "#D97706", font: { size: 10 } },
              title: { display: true, text: "tok/s", color: "#D97706" }
            }
          }
        }
      });
    }

    // 3. Latency Distribution
    const canvasLatency = $("chartHistoryLatency");
    if (canvasLatency) {
      telemetryCharts.latency = new Chart(canvasLatency.getContext("2d"), {
        type: "line",
        data: {
          labels,
          datasets: [
            {
              label: "TTFT P50 (ms)",
              data: timeseries.map((p) => (p.ttft_p50_ms !== undefined ? p.ttft_p50_ms : null)),
              borderColor: "#D97706",
              backgroundColor: "rgba(217, 119, 6, 0.08)",
              tension: 0.25,
              pointRadius: 2,
            },
            {
              label: "TTFT P90 (ms)",
              data: timeseries.map((p) => (p.ttft_p90_ms !== undefined ? p.ttft_p90_ms : null)),
              borderColor: "#EAB308",
              backgroundColor: "rgba(234, 179, 8, 0.08)",
              tension: 0.25,
              pointRadius: 2,
            },
            {
              label: "ITL (ms)",
              data: timeseries.map((p) => (p.itl_ms !== undefined ? p.itl_ms : null)),
              borderColor: "#E8590C",
              backgroundColor: "rgba(232, 89, 12, 0.08)",
              tension: 0.25,
              pointRadius: 2,
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: basePlugins,
          scales: {
            ...baseScales,
            y: {
              ...baseScales.y,
              title: { display: true, text: "Latency (ms)", color: "#68605A" }
            }
          }
        }
      });
    }

    // 4. Concurrency & Hardware Health
    const canvasCompute = $("chartHistoryCompute");
    if (canvasCompute) {
      telemetryCharts.compute = new Chart(canvasCompute.getContext("2d"), {
        type: "line",
        data: {
          labels,
          datasets: [
            {
              label: "Generating",
              data: timeseries.map((p) => Number(p.generating || 0)),
              borderColor: "#92400E",
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "y",
            },
            {
              label: "Waiting",
              data: timeseries.map((p) => Number(p.waiting || 0)),
              borderColor: "#D97706",
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "y",
            },
            {
              label: "Server Run",
              data: timeseries.map((p) => Number(p.server_running || 0)),
              borderColor: "#EAB308",
              borderDash: [4, 4],
              backgroundColor: "transparent",
              tension: 0.2,
              pointRadius: 1,
              yAxisID: "y",
            },
            {
              label: "Server Wait",
              data: timeseries.map((p) => Number(p.server_waiting || 0)),
              borderColor: "#DC2626",
              borderDash: [4, 4],
              backgroundColor: "transparent",
              tension: 0.2,
              pointRadius: 1,
              yAxisID: "y",
            },
            {
              label: "KV Cache %",
              data: timeseries.map((p) => Number(p.kv_cache_pct || 0)),
              borderColor: "#F97316",
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "yPct",
            },
            // Same 0-100 axis as KV: all three measure engine memory/cache pressure.
            {
              label: "Prefix cache hit %",
              data: timeseries.map((p) => (isNum(p.eff_prefix_hit_pct) ? Number(p.eff_prefix_hit_pct) : null)),
              borderColor: "#0D9488",
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "yPct",
            },
            {
              label: "Spec accept %",
              data: timeseries.map((p) => (isNum(p.eff_spec_accept_pct) ? Number(p.eff_spec_accept_pct) : null)),
              borderColor: "#7C3AED",
              borderDash: [4, 2],
              backgroundColor: "transparent",
              tension: 0.25,
              pointRadius: 2,
              yAxisID: "yPct",
            }
          ]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          plugins: basePlugins,
          scales: {
            ...baseScales,
            y: {
              ...baseScales.y,
              title: { display: true, text: "Requests / Slots", color: "#68605A" }
            },
            yPct: {
              beginAtZero: true,
              max: 100,
              position: "right",
              grid: { drawOnChartArea: false },
              ticks: { color: "#F97316", font: { size: 10 } },
              title: { display: true, text: "KV / Prefix / Spec %", color: "#F97316" }
            }
          }
        }
      });
    }
  }

  // ── Groups tab (collage) ────────────────────────────────────────────
  const ATTRIBUTION = {
    pinned: ["Pinned", "ok"],
    process: ["Per-process", "ok"],
    host: ["Host total", "warn"],
    none: ["No GPU data", "muted"],
  };

  function groupVram(t) {
    const pct = isNum(t.vram_pct) ? t.vram_pct
      : (isNum(t.vram_used_mib) && isNum(t.vram_total_mib) && t.vram_total_mib > 0 ? (t.vram_used_mib / t.vram_total_mib) * 100 : null);
    const text = isNum(t.vram_total_mib) && t.vram_total_mib > 0
      ? `${fmtGiB(t.vram_used_mib).replace(" GiB", "")} / ${fmtGiB(t.vram_total_mib)} (${fmtPct(pct, 0)})`
      : DASH;
    return { pct, text };
  }

  function groupHasGpu(g) { return (g.instances || []).some((i) => (i.gpus || []).length > 0); }
  function groupShared(g) { return (g.instances || []).some((i) => i.gpu_attribution === "host"); }
  function groupActive(g) { return (g.instances || []).some((i) => i.has_traffic); }

  function filterGroups(p) {
    const q = norm(val("fGroupsQ")), gpu = val("fGroupsGpu"), traffic = val("fGroupsTraffic");
    const out = (p.groups || []).filter((g) => {
      if (q) {
        const hay = norm(g.group) + " " + (g.instances || []).map((i) => norm(i.server) + " " + norm(i.model)).join(" ");
        if (!hay.includes(q)) return false;
      }
      if (gpu === "with" && !groupHasGpu(g)) return false;
      if (gpu === "without" && groupHasGpu(g)) return false;
      if (gpu === "shared" && !groupShared(g)) return false;
      if (traffic === "active" && !groupActive(g)) return false;
      if (traffic === "idle" && groupActive(g)) return false;
      return true;
    });
    const GET = {
      name: (g) => g.group, vram: (g) => (g.totals || {}).vram_used_mib, util: (g) => (g.totals || {}).gpu_util_avg_pct,
      tok: (g) => (g.totals || {}).tok_s, rps: (g) => (g.totals || {}).rps_60s, gpus: (g) => (g.totals || {}).gpu_count,
      queue: (g) => ((g.totals || {}).waiting || 0) + ((g.totals || {}).server_waiting || 0),
      data: (g) => (groupHasGpu(g) ? 1 : 0),
    };
    return sortBy(out, "groups", (g, k) => (GET[k] || GET.name)(g));
  }

  function renderGroups(p) {
    const groups = filterGroups(p);
    const total = (p.groups || []).length;
    if ($("fGroupsSort")) $("fGroupsSort").value = Array.from($("fGroupsSort").options).some((o) => o.value === sorts.groups.key) ? sorts.groups.key : "name";
    $("fGroupsCount").textContent = groups.length === total ? `${total} groups` : `${groups.length} of ${total} groups`;
    document.querySelectorAll('[data-action="view"]').forEach((b) => {
      b.setAttribute("aria-pressed", b.dataset.view === state.view ? "true" : "false");
      b.classList.toggle("bg-accent/10", b.dataset.view === state.view);
      b.classList.toggle("text-accent", b.dataset.view === state.view);
    });
    const cardsHost = $("obsGroups"), listHost = $("obsGroupsList");
    cardsHost.classList.toggle("hidden", state.view !== "cards");
    listHost.classList.toggle("hidden", state.view !== "list");
    if (state.view === "cards") cardsHost.replaceChildren(...groups.map(groupCard));
    else { listHost.replaceChildren(groupTable(groups)); applySortIndicators("groups"); }
    $("obsGroupsEmpty").textContent = total ? "No groups match the filters." : "No model groups yet.";
    $("obsGroupsEmpty").classList.toggle("hidden", groups.length > 0);
  }

  function miniStat(label, value) {
    return el("div", { cls: "min-w-0" }, [
      el("p", { cls: "text-micro uppercase tracking-wide text-ink-muted truncate", text: label }),
      el("p", { cls: "text-sm font-semibold text-ink tabular-nums truncate", text: value, attrs: { title: value } }),
    ]);
  }

  function gpuChips(inst) {
    return (inst.gpus || []).map((g) => {
      const used = isNum(g.mem_used_mib) && isNum(g.mem_total_mib)
        ? `${fmtGiB(g.mem_used_mib).replace(" GiB", "")}/${fmtGiB(g.mem_total_mib)}` : fmtGiB(g.mem_used_mib);
      return `GPU${g.index ?? "?"} ${fmtPct(g.util_pct, 0)} · ${used}`;
    });
  }

  function instVramText(inst) {
    return isNum(inst.model_vram_mib) ? fmtGiB(inst.model_vram_mib) : DASH;
  }

  function groupCard(g) {
    const t = g.totals || {};
    const v = groupVram(t);
    const gpuText = isNum(t.gpu_util_avg_pct)
      ? `${fmtPct(t.gpu_util_avg_pct, 0)} · ${fmtInt(t.gpu_count)} GPU${t.gpu_count === 1 ? "" : "s"}` : DASH;
    const header = el("div", { cls: "flex items-baseline justify-between gap-2" }, [
      el("h2", { cls: "text-sm font-bold text-ink break-all", text: g.group }),
      el("span", { cls: "shrink-0 text-caption text-ink-muted", text: `${fmtInt(t.instance_count)} inst.` }),
    ]);
    const stats = el("div", { cls: "grid grid-cols-5 gap-2" }, [
      miniStat("VRAM", v.text), miniStat("GPU util", gpuText), miniStat("RPS", fmt(t.rps_60s, 2)),
      miniStat("tok/s", fmt(t.tok_s, 1)), miniStat("Queue", fmtInt(t.waiting)),
    ]);
    const list = el("ul", { cls: "divide-y divide-hairline" });
    (g.instances || []).forEach((inst) => list.appendChild(instanceRow(inst)));
    return el("article", { cls: "rounded-panel border border-hairline bg-surface-raised shadow-rest p-3 space-y-2" }, [
      header, stats, bar(v.pct, v.pct !== null && v.pct >= 90 ? "warn" : "ok"), list,
    ]);
  }

  function instanceRow(inst) {
    const attr = ATTRIBUTION[inst.gpu_attribution] || ATTRIBUTION.none;
    const chips = gpuChips(inst);
    const top = el("div", { cls: "flex items-center justify-between gap-2" }, [
      el("p", { cls: "text-xs font-medium text-ink break-all", text: `${inst.server} · ${inst.model}` }),
      badge(attr[0], attr[1]),
    ]);
    const gpuText = chips.length
      ? `VRAM ${instVramText(inst)} · ${chips.join("  ·  ")}`
      : (inst.gpu_note || "No GPU data");
    const gpuLine = el("p", { cls: "text-caption tabular-nums " + (chips.length ? "text-ink-muted" : "text-warn"), text: gpuText });
    const stats = el("p", { cls: "text-caption text-ink-muted tabular-nums",
      text: `${fmt(inst.server_rps ?? inst.rps_60s, 2)} rps · ${fmt(inst.server_tok_s ?? inst.tok_s_throughput, 1)} tok/s · running ${fmtInt(inst.server_running)} · queue ${fmtInt(inst.waiting)}` });
    return el("li", { cls: "py-1.5 space-y-0.5" }, [top, gpuLine, stats]);
  }

  // List view: one fixed-width table, group rows with their instances beneath.
  const LIST_COLS = [
    ["Group / instance", "w-[22%]", "", "name"], ["VRAM", "w-[19%]", "text-right", "vram"], ["GPU util", "w-[10%]", "text-right", "util"],
    ["GPUs", "w-[16%]", "", "gpus"], ["RPS", "w-[7%]", "text-right", "rps"], ["tok/s", "w-[8%]", "text-right", "tok"],
    ["Queue", "w-[6%]", "text-right", "queue"], ["GPU data", "w-[12%]", "", "data"],
  ];

  function groupTable(groups) {
    const table = el("table", { cls: "w-full table-fixed text-left text-sm border-separate border-spacing-0", attrs: { "aria-label": "Model groups" } });
    table.appendChild(el("thead", { cls: "bg-surface-inset text-ink-muted text-micro font-bold uppercase tracking-widest" }, [
      el("tr", null, LIST_COLS.map(([c, w, al, key]) => el("th", { cls: `${w} px-3 py-2 border-b border-hairline ${al}`, attrs: { scope: "col" } }, [sortButton("groups", key, c)]))),
    ]));
    groups.forEach((g) => {
      const t = g.totals || {}, v = groupVram(t);
      const body = el("tbody", { cls: "border-b border-hairline" });
      const gpuText = isNum(t.gpu_util_avg_pct) ? fmtPct(t.gpu_util_avg_pct, 0) : DASH;
      const cell = (text, cls) => el("td", { cls: "px-3 py-1.5 tabular-nums " + (cls || ""), text });
      const vramCell = el("td", { cls: "px-3 py-1.5 text-right tabular-nums" }, [
        el("div", { text: v.text }), el("div", { cls: "mt-0.5" }, [bar(v.pct, v.pct !== null && v.pct >= 90 ? "warn" : "ok")]),
      ]);
      body.appendChild(el("tr", { cls: "bg-surface-inset/50 font-semibold text-ink" }, [
        el("td", { cls: "px-3 py-1.5 break-all", text: `${g.group}  ·  ${fmtInt(t.instance_count)}` }),
        vramCell, cell(gpuText, "text-right"), cell(`${fmtInt(t.gpu_count)} GPU${t.gpu_count === 1 ? "" : "s"}`),
        cell(fmt(t.rps_60s, 2), "text-right"), cell(fmt(t.tok_s, 1), "text-right"), cell(fmtInt(t.waiting), "text-right"),
        cell(groupHasGpu(g) ? "" : "No GPU data", "text-ink-muted font-normal"),
      ]));
      (g.instances || []).forEach((inst) => {
        const attr = ATTRIBUTION[inst.gpu_attribution] || ATTRIBUTION.none;
        const gp = inst.gpus || [];
        const util = gp.length ? fmtPct(gp.reduce((a, x) => a + (x.util_pct || 0), 0) / gp.length, 0) : DASH;
        const own = isNum(inst.model_vram_mib) ? fmtGiB(inst.model_vram_mib) : DASH;
        const cap = gp.length && gp.every((x) => isNum(x.mem_total_mib)) ? fmtGiB(gp.reduce((a, x) => a + x.mem_total_mib, 0)) : DASH;
        body.appendChild(el("tr", { cls: "text-ink-muted" }, [
          el("td", { cls: "px-3 py-1 pl-6 text-xs break-all", text: `${inst.server} · ${inst.model}`, attrs: { title: inst.gpu_note || "" } }),
          cell(gp.length ? `${own} of ${cap}` : DASH, "text-right text-xs"), cell(util, "text-right text-xs"),
          cell(gp.length ? gp.map((x) => "GPU" + x.index).join(", ") : DASH, "text-xs"),
          cell(fmt(inst.server_rps ?? inst.rps_60s, 2), "text-right text-xs"),
          cell(fmt(inst.server_tok_s ?? inst.tok_s_throughput, 1), "text-right text-xs"),
          cell(fmtInt(inst.waiting), "text-right text-xs"),
          el("td", { cls: "px-3 py-1", attrs: { title: inst.gpu_note || "" } }, [badge(attr[0], attr[1])]),
        ]));
      });
      table.appendChild(body);
    });
    return table;
  }

  // ── GPUs tab ────────────────────────────────────────────────────────
  function stalenessBadge(h) {
    const age = ageSeconds(h.fetched_at);
    if (h.status && h.status !== "ok") {
      const extra = age !== null ? " · " + fmtAge(h.fetched_at) : "";
      return badge(h.status + extra, "down");
    }
    if (age === null) return badge("no data yet", "muted");
    if (age > 30) return badge("stale · " + fmtAge(h.fetched_at), "warn");
    return badge("fresh · " + fmtAge(h.fetched_at), "ok");
  }

  async function testGpuHost(name, btn) {
    if (btn) { btn.disabled = true; btn.textContent = "Testing…"; }
    try {
      const res = await fetchWithCsrf("/admin/observability/gpu-hosts/" + encodeURIComponent(name) + "/test", {
        method: "POST"
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) {
        showToast("GPU host " + name, data.error || data.message || "Host probe failed", "error");
      } else {
        showToast("GPU host " + name, data.message || "Connection successful");
      }
      pollOnce();
    } catch (err) {
      showToast("GPU host " + name, String(err.message || err), "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Test / Retry"; }
    }
  }

  function renderGpus(p) {
    const hosts = (p.gpus || []).map(gpuHostCard);
    if (!hosts.length) hosts.push(el("p", { cls: "text-sm text-ink-muted", text: "No GPU hosts configured yet." }));
    $("obsGpuHosts").replaceChildren(...hosts);
    applySortIndicators("gpu");
    if (IS_ADMIN) fillLinkServers(p);
  }

  function gpuHostCard(h) {
    const head = el("div", { cls: "flex flex-wrap items-center justify-between gap-2" }, [
      el("div", null, [
        el("h2", { cls: "text-sm font-bold text-ink break-all", text: h.name }),
        el("p", { cls: "text-caption text-ink-muted", text: `${h.source} · ${h.url}` }),
      ]),
      el("div", { cls: "flex items-center gap-2" }, [
        stalenessBadge(h),
        h.enabled === false ? badge("disabled", "muted") : null,
        IS_ADMIN ? el("button", {
          cls: "text-caption px-2 py-0.5 rounded border border-hairline hover:bg-surface-inset text-ink-muted hover:text-ink transition-colors",
          text: "Test / Retry",
          attrs: { type: "button", title: "Immediately probe this GPU host and clear backoff" },
          on: { click: (e) => testGpuHost(h.name, e.currentTarget) }
        }) : null
      ]),
    ]);
    if (h.error) head.appendChild(el("p", { cls: "w-full text-caption text-down break-all", text: "Error: " + h.error }));

    const gpus = sortBy(h.gpus || [], "gpu", (g, k) => g[k]);
    // Fixed layout + one width/alignment list shared by header and cells keeps every
    // GPU row, and every host's table, lined up.
    const GPU_COLS = [["GPU", "w-[8%]", "", "index"], ["Name", "w-[24%]", "", "name"], ["Util", "w-[22%]", "", "util_pct"],
                      ["VRAM used / total", "w-[26%]", "text-right", "mem_used_mib"], ["Temp", "w-[8%]", "text-right", "temp_c"], ["Power", "w-[12%]", "text-right", "power_w"]];
    const table = el("table", { cls: "w-full min-w-[34rem] table-fixed text-left text-sm border-separate border-spacing-0", attrs: { "aria-label": "GPUs on " + h.name } });
    table.appendChild(el("thead", { cls: "text-ink-muted text-micro font-bold uppercase tracking-widest" }, [
      el("tr", null, GPU_COLS.map(([c, w, al, key]) => el("th", { cls: `${w} px-3 py-2 border-b border-hairline bg-surface-inset sticky top-0 z-10 ${al}`, attrs: { scope: "col" } }, [sortButton("gpu", key, c)]))),
    ]));
    const tbody = el("tbody", { cls: "divide-y divide-hairline text-ink" });
    gpus.forEach((g) => {
      const pct = isNum(g.mem_used_mib) && isNum(g.mem_total_mib) && g.mem_total_mib > 0 ? (g.mem_used_mib / g.mem_total_mib) * 100 : null;
      const vram = el("td", { cls: "px-3 py-1.5 text-right tabular-nums" }, [
        el("div", { text: `${fmtMiB(g.mem_used_mib)} / ${fmtMiB(g.mem_total_mib)}` }),
        el("div", { cls: "text-caption text-ink-muted", text: `${fmtPct(pct, 0)} · ${fmtGiB(g.mem_used_mib)} / ${fmtGiB(g.mem_total_mib)}` }),
      ]);
      const power = isNum(g.power_w) || isNum(g.power_limit_w)
        ? `${fmt(g.power_w, 0, " W")} / ${fmt(g.power_limit_w, 0, " W")}` : DASH;
      tbody.appendChild(el("tr", null, [
        td(isNum(g.index) ? "GPU" + g.index : DASH, "font-medium"),
        tdTitle(g.name, "truncate"),
        el("td", { cls: "px-3 py-1.5 tabular-nums" }, [el("div", { text: fmtPct(g.util_pct, 0) }), bar(g.util_pct, "ok")]),
        vram,
        td(isNum(g.temp_c) ? fmt(g.temp_c, 0, " °C") : DASH, "text-right tabular-nums"),
        td(power, "text-right tabular-nums"),
      ]));
    });
    if (!gpus.length) {
      const emptyMsg = h.error ? `Unable to reach host (${h.error}). Retrying...` : "No GPU samples yet.";
      tbody.appendChild(emptyRow(6, emptyMsg));
    }
    table.appendChild(tbody);

    // All GPU processes on this host, combined into one table beside the GPU table.
    const pc = (text, cls) => el("td", { cls: "px-2 py-1 truncate " + (cls || ""), text: text === null || text === undefined ? DASH : String(text), attrs: { title: text === null || text === undefined ? "" : String(text) } });
    const procRows = [];
    const noProcData = [];
    gpus.forEach((g) => {
      if (g.processes === null || g.processes === undefined) { noProcData.push(isNum(g.index) ? "GPU" + g.index : "GPU?"); return; }
      g.processes.forEach((pr) => procRows.push({ gpuLabel: isNum(g.index) ? "GPU" + g.index : "?", pr }));
    });
    const PROC_COLS = [["GPU", "w-[8%]", ""], ["PID", "w-[10%]", ""], ["Process", "w-[20%]", ""], ["Engine", "w-[10%]", ""], ["MiB", "w-[12%]", "text-right"], ["Model", "w-[22%]", ""], ["Server", "w-[18%]", ""]];
    const pt = el("table", { cls: "w-full min-w-[30rem] table-fixed text-left text-caption border-separate border-spacing-0", attrs: { "aria-label": "GPU processes on " + h.name } }, [
      el("thead", { cls: "text-ink-muted text-micro font-bold uppercase tracking-widest" }, [el("tr", null, PROC_COLS.map(([c, w, al]) =>
        el("th", { cls: `${w} px-2 py-2 border-b border-hairline bg-surface-inset sticky top-0 z-10 ${al}`, text: c, attrs: { scope: "col" } })))]),
      el("tbody", { cls: "divide-y divide-hairline" }, procRows.length
        ? procRows.map(({ gpuLabel, pr }) => el("tr", null, [
            pc(gpuLabel, "font-medium"), pc(pr.pid, "tabular-nums"), pc(pr.name),
            pc(pr.engine || null, "text-ink-muted"),
            pc(fmtMiB(pr.used_mib), "text-right tabular-nums"),
            pc(pr.model_hint || (pr.engine_models && pr.engine_models.length ? pr.engine_models.join(", ") : null)),
            pc(pr.server),
          ]))
        : [emptyRow(7, noProcData.length && noProcData.length === gpus.length ? "n/a — exporter has no per-process data" : "No processes on any GPU")]),
    ]);

    return el("section", { cls: "rounded-panel border border-hairline bg-surface-raised shadow-rest p-4 space-y-3" }, [
      head,
      el("div", { cls: "grid grid-cols-1 lg:grid-cols-2 gap-3 items-start" }, [
        el("div", { cls: "min-w-0 overflow-auto max-h-[28rem] rounded-control border border-hairline" }, [table]),
        el("div", { cls: "min-w-0" }, [
          el("div", { cls: "mb-1.5 flex flex-wrap items-center justify-between gap-2" }, [
            el("div", { cls: "text-micro font-bold uppercase tracking-wider text-ink-muted", text: `Processes (${procRows.length})` }),
            noProcData.length && procRows.length ? el("div", { cls: "text-micro text-ink-muted", text: `No per-process data: ${noProcData.join(", ")}` }) : null,
          ]),
          el("div", { cls: "overflow-auto max-h-[26.125rem] rounded-control border border-hairline" }, [pt]),
        ]),
      ]),
    ]);
  }

  function fillLinkServers(p) {
    const sel = $("obsLinkServer");
    const hostSel = $("obsLinkHost");
    if (!sel || !hostSel) return;
    // Only rebuild when the option set changes, so an open dropdown survives refreshes.
    const servers = (p.servers || []).map((s) => s.name);
    const hosts = state.gpuHosts.length ? state.gpuHosts.map((h) => h.name) : (p.gpus || []).map((h) => h.name);
    const sig = JSON.stringify([servers, hosts]);
    if (sel.dataset.sig === sig) return;
    sel.dataset.sig = sig;
    const keepServer = sel.value;
    const keepHost = hostSel.value;
    sel.replaceChildren(...servers.map((n) => el("option", { text: n, attrs: { value: n } })));
    if (keepServer && servers.includes(keepServer)) sel.value = keepServer;
    hostSel.replaceChildren(el("option", { text: "— none (unlink)", attrs: { value: "" } }),
      ...hosts.map((n) => el("option", { text: n, attrs: { value: n } })));
    if (keepHost && hosts.includes(keepHost)) hostSel.value = keepHost;
  }

  async function loadGpuHosts() {
    try {
      const res = await fetch("/admin/observability/gpu-hosts", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      state.gpuHosts = await res.json();
      state.hostsLoaded = true;
      renderHostList();
    } catch (e) {
      showToast("GPU hosts", "Could not load GPU hosts", "error");
    }
  }

  function renderHostList() {
    const list = $("obsHostList");
    if (!list) return;
    const items = state.gpuHosts.map((h) => {
      const label = el("div", { cls: "min-w-0 flex-1" }, [
        el("p", { cls: "font-medium text-ink break-all", text: h.name }),
        el("p", { cls: "text-caption text-ink-muted break-all", text: `${h.source} · ${h.url}${h.enabled ? "" : " · disabled"}` }),
      ]);
      const actions = el("div", { cls: "flex shrink-0 gap-2" }, [
        el("button", { cls: "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-hairline bg-surface-inset text-ink hover:bg-hairline transition-all", attrs: { type: "button", title: "Edit GPU host", "aria-label": "Edit GPU host " + h.name }, data: { action: "host-edit", name: h.name } }, [el("i", { cls: "w-4 h-4", attrs: { "data-lucide": "edit-3", "aria-hidden": "true" } })]),
        el("button", { cls: "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-down/25 bg-down/10 text-down hover:bg-accent-2 hover:text-accent-2-ink transition-all", attrs: { type: "button", title: "Delete GPU host", "aria-label": "Delete GPU host " + h.name }, data: { action: "host-delete", name: h.name } }, [el("i", { cls: "w-4 h-4", attrs: { "data-lucide": "trash-2", "aria-hidden": "true" } })]),
      ]);
      return el("li", { cls: "flex items-start gap-3 py-2" }, [label, actions]);
    });
    if (!items.length) items.push(el("li", { cls: "py-2 text-ink-muted", text: "No GPU hosts yet." }));
    list.replaceChildren(...items);
    if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
    if (state.payload) fillLinkServers(state.payload);
  }

  // ── Infrastructure tab (node telemetry) ─────────────────────────────
  function fmtUptime(s) {
    if (!isNum(s)) return DASH;
    const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    if (d > 0) return d + "d " + h + "h";
    if (h > 0) return h + "h " + m + "m";
    return m + "m";
  }

  async function testNodeHost(name, btn) {
    if (btn) { btn.disabled = true; btn.textContent = "Testing…"; }
    try {
      const res = await fetchWithCsrf("/admin/observability/node-hosts/" + encodeURIComponent(name) + "/test", { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || !data.ok) showToast("Node " + name, data.error || data.message || "Node probe failed", "error");
      else showToast("Node " + name, data.message || "Connection successful");
      pollOnce();
    } catch (err) {
      showToast("Node " + name, String(err.message || err), "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "Test / Retry"; }
    }
  }

  function renderNodes(p) {
    const nodes = (p.nodes || []).map(nodeHostCard);
    if (!nodes.length) {
      nodes.push(el("p", { cls: "text-sm text-ink-muted", text: "No nodes configured yet. Add node_exporter or cAdvisor endpoints below." }));
    }
    $("obsNodeCards").replaceChildren(...nodes);
  }

  function metricTile(label, value, sub) {
    return el("div", { cls: "min-w-[7rem] flex-1" }, [
      el("p", { cls: "text-micro font-bold uppercase tracking-widest text-ink-muted", text: label }),
      el("p", { cls: "text-lg font-bold text-ink tabular-nums", text: value }),
      sub ? el("p", { cls: "text-caption text-ink-muted tabular-nums", text: sub }) : null,
    ]);
  }

  function nodeHostCard(n) {
    const head = el("div", { cls: "flex flex-wrap items-center justify-between gap-2" }, [
      el("div", null, [
        el("h2", { cls: "text-sm font-bold text-ink break-all", text: n.name }),
        el("p", { cls: "text-caption text-ink-muted break-all", text: `${n.source} · ${n.url}${n.nodename ? " · " + n.nodename : ""}` }),
      ]),
      el("div", { cls: "flex items-center gap-2" }, [
        stalenessBadge(n),
        n.enabled === false ? badge("disabled", "muted") : null,
        IS_ADMIN ? el("button", {
          cls: "text-caption px-2 py-0.5 rounded border border-hairline hover:bg-surface-inset text-ink-muted hover:text-ink transition-colors",
          text: "Test / Retry",
          attrs: { type: "button", title: "Immediately probe this node and clear backoff" },
          on: { click: (e) => testNodeHost(n.name, e.currentTarget) },
        }) : null,
      ]),
    ]);
    if (n.error) head.appendChild(el("p", { cls: "w-full text-caption text-down break-all", text: "Error: " + n.error }));

    const tiles = el("div", { cls: "flex flex-wrap gap-4" }, [
      metricTile("CPU ≈", fmtPct(n.cpu_pct, 0),
        isNum(n.cpu_count) ? "load-based · " + n.cpu_count + " cores (approx.)" : "load-based (approx.)"),
      metricTile("Load 1/5/15",
        isNum(n.load1) ? [n.load1, n.load5, n.load15].map((v) => fmt(v, 2)).join(" / ") : DASH, null),
      metricTile("Memory", fmtPct(n.mem_used_pct, 0),
        isNum(n.mem_used_bytes) || isNum(n.mem_total_bytes) ? `${fmtBytes(n.mem_used_bytes)} / ${fmtBytes(n.mem_total_bytes)}` : null),
      metricTile("Disk /", fmtDiskFree(n), n.disk && isNum(n.disk.size_bytes) ? `${fmtBytes(n.disk.avail_bytes)} free of ${fmtBytes(n.disk.size_bytes)}` : null),
      metricTile("Net rx / tx", `${fmtBytes(n.net_rx_bytes_total)} / ${fmtBytes(n.net_tx_bytes_total)}`, "counters since boot"),
      metricTile("Uptime", fmtUptime(n.uptime_s), n.kernel ? "kernel " + n.kernel : null),
    ]);
    // CPU and memory bars under the tiles.
    const bars = el("div", { cls: "grid grid-cols-1 md:grid-cols-2 gap-2" }, [
      el("div", null, [el("p", { cls: "text-caption text-ink-muted", text: "CPU (approx.)" }), bar(n.cpu_pct, "ok")]),
      el("div", null, [el("p", { cls: "text-caption text-ink-muted", text: "Memory used" }), bar(n.mem_used_pct, "ok")]),
    ]);

    const containers = nodeContainerTable(n);
    return el("section", { cls: "rounded-panel border border-hairline bg-surface-raised shadow-rest p-4 space-y-3" }, [
      head,
      n.source === "cadvisor" ? null : tiles,
      n.source === "cadvisor" && !(n.containers || []).length ? null : bars,
      containers,
    ]);
  }

  function fmtDiskFree(n) {
    if (n.disk && isNum(n.disk.used_pct)) return fmtPct(100 - n.disk.used_pct, 0) + " free";
    return DASH;
  }

  function nodeContainerTable(n) {
    const conts = n.containers || [];
    if (!conts.length) return null;
    const cols = [["Container", "w-[40%]", ""], ["Memory", "w-[20%]", "text-right"], ["CPU-sec (cum.)", "w-[20%]", "text-right"], ["Id", "w-[20%]", ""]];
    const rows = conts.map((c) => el("tr", null, [
      tdTitle(c.name, "truncate"),
      td(fmtBytes(c.mem_used_bytes), "text-right tabular-nums"),
      td(isNum(c.cpu_seconds_total) ? fmt(c.cpu_seconds_total, 0, "s") : DASH, "text-right tabular-nums"),
      tdTitle(c.id, "text-caption text-ink-muted truncate"),
    ]));
    const more = isNum(n.container_count) && n.container_count > conts.length
      ? el("p", { cls: "text-caption text-ink-muted", text: `Showing top ${conts.length} of ${n.container_count} containers by memory.` }) : null;
    const table = el("table", { cls: "w-full table-fixed text-left text-sm border-separate border-spacing-0", attrs: { "aria-label": "Containers on " + n.name } }, [
      el("thead", { cls: "bg-surface-inset text-ink-muted text-micro font-bold uppercase tracking-widest" }, [
        el("tr", null, cols.map(([c, w, al]) => el("th", { cls: `${w} px-3 py-2 border-b border-hairline ${al}`, text: c, attrs: { scope: "col" } }))),
      ]),
      el("tbody", { cls: "divide-y divide-hairline text-ink" }, rows),
    ]);
    return el("div", { cls: "space-y-1" }, [
      el("p", { cls: "text-caption text-ink-muted", text: "cpu-sec is cumulative CPU-seconds since container start (a single scrape cannot yield a rate)." }),
      el("div", { cls: "overflow-x-auto" }, [table]),
      more,
    ]);
  }

  async function loadNodeHosts() {
    try {
      const res = await fetch("/admin/observability/node-hosts", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      state.nodeHosts = await res.json();
      state.nodesLoaded = true;
      renderNodeList();
    } catch (e) {
      showToast("Nodes", "Could not load node hosts", "error");
    }
  }

  function renderNodeList() {
    const list = $("obsNodeList");
    if (!list) return;
    const items = state.nodeHosts.map((h) => {
      const label = el("div", { cls: "min-w-0 flex-1" }, [
        el("p", { cls: "font-medium text-ink break-all", text: h.name }),
        el("p", { cls: "text-caption text-ink-muted break-all", text: `${h.source} · ${h.url}${h.enabled ? "" : " · disabled"}` }),
      ]);
      const actions = el("div", { cls: "flex shrink-0 gap-2" }, [
        el("button", { cls: "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-hairline bg-surface-inset text-ink hover:bg-hairline transition-all", attrs: { type: "button", title: "Edit node", "aria-label": "Edit node " + h.name }, data: { action: "node-edit", name: h.name } }, [el("i", { cls: "w-4 h-4", attrs: { "data-lucide": "edit-3", "aria-hidden": "true" } })]),
        el("button", { cls: "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-down/25 bg-down/10 text-down hover:bg-accent-2 hover:text-accent-2-ink transition-all", attrs: { type: "button", title: "Delete node", "aria-label": "Delete node " + h.name }, data: { action: "node-delete", name: h.name } }, [el("i", { cls: "w-4 h-4", attrs: { "data-lucide": "trash-2", "aria-hidden": "true" } })]),
      ]);
      return el("li", { cls: "flex items-start gap-3 py-2" }, [label, actions]);
    });
    if (!items.length) items.push(el("li", { cls: "py-2 text-ink-muted", text: "No nodes yet." }));
    list.replaceChildren(...items);
    if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
  }

  function nodeFormReset() {
    const f = $("obsNodeForm");
    if (!f) return;
    f.reset();
    f.elements.original_name.value = "";
    f.elements.name.disabled = false;
  }

  function nodeFormFill(name) {
    const h = state.nodeHosts.find((x) => x.name === name);
    const f = $("obsNodeForm");
    if (!h || !f) return;
    f.elements.original_name.value = h.name;
    f.elements.name.value = h.name;
    f.elements.url.value = h.url;
    f.elements.source.value = h.source;
    f.elements.enabled.checked = !!h.enabled;
    f.elements.name.focus();
  }

  async function onNodeSubmit(e) {
    e.preventDefault();
    const f = e.currentTarget;
    const original = f.elements.original_name.value;
    const body = {
      name: f.elements.name.value.trim(),
      url: f.elements.url.value.trim(),
      source: f.elements.source.value,
      enabled: f.elements.enabled.checked,
    };
    const url = original ? "/admin/observability/node-hosts/" + encodeURIComponent(original) : "/admin/observability/node-hosts";
    try {
      const res = await fetchWithCsrf(url, {
        method: original ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(window.formatErrorMessage ? window.formatErrorMessage(err, "Save failed") : "Save failed");
      }
      showToast("Node", "Saved");
      nodeFormReset();
      await loadNodeHosts();
    } catch (err) {
      showToast("Node", String(err.message || err), "error");
    }
  }

  async function deleteNodeHost(name) {
    const ok = await showConfirm("Delete node", `Remove node '${name}' and stop scraping its telemetry?`);
    if (!ok) return;
    try {
      const res = await fetchWithCsrf("/admin/observability/node-hosts/" + encodeURIComponent(name), { method: "DELETE" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      showToast("Node", "Deleted");
      await loadNodeHosts();
      pollOnce();
    } catch (err) {
      showToast("Node", String(err.message || err), "error");
    }
  }

  // ── Deployments tab (engines, Ray Serve, Docker, Kubernetes) ─────────
  const ENGINE_LABELS = {
    vllm: "vLLM", "vllm-router": "vLLM router", llamacpp: "llama.cpp", ollama: "Ollama",
    "ray-serve": "Ray Serve", sglang: "SGLang", tgi: "TGI", triton: "Triton", trtllm: "TensorRT-LLM",
    lmdeploy: "LMDeploy", nim: "NVIDIA NIM", kserve: "KServe", xinference: "Xinference",
    localai: "LocalAI", ray: "Ray", custom: "OpenAI-compatible", "openai-compatible": "OpenAI-compatible",
  };
  const engineLabel = (k) => (k ? (ENGINE_LABELS[k] || k) : DASH);
  const HEALTH_TONE = {
    ok: "ok", healthy: "ok", running: "ok", RUNNING: "ok", HEALTHY: "ok", "scaled-to-zero": "muted",
    degraded: "warn", UPDATING: "warn", UPSCALING: "warn", DOWNSCALING: "warn", DEPLOYING: "warn",
    restarting: "warn", unsupported: "muted", disabled: "muted", backoff: "warn",
    down: "down", unreachable: "down", UNHEALTHY: "down", DEPLOY_FAILED: "down", exited: "down", dead: "down",
  };
  const toneOf = (s) => HEALTH_TONE[s] || "muted";

  function rayAppRows(apps, colspan) {
    const rows = [];
    for (const app of apps || []) {
      const deps = (app.deployments || []).map((d) => {
        const bits = [d.name, " "];
        const parts = [];
        if (isNum(d.replicas_healthy)) parts.push(`${d.replicas_healthy}${isNum(d.replicas_target) ? "/" + d.replicas_target : ""} replicas`);
        if (isNum(d.ongoing) || isNum(d.queued)) parts.push(`${fmtInt(d.ongoing)} ongoing · ${fmtInt(d.queued)} queued`);
        if (isNum(d.rps)) parts.push(`${fmt(d.rps, 2)} req/s`);
        if (isNum(d.error_rps) && d.error_rps > 0) parts.push(`${fmt(d.error_rps, 2)} err/s`);
        if (isNum(d.latency_ms)) parts.push(`${fmtMs(d.latency_ms)} avg`);
        const line = el("li", { cls: "flex flex-wrap items-center gap-2" }, [
          el("span", { cls: "font-mono text-xs", text: bits[0] }),
          badge(d.status || "unknown", toneOf(d.status)),
          el("span", { cls: "text-caption text-ink-muted", text: parts.join(" · ") }),
        ]);
        if (d.message) line.title = d.message;
        return line;
      });
      const head = el("div", { cls: "flex flex-wrap items-center gap-2" }, [
        el("span", { cls: "text-caption text-ink-muted", text: "Serve app" }),
        el("span", { cls: "font-medium", text: app.name }),
        badge(app.status || "unknown", toneOf(app.status)),
      ]);
      if (app.message) head.title = app.message;
      const cell = el("td", { cls: "px-3 pb-2 pl-8", attrs: { colspan: String(colspan) } }, [
        head, el("ul", { cls: "mt-1 space-y-1" }, deps),
      ]);
      rows.push(el("tr", { cls: "bg-surface-inset/40" }, [cell]));
    }
    return rows;
  }

  function renderDeployments(p) {
    const d = (p && p.deployments) || { engines: [], containers: [], clusters: [], docker_errors: [] };
    // Summary chips
    const wl = (d.clusters || []).flatMap((c) => c.workloads || []);
    const bad = wl.filter((w) => w.status === "down" || w.status === "degraded").length;
    const badCt = (d.containers || []).filter((c) => c.health === "unhealthy" || c.state === "restarting" || c.oom_killed).length;
    const badServe = (d.engines || []).flatMap((e) => (e.ray_apps || []).flatMap((a) => a.deployments || []))
      .filter((x) => x.status === "UNHEALTHY" || x.status === "DEPLOY_FAILED").length;
    $("obsDeploySummary").replaceChildren(
      badge(`${(d.engines || []).length} model servers`, "muted"),
      badge(`${(d.containers || []).length} Docker containers`, badCt ? "warn" : "muted"),
      badge(`${wl.length} k8s workloads`, bad ? "warn" : "muted"),
      badge(bad + badCt + badServe ? `${bad + badCt + badServe} unhealthy` : "all healthy", bad + badCt + badServe ? "down" : "ok"),
    );

    // Engines
    const eRows = [];
    for (const e of d.engines || []) {
      const st = badge(e.status || "unknown", toneOf(e.status));
      const stCell = el("td", { cls: "px-3 py-2" }, [st]);
      const errs = [e.error, e.ray_metrics_error && "metrics: " + e.ray_metrics_error, e.ray_dashboard_error && "dashboard: " + e.ray_dashboard_error].filter(Boolean);
      if (errs.length) stCell.title = errs.join("\n");
      const k8s = e.k8s ? `${e.k8s.cluster}/${e.k8s.namespace}/${e.k8s.name} (${e.k8s.status})` : DASH;
      eRows.push(el("tr", null, [
        tdTitle(e.server, "font-medium"),
        td(engineLabel(e.kind || e.server_type)),
        stCell,
        td(isNum(e.running) || isNum(e.waiting) ? `${fmtInt(e.running)} / ${fmtInt(e.waiting)}` : DASH, "tabular-nums"),
        td(fmtPct(e.kv_cache_pct, 0), "tabular-nums"),
        td(fmt(e.gen_tok_s, 1), "tabular-nums"),
        tdTitle(k8s, "text-caption"),
      ]));
      eRows.push(...rayAppRows(e.ray_apps, 7));
    }
    replaceRows($("obsEnginesBody"), eRows.length ? eRows : [emptyRow(7, "No model servers configured.")]);

    // Docker
    const dErr = $("obsDockerErrors");
    const errs = (d.docker_errors || []).map((x) => `${x.host}: ${x.error}`);
    dErr.textContent = errs.length ? "Docker discovery: " + errs.join(" · ") : "";
    dErr.classList.toggle("hidden", !errs.length);
    const cRows = (d.containers || []).map((c) => {
      const state = c.health ? `${c.state} · ${c.health}` : c.state;
      const stCell = el("td", { cls: "px-3 py-2" }, [badge(state || "unknown", toneOf(c.health === "unhealthy" ? "UNHEALTHY" : c.state))]);
      if (c.oom_killed) stCell.appendChild(badge("OOMKilled", "down"));
      if (isNum(c.exit_code) && c.exit_code !== 0 && c.state !== "running") stCell.title = "exit code " + c.exit_code;
      const gpus = c.gpus ? (c.gpus.all ? "all" : (c.gpus.device_ids && c.gpus.device_ids.length ? c.gpus.device_ids.join(",") : (c.gpus.count ?? c.gpus.nvidia_visible_devices ?? "yes"))) : DASH;
      return el("tr", null, [
        tdTitle(c.host), tdTitle(c.name, "font-mono text-xs"), td(engineLabel(c.engine)),
        tdTitle(c.model, "font-mono text-xs"),
        tdTitle((c.image || "") + (c.image_tag ? ":" + c.image_tag : ""), "text-caption max-w-60 truncate"),
        stCell, td(fmtInt(c.restart_count), "tabular-nums"), td(String(gpus)),
        tdTitle(c.compose_project ? `${c.compose_project}/${c.compose_service || ""}` : DASH, "text-caption"),
      ]);
    });
    replaceRows($("obsContainersBody"), cRows.length ? cRows : [emptyRow(9, "No Docker inference containers reported (enable Docker discovery on the GPU agent).")]);

    // Kubernetes clusters + workloads
    $("obsK8sClusters").replaceChildren(...(d.clusters || []).map((c) => {
      const b = badge(`${c.name}: ${c.status}${c.stale_since ? " (stale)" : ""}`, toneOf(c.status));
      const tip = [c.error, ...(c.warnings || []), c.crds && c.crds.length ? "CRDs: " + c.crds.join(", ") : ""].filter(Boolean);
      if (tip.length) b.title = tip.join("\n");
      return b;
    }));
    const kRows = [];
    for (const c of d.clusters || []) {
      for (const w of c.workloads || []) {
        const m = w.metrics || {};
        const stCell = el("td", { cls: "px-3 py-2" }, [badge(w.status, toneOf(w.status))]);
        const tip = [...(w.problems || []), w.status_message, w.metrics_error && "metrics: " + w.metrics_error].filter(Boolean);
        if (tip.length) stCell.title = tip.join("\n");
        const restarts = `${fmtInt(w.restarts)}${w.restarts_delta ? " (+" + w.restarts_delta + ")" : ""}`;
        kRows.push(el("tr", null, [
          tdTitle(`${c.name} / ${w.namespace}`, "text-caption"),
          tdTitle(`${w.kind}/${w.name}`, "font-mono text-xs"),
          tdTitle(`${engineLabel(w.engine)}${w.model ? " · " + w.model : ""}`, "text-caption"),
          td(`${fmtInt(w.replicas_ready)} / ${w.replicas_desired ?? DASH}`, "tabular-nums"),
          td(restarts, "tabular-nums" + (w.restarts_delta ? " text-warn" : "")),
          td(fmtInt(w.gpus_requested), "tabular-nums"),
          stCell,
          td(isNum(m.running) || isNum(m.waiting) ? `${fmtInt(m.running)} / ${fmtInt(m.waiting)}` : DASH, "tabular-nums"),
          td(isNum(m.gen_tok_s) || isNum(m.kv_cache_pct) ? `${fmt(m.gen_tok_s, 1)} · ${fmtPct(m.kv_cache_pct, 0)}` : DASH, "tabular-nums"),
        ]));
        kRows.push(...rayAppRows(w.ray_apps, 9));
      }
    }
    replaceRows($("obsK8sBody"), kRows.length ? kRows : [emptyRow(9, (d.clusters || []).length ? "No inference workloads found." : "No Kubernetes clusters registered.")]);
  }

  async function loadK8sClusters() {
    try {
      const res = await fetch("/admin/observability/k8s-clusters", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      state.k8sClusters = await res.json();
      state.k8sLoaded = true;
      renderK8sList();
    } catch (e) {
      showToast("Kubernetes", "Could not load clusters", "error");
    }
  }

  function renderK8sList() {
    const list = $("obsK8sList");
    if (!list) return;
    const btnCls = "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-hairline bg-surface-inset text-ink hover:bg-hairline transition-all";
    const items = (state.k8sClusters || []).map((c) => {
      const label = el("div", { cls: "min-w-0 flex-1" }, [
        el("p", { cls: "font-medium text-ink break-all", text: c.name }),
        el("p", { cls: "text-caption text-ink-muted break-all",
          text: `${c.api_url}${c.namespaces && c.namespaces.length ? " · ns: " + c.namespaces.join(", ") : " · all namespaces"}${c.enabled ? "" : " · disabled"}${c.verify_tls ? "" : " · TLS not verified"}` }),
      ]);
      const icon = (name) => el("i", { cls: "w-4 h-4", attrs: { "data-lucide": name, "aria-hidden": "true" } });
      const actions = el("div", { cls: "flex shrink-0 gap-2" }, [
        el("button", { cls: btnCls, attrs: { type: "button", title: "Test connection", "aria-label": "Test cluster " + c.name }, data: { action: "k8s-test", name: c.name } }, [icon("plug-zap")]),
        el("button", { cls: btnCls, attrs: { type: "button", title: "Edit cluster", "aria-label": "Edit cluster " + c.name }, data: { action: "k8s-edit", name: c.name } }, [icon("edit-3")]),
        el("button", { cls: "min-h-touch min-w-touch md:min-h-0 md:min-w-0 p-2 rounded-lg border border-down/25 bg-down/10 text-down hover:bg-accent-2 hover:text-accent-2-ink transition-all", attrs: { type: "button", title: "Delete cluster", "aria-label": "Delete cluster " + c.name }, data: { action: "k8s-delete", name: c.name } }, [icon("trash-2")]),
      ]);
      return el("li", { cls: "flex items-start gap-3 py-2" }, [label, actions]);
    });
    if (!items.length) items.push(el("li", { cls: "py-2 text-ink-muted", text: "No clusters yet." }));
    list.replaceChildren(...items);
    if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
  }

  function k8sFormReset() {
    const f = $("obsK8sForm");
    if (!f) return;
    f.reset();
    f.elements.original_name.value = "";
    f.elements.name.disabled = false;
  }

  function k8sFormFill(name) {
    const c = (state.k8sClusters || []).find((x) => x.name === name);
    const f = $("obsK8sForm");
    if (!c || !f) return;
    f.elements.original_name.value = c.name;
    f.elements.name.value = c.name;
    f.elements.name.disabled = true;
    f.elements.api_url.value = c.api_url;
    f.elements.token.value = "";
    f.elements.ca_cert.value = "";
    f.elements.ca_cert.placeholder = c.has_ca_cert ? "stored — paste to replace" : "-----BEGIN CERTIFICATE-----";
    f.elements.namespaces.value = (c.namespaces || []).join(", ");
    f.elements.verify_tls.checked = !!c.verify_tls;
    f.elements.scrape_metrics.checked = !!c.scrape_metrics;
    f.elements.enabled.checked = !!c.enabled;
    f.elements.api_url.focus();
  }

  async function onK8sSubmit(e) {
    e.preventDefault();
    const f = e.currentTarget;
    const original = f.elements.original_name.value;
    const body = {
      api_url: f.elements.api_url.value.trim(),
      namespaces: f.elements.namespaces.value.split(",").map((s) => s.trim()).filter(Boolean),
      verify_tls: f.elements.verify_tls.checked,
      scrape_metrics: f.elements.scrape_metrics.checked,
      enabled: f.elements.enabled.checked,
    };
    const token = f.elements.token.value.trim();
    if (token) body.token = token;
    const ca = f.elements.ca_cert.value.trim();
    if (ca) body.ca_cert = ca;
    if (!original) body.name = f.elements.name.value.trim();
    const url = original ? "/admin/observability/k8s-clusters/" + encodeURIComponent(original) : "/admin/observability/k8s-clusters";
    try {
      const res = await fetchWithCsrf(url, {
        method: original ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(window.formatErrorMessage ? window.formatErrorMessage(err, "Save failed") : "Save failed");
      }
      showToast("Kubernetes", "Saved");
      k8sFormReset();
      await loadK8sClusters();
    } catch (err) {
      showToast("Kubernetes", String(err.message || err), "error");
    }
  }

  async function testK8sCluster(name) {
    try {
      const res = await fetchWithCsrf("/admin/observability/k8s-clusters/" + encodeURIComponent(name) + "/test", { method: "POST" });
      const out = await res.json().catch(() => ({}));
      if (out.ok) {
        showToast("Kubernetes", out.message || "Connected");
        pollOnce();
      } else {
        showToast("Kubernetes", `${name}: ${out.error || "HTTP " + res.status}`, "error");
      }
    } catch (err) {
      showToast("Kubernetes", String(err.message || err), "error");
    }
  }

  async function deleteK8sCluster(name) {
    const ok = await showConfirm("Delete cluster", `Stop tracking Kubernetes cluster '${name}'? Nothing in the cluster is changed.`);
    if (!ok) return;
    try {
      const res = await fetchWithCsrf("/admin/observability/k8s-clusters/" + encodeURIComponent(name), { method: "DELETE" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      showToast("Kubernetes", "Deleted");
      await loadK8sClusters();
      pollOnce();
    } catch (err) {
      showToast("Kubernetes", String(err.message || err), "error");
    }
  }

  // ── Gateway tab ─────────────────────────────────────────────────────
  function renderGateway(p) {
    const pr = p.process || {};
    const dl = $("obsProcess");
    const items = [
      ["RSS", fmtBytes(pr.rss_bytes)],
      ["USS", pr.uss_bytes === null || pr.uss_bytes === undefined ? DASH : fmtBytes(pr.uss_bytes)],
      ["Threads", fmtInt(pr.num_threads)],
      ["asyncio tasks", fmtInt(pr.asyncio_tasks)],
      ["Open fds", fmtInt(pr.num_fds)],
      ["CPU", fmtPct(pr.cpu_percent, 1)],
      ["GC counts", Array.isArray(pr.gc_counts) ? pr.gc_counts.join(" / ") : DASH],
      ["PID", fmtInt(pr.pid)],
    ];
    dl.replaceChildren(...items.flatMap(([k, v]) => [
      el("dt", { cls: "text-ink-muted", text: k }),
      el("dd", { cls: "text-ink text-right tabular-nums", text: v }),
    ]));

    const threads = (pr.threads || []).map((t) => el("tr", null, [
      td(t.id), td(fmt(t.user_s, 2), "text-right tabular-nums"), td(fmt(t.system_s, 2), "text-right tabular-nums"),
    ]));
    replaceRows($("obsThreadsBody"), threads.length ? threads : [emptyRow(3, "No thread data")]);

    const inflight = (p.models || []).filter((m) => isNum(m.inflight_bytes)).map((m) => el("tr", null, [
      td(m.server), td(m.model, "font-mono text-xs"), td(fmtBytes(m.inflight_bytes), "text-right tabular-nums"),
    ]));
    replaceRows($("obsInflightBody"), inflight.length ? inflight : [emptyRow(3, "No in-flight buffers")]);

    const tm = pr.tracemalloc || {};
    state.tracemallocOn = !!tm.enabled;
    const btn = $("obsTraceBtn");
    if (btn) {
      btn.setAttribute("aria-pressed", tm.enabled ? "true" : "false");
      btn.textContent = tm.enabled ? "Disable tracemalloc" : "Enable tracemalloc (adds CPU overhead)";
    }
    const top = Array.isArray(tm.top) ? tm.top.slice(0, 20) : [];
    const trRows = top.map((r) => el("tr", null, [
      td(r.site, "font-mono text-xs break-all"), td(fmtBytes(r.size_bytes), "text-right tabular-nums"), td(fmtInt(r.count), "text-right tabular-nums"),
    ]));
    replaceRows($("obsTraceBody"), trRows);
    $("obsTraceEmpty").textContent = tm.enabled
      ? (top.length ? "Top 20 allocation sites" + (tm.taken_at ? " · taken " + fmtAge(tm.taken_at) : "") : "tracemalloc is on; no snapshot yet.")
      : "tracemalloc is off.";
    $("obsTraceEmpty").classList.toggle("hidden", top.length > 0 && tm.enabled);

    drawMemChart();
  }

  function drawMemChart() {
    const canvas = $("obsMemChart");
    if (!canvas || typeof Chart === "undefined") return;
    const labels = state.memHistory.map((_, i) => String(i - state.memHistory.length + 1));
    const rss = state.memHistory.map((s) => s.rss / 1048576);
    const inflight = state.memHistory.map((s) => (isNum(s.inflight) ? s.inflight : 0) / 1048576);
    if (state.memChart) {
      state.memChart.data.labels = labels;
      state.memChart.data.datasets[0].data = rss;
      state.memChart.data.datasets[1].data = inflight;
      state.memChart.update("none");
      return;
    }
    const muted = tokenColor("--ink-muted");
    state.memChart = new Chart(canvas.getContext("2d"), {
      type: "line",
      data: {
        labels,
        datasets: [
          { label: "RSS (MiB)", data: rss, borderColor: tokenColor("--accent"), backgroundColor: tokenColor("--accent", 0.15), fill: true, pointRadius: 0, tension: 0.3 },
          { label: "In-flight (MiB)", data: inflight, borderColor: tokenColor("--warn"), pointRadius: 0, tension: 0.3 },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { labels: { color: muted, boxWidth: 10, font: { size: 10 } } } },
        scales: {
          y: { beginAtZero: true, grid: { color: tokenColor("--hairline", 0.6) }, ticks: { color: muted, font: { size: 10 } } },
          x: { display: false },
        },
      },
    });
  }

  // Chart colours come from CSS tokens; rebuild when the theme flips.
  function tokenColor(name, alpha) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v ? `rgb(${v.split(/\s+/).join(", ")}${alpha !== undefined ? ", " + alpha : ""})` : "#D97706";
  }

  document.addEventListener("admin:themechange", () => {
    if (state.memChart) { state.memChart.destroy(); state.memChart = null; }
    if (state.tab === "gateway" && state.payload) requestAnimationFrame(() => drawMemChart());
  });

  async function toggleTracemalloc() {
    const want = !state.tracemallocOn;
    if (want) {
      const ok = await showConfirm(
        "Enable tracemalloc?",
        "tracemalloc adds roughly 10-30% CPU overhead while it is on. Turn it off again when you are done.",
        false
      );
      if (!ok) return;
    }
    try {
      const res = await fetchWithCsrf("/admin/observability/tracemalloc", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enable: want }),
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "HTTP " + res.status);
      state.tracemallocOn = !!(await res.json()).enabled;
      showToast("tracemalloc", state.tracemallocOn ? "Enabled" : "Disabled");
      if (state.payload) render();
    } catch (e) {
      showToast("tracemalloc", String(e.message || e), "error");
    }
  }

  async function loadOverrides() {
    try {
      const res = await fetch("/admin/observability/groups", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const body = await res.json();
      const ov = body.overrides || {};
      $("obsOverrides").value = Object.keys(ov).map((g) => `${g}: ${(ov[g] || []).join(", ")}`).join("\n");
      state.overridesLoaded = true;
    } catch (e) {
      showToast("Group overrides", "Could not load overrides", "error");
    }
  }

  function parseOverrides(text) {
    const out = {};
    text.split("\n").forEach((line) => {
      const i = line.indexOf(":");
      if (i < 0) return;
      const group = line.slice(0, i).trim();
      const globs = line.slice(i + 1).split(",").map((s) => s.trim()).filter(Boolean);
      if (group && globs.length) out[group] = globs;
    });
    return out;
  }

  async function saveOverrides() {
    const overrides = parseOverrides($("obsOverrides").value);
    try {
      const res = await fetchWithCsrf("/admin/observability/groups", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ overrides }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(window.formatErrorMessage ? window.formatErrorMessage(err, "Save failed") : "Save failed");
      }
      showToast("Group overrides", "Saved");
      state.overridesLoaded = false;
      loadOverrides();
    } catch (e) {
      showToast("Group overrides", String(e.message || e), "error");
    }
  }

  // ── GPU host CRUD and server link (admin) ───────────────────────────
  function hostFormReset() {
    const f = $("obsHostForm");
    if (!f) return;
    f.reset();
    f.elements.original_name.value = "";
    f.elements.name.disabled = false;
  }

  function openHostModal(name) {
    const f = $("obsHostForm");
    if (!f) return;
    hostFormReset();
    const h = name ? state.gpuHosts.find((x) => x.name === name) : null;
    const heading = $("obsHostModalHeading");
    if (h) {
      f.elements.original_name.value = h.name;
      f.elements.name.value = h.name;
      f.elements.url.value = h.url;
      f.elements.source.value = h.source;
      f.elements.enabled.checked = !!h.enabled;
      if (heading) heading.textContent = "Edit GPU server";
    } else if (heading) {
      heading.textContent = "Add GPU server";
    }
    if (window.AdminModal) window.AdminModal.open("obsHostModal");
    else { const m = $("obsHostModal"); if (m) m.classList.remove("hidden"); }
    f.elements.name.focus();
  }

  function closeHostModal() {
    if (window.AdminModal) window.AdminModal.close("obsHostModal");
    else { const m = $("obsHostModal"); if (m) m.classList.add("hidden"); }
  }

  function hostFormFill(name) { openHostModal(name); }

  async function onHostSubmit(e) {
    e.preventDefault();
    const f = e.currentTarget;
    const original = f.elements.original_name.value;
    const body = {
      name: f.elements.name.value.trim(),
      url: f.elements.url.value.trim(),
      source: f.elements.source.value,
      enabled: f.elements.enabled.checked,
    };
    const url = original ? "/admin/observability/gpu-hosts/" + encodeURIComponent(original) : "/admin/observability/gpu-hosts";
    try {
      const res = await fetchWithCsrf(url, {
        method: original ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(window.formatErrorMessage ? window.formatErrorMessage(err, "Save failed") : "Save failed");
      }
      showToast("GPU host", "Saved");
      hostFormReset();
      closeHostModal();
      await loadGpuHosts();
      if (state.payload) fillLinkServers(state.payload);
    } catch (err) {
      showToast("GPU host", String(err.message || err), "error");
    }
  }

  async function deleteHost(name) {
    const ok = await showConfirm("Delete GPU host", `Remove GPU host '${name}'? Servers linked to it lose their GPU attribution.`);
    if (!ok) return;
    try {
      const res = await fetchWithCsrf("/admin/observability/gpu-hosts/" + encodeURIComponent(name), { method: "DELETE" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      showToast("GPU host", "Deleted");
      await loadGpuHosts();
    } catch (err) {
      showToast("GPU host", String(err.message || err), "error");
    }
  }

  async function onLinkSubmit(e) {
    e.preventDefault();
    const f = e.currentTarget;
    const server = f.elements.server.value;
    const host = f.elements.gpu_host.value || null;
    const raw = f.elements.gpu_indices.value.trim();
    let indices = null;
    if (raw) {
      indices = raw.split(",").map((s) => s.trim()).filter(Boolean).map(Number);
      if (indices.some((n) => !Number.isInteger(n) || n < 0)) {
        showToast("GPU link", "GPU indices must be non-negative integers", "error");
        return;
      }
    }
    try {
      const res = await fetchWithCsrf("/admin/observability/servers/" + encodeURIComponent(server) + "/gpu", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ gpu_host: host, gpu_indices: indices }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(window.formatErrorMessage ? window.formatErrorMessage(err, "Save failed") : "Save failed");
      }
      showToast("GPU link", `${server} linked to ${host || "no host"}`);
      closeLinkModal();
    } catch (err) {
      showToast("GPU link", String(err.message || err), "error");
    }
  }

  function openLinkModal() {
    // Make sure selects are populated even before the first payload render.
    if (state.payload) fillLinkServers(state.payload);
    if (window.AdminModal) window.AdminModal.open("obsLinkModal");
    else { const m = $("obsLinkModal"); if (m) m.classList.remove("hidden"); }
    const sel = $("obsLinkServer");
    if (sel) sel.focus();
  }

  function closeLinkModal() {
    if (window.AdminModal) window.AdminModal.close("obsLinkModal");
    else { const m = $("obsLinkModal"); if (m) m.classList.add("hidden"); }
  }

  // ── Integrations tab ────────────────────────────────────────────────
  const intState = { list: null, loadedAt: 0, loading: false, open: null, results: {}, gated: false };

  async function loadIntegrations(force) {
    if (intState.loading || (!force && Date.now() - intState.loadedAt < 6000)) return;
    intState.loading = true;
    try {
      const res = await fetch("/admin/observability/integrations", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const body = (await res.json()) || {};
      intState.list = body.integrations || [];
      intState.gated = !!body.gated;
      intState.loadedAt = Date.now();
    } catch (e) {
      intState.list = intState.list || [];
    } finally {
      intState.loading = false;
    }
    if (state.tab === "integrations") renderIntegrations();
  }

  function integrationState(it) {
    if (it.builtin) return it.enabled ? "active" : "disabled";
    if (it.configured && it.enabled && it.error) return "failing";
    if (it.active && it.status) {
      if (it.status.last_ok && !it.status.last_error) return "active";
      if (it.status.last_error && !it.status.last_ok) return "failing";
      if (it.status.last_error) return "failing";
      return "active";
    }
    if (it.active) return "active";
    if (it.configured) return "disabled";
    return "unconfigured";
  }

  const INT_STATE_BADGE = {
    active: ["Active", "ok"], failing: ["Failing", "down"], disabled: ["Off", "muted"], unconfigured: ["Not configured", "muted"],
  };

  function statusLine(it, st) {
    const s = it.status;
    if (it.builtin) {
      return s ? `Scraped ${fmtInt(s.exported)} times · last ${s.last_ok ? fmtAge(s.last_ok) : DASH}` + (s.last_error ? ` · ${s.last_error}` : "") : "Disabled (OBS_PROMETHEUS=false)";
    }
    if (st === "unconfigured") return it.env_configured ? "Configured through the environment (OBS_EXPORTERS)." : "Not configured.";
    if (it.error) return "Error: " + it.error;
    if (!s) return it.enabled ? "Starting…" : "Configured, turned off.";
    const parts = [`${fmtInt(s.exported)} sent`, `${fmtInt(s.failed)} failed`, "last ok " + (s.last_ok ? fmtAge(s.last_ok) : DASH)];
    return parts.join(" · ") + (s.last_error ? ` · last error: ${s.last_error}` : "");
  }

  function renderIntegrations() {
    if (!intState.list) { loadIntegrations(true); return; }
    const gatedNote = $("obsIntegrationsGated");
    if (gatedNote) gatedNote.classList.toggle("hidden", !intState.gated);
    const q = norm(val("fIntQ")), want = val("fIntState");
    const items = intState.list.filter((it) => {
      const st = integrationState(it);
      if (want && st !== want) return false;
      return !q || (norm(it.title) + " " + norm(it.name) + " " + norm(it.description)).includes(q);
    });
    $("fIntCount").textContent = items.length === intState.list.length ? `${items.length} tools` : `${items.length} of ${intState.list.length} tools`;
    const host = $("obsIntegrations");
    const keep = intState.open ? host.querySelector(`[data-card="${intState.open}"]`) : null;
    const cards = items.map((it) => (keep && it.name === intState.open ? keep : integrationCard(it)));
    host.replaceChildren(...cards);
    if (keep) updateCardStatus(keep, intState.list.find((x) => x.name === intState.open));
    $("obsIntegrationsEmpty").classList.toggle("hidden", cards.length > 0);
  }

  // Refresh only the status line/badge of an expanded card so typing in its form is never lost.
  function updateCardStatus(card, it) {
    if (!it) return;
    const st = integrationState(it);
    const b = card.querySelector("[data-badge]");
    if (b) { b.replaceWith(statusBadge(st)); }
    const line = card.querySelector("[data-status-line]");
    if (line) line.textContent = statusLine(it, st);
  }

  function statusBadge(st) {
    const bd = INT_STATE_BADGE[st] || INT_STATE_BADGE.unconfigured;
    const node = badge(bd[0], bd[1]);
    node.setAttribute("data-badge", "1");
    return node;
  }

  function integrationCard(it) {
    const st = integrationState(it);
    const open = intState.open === it.name;
    const head = el("div", { cls: "flex items-start justify-between gap-2" }, [
      el("div", { cls: "min-w-0" }, [
        el("h3", { cls: "text-sm font-bold text-ink", text: it.title }),
        el("p", { cls: "text-caption text-ink-muted", text: (it.signals || ["traces", "metrics"]).join(" · ") + (it.mode ? ` · ${it.mode}` : "") }),
      ]),
      statusBadge(st),
    ]);
    const line = el("p", { cls: "text-caption " + (st === "failing" ? "text-down" : "text-ink-muted") + " break-words", text: statusLine(it, st), attrs: { "data-status-line": "1" } });
    const actions = el("div", { cls: "flex flex-wrap items-center gap-2" }, []);
    const btn = (text, action, extra, tone) => el("button", {
      cls: "rounded-control px-3 py-1 text-sm font-medium " + (tone === "accent" ? "bg-accent text-accent-ink" : "border border-hairline text-ink"),
      text, attrs: { type: "button" }, data: Object.assign({ action, name: it.name }, extra || {}),
    });
    actions.appendChild(btn(open ? "Close" : (it.builtin ? "How to connect" : (IS_ADMIN ? "Configure" : "Details")), "int-open"));
    if (IS_ADMIN && !it.builtin && it.configured) {
      actions.appendChild(btn(it.enabled ? "Turn off" : "Turn on", "int-toggle", { enabled: String(!it.enabled) }));
      actions.appendChild(btn("Test", "int-test"));
    }
    // Collapsed cards sit in the 2–3 column grid; an opened card spans the full
    // row so its form and instructions never get squeezed into one column.
    const card = el("article", { cls: "rounded-panel border border-hairline bg-surface-raised shadow-rest p-3 space-y-2" + (open ? " sm:col-span-2 lg:col-span-3" : ""), data: { card: it.name } }, [head, el("p", { cls: "text-caption text-ink-muted", text: it.description }), line, actions]);
    if (it.env_configured && !it.builtin) {
      card.appendChild(el("p", { cls: "text-caption text-warn", text: it.active
        ? "Also set in the environment (OBS_EXPORTERS). The settings here win: the environment copy is paused, so nothing is sent twice."
        : "Set in the environment (OBS_EXPORTERS). Turning it on here replaces the environment settings while it stays on." }));
    }
    if (open) card.appendChild(integrationBody(it));
    return card;
  }

  function integrationBody(it) {
    const body = el("div", { cls: "space-y-3 border-t border-hairline pt-3" }, []);
    body.appendChild(el("div", null, [
      el("p", { cls: "text-caption font-bold text-ink", text: "How to connect" }),
      el("ol", { cls: "ml-5 list-decimal space-y-1 text-caption text-ink-muted" }, (it.howto || []).map((t) => el("li", { text: t }))),
    ]));
    if (it.docs) {
      body.appendChild(el("a", { cls: "text-caption text-accent underline", text: "Vendor documentation", attrs: { href: it.docs, target: "_blank", rel: "noopener noreferrer" } }));
    }
    if (it.builtin) {
      body.appendChild(el("pre", { cls: "overflow-x-auto rounded-control bg-surface-inset p-2 text-caption text-ink", text: it.scrape_config || "" }));
      body.appendChild(el("button", { cls: "rounded-control border border-hairline px-3 py-1 text-sm text-ink", text: "Copy scrape config",
        attrs: { type: "button" }, data: { action: "int-copy", text: it.scrape_config || "" } }));
      return body;
    }
    if (!IS_ADMIN) { body.appendChild(el("p", { cls: "text-caption text-ink-muted", text: "Only administrators can change integrations." })); return body; }

    const form = el("form", { cls: "grid grid-cols-1 md:grid-cols-2 gap-3 text-sm", attrs: { autocomplete: "off", "data-int-form": it.name } }, []);
    (it.fields || []).forEach((f) => {
      if (f.type === "bool") {
        const cb = el("input", { attrs: { type: "checkbox", name: f.key }, cls: "h-4 w-4" });
        cb.checked = ["1", "true", "yes", "on"].includes(String(f.value || "").toLowerCase());
        const row = el("label", { cls: "flex items-start gap-2 md:col-span-2 text-ink-muted" }, [cb,
          el("span", null, [el("span", { cls: "block text-sm text-ink", text: f.label }),
            f.help ? el("span", { cls: "block text-micro", text: f.help }) : null])]);
        form.appendChild(row);
        return;
      }
      const input = el("input", { cls: "w-full rounded-control border border-hairline bg-surface-inset px-3 py-2 text-ink",
        attrs: { type: f.secret ? "password" : "text", name: f.key, maxlength: "2048", autocomplete: "off", spellcheck: "false",
                 placeholder: f.secret && f.set ? "•••••• stored — leave blank to keep" : (f.placeholder || "") } });
      if (!f.secret) input.value = f.value || "";
      const label = el("label", { cls: "block" }, [
        el("span", { cls: "block text-caption font-medium text-ink-muted mb-1", text: f.label + (f.required ? " *" : "") }),
        input,
      ]);
      if (f.help) label.appendChild(el("span", { cls: "block text-micro text-ink-muted mt-0.5", text: f.help }));
      if (f.secret && f.set) {
        const clr = el("input", { attrs: { type: "checkbox", name: "__clear__" + f.key }, cls: "h-4 w-4" });
        label.appendChild(el("label", { cls: "mt-1 flex items-center gap-2 text-micro text-ink-muted" }, [clr, el("span", { text: "Remove stored value" })]));
      }
      form.appendChild(label);
    });
    const enabled = el("input", { attrs: { type: "checkbox", name: "__enabled" }, cls: "h-4 w-4" });
    enabled.checked = it.configured ? !!it.enabled : true;
    form.appendChild(el("label", { cls: "flex items-center gap-2 md:col-span-2 text-ink-muted" }, [enabled, el("span", { text: "Enabled (start exporting after saving)" })]));
    const bar2 = el("div", { cls: "md:col-span-2 flex flex-wrap items-center gap-2" }, [
      el("button", { cls: "min-h-touch rounded-control bg-accent px-4 py-2 font-medium text-accent-ink", text: "Save", attrs: { type: "submit" } }),
      el("button", { cls: "min-h-touch rounded-control border border-hairline px-4 py-2 font-medium text-ink", text: "Test with these values",
        attrs: { type: "button" }, data: { action: "int-test", name: it.name, form: "1" } }),
    ]);
    if (it.configured) {
      bar2.appendChild(el("button", { cls: "min-h-touch rounded-control border border-hairline px-4 py-2 font-medium text-down ml-auto", text: "Remove",
        attrs: { type: "button" }, data: { action: "int-remove", name: it.name } }));
    }
    form.appendChild(bar2);
    form.appendChild(el("p", { cls: "md:col-span-2 text-caption", attrs: { "data-result": it.name, role: "status" }, text: "" }));
    form.addEventListener("submit", (e) => { e.preventDefault(); saveIntegration(it.name, form); });
    body.appendChild(form);
    const r = intState.results[it.name];
    if (r) showResult(form.querySelector("[data-result]"), r);
    return body;
  }

  function formPayload(form, fields) {
    const config = {}, secrets = {}, clear = [];
    (fields || []).forEach((f) => {
      if (f.type === "bool") { config[f.key] = form.elements[f.key] && form.elements[f.key].checked ? "true" : ""; return; }
      const v = form.elements[f.key] ? form.elements[f.key].value.trim() : "";
      if (f.secret) {
        if (v) secrets[f.key] = v;
        const c = form.elements["__clear__" + f.key];
        if (c && c.checked) clear.push(f.key);
      } else {
        config[f.key] = v;
      }
    });
    return { enabled: !!form.elements.__enabled.checked, config, secrets, clear_secrets: clear };
  }

  function showResult(node, r) {
    if (!node) return;
    node.className = "md:col-span-2 text-caption " + (r.ok ? "text-ok" : "text-down");
    node.textContent = r.ok
      ? `✓ ${r.message} (HTTP ${r.status_code}, ${r.latency_ms} ms)`
      : `✗ ${r.message}${r.status_code ? ` (HTTP ${r.status_code})` : ""}${r.stage === "network" ? " — could not reach the endpoint from the gateway" : ""}`;
  }

  async function api(method, path, body) {
    const res = await fetchWithCsrf("/admin/observability/integrations" + path, {
      method, headers: body ? { "Content-Type": "application/json" } : undefined, body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch (e) { /* no body */ }
    if (!res.ok) throw new Error((data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || "HTTP " + res.status);
    return data;
  }

  function toggleIntegration(name) {
    intState.open = intState.open === name ? null : name;
    renderIntegrationsFresh();
  }

  function renderIntegrationsFresh() {
    $("obsIntegrations").replaceChildren();   // drop the kept card so it is rebuilt
    renderIntegrations();
  }

  async function saveIntegration(name, form) {
    const it = intState.list.find((x) => x.name === name);
    try {
      await api("PUT", "/" + encodeURIComponent(name), formPayload(form, it.fields));
      showToast("Saved", it.title + " updated", "success");
      intState.results[name] = null;
      await loadIntegrations(true);
      renderIntegrationsFresh();
    } catch (e) { showToast("Error", e.message, "error"); }
  }

  async function setIntegrationEnabled(name, enabled) {
    try {
      await api("POST", "/" + encodeURIComponent(name) + "/enabled", { enabled });
      await loadIntegrations(true);
      renderIntegrationsFresh();
    } catch (e) { showToast("Error", e.message, "error"); }
  }

  async function testIntegration(name) {
    const it = intState.list.find((x) => x.name === name);
    const form = document.querySelector(`[data-int-form="${name}"]`);
    const slot = form ? form.querySelector("[data-result]") : null;
    if (slot) { slot.className = "md:col-span-2 text-caption text-ink-muted"; slot.textContent = "Sending a test span…"; }
    try {
      const r = await api("POST", "/" + encodeURIComponent(name) + "/test", form ? formPayload(form, it.fields) : null);
      intState.results[name] = r;
      if (slot) showResult(slot, r);
      else showToast(r.ok ? "Test passed" : "Test failed", `${it.title}: ${r.message}`, r.ok ? "success" : "error");
    } catch (e) { showToast("Error", e.message, "error"); }
  }

  async function removeIntegration(name) {
    const it = intState.list.find((x) => x.name === name);
    if (!window.confirm(`Remove ${it ? it.title : name}? Exporting stops and the stored credentials are deleted.`)) return;
    try {
      await api("DELETE", "/" + encodeURIComponent(name));
      intState.open = null;
      await loadIntegrations(true);
      renderIntegrationsFresh();
    } catch (e) { showToast("Error", e.message, "error"); }
  }

  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); showToast("Copied", "Scrape config copied", "success"); }
    catch (e) { showToast("Copy failed", "Select the text and copy it manually.", "error"); }
  }

  function renderSinks(p) {
    loadIntegrations(false);
    renderIntegrations();
    const sinks = p.sinks || [];
    const rows = sinks.map((s) => el("tr", null, [
      td(s.name, "font-medium"),
      td(s.superseded ? "env (paused: set in UI)" : (s.source || DASH)),
      td((s.signals || []).join(", ")),
      td(s.endpoint, "font-mono text-xs break-all"),
      td(s.last_ok ? fmtAge(s.last_ok) : DASH),
      td(s.last_error, "text-down break-all"),
      td(fmtInt(s.exported), "text-right tabular-nums"),
      td(fmtInt(s.failed), "text-right tabular-nums"),
    ]));
    replaceRows($("obsSinksBody"), rows);
    $("obsSinksEmpty").classList.toggle("hidden", rows.length > 0);
  }

  // ── Event delegation (no inline handlers) ───────────────────────────
  root.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn || !root.contains(btn)) return;
    switch (btn.dataset.action) {
      case "tab": setTab(btn.dataset.tab); break;
      case "timeframe": setTimeframe(btn.dataset.tf || "1s"); break;
      case "open-model-telemetry": {
        const srv = btn.dataset.server || btn.closest("[data-server]")?.dataset.server;
        const mdl = btn.dataset.model || btn.closest("[data-model]")?.dataset.model;
        if (srv && mdl) openModelTelemetryModal(srv, mdl);
        break;
      }
      case "close-modal": closeModelTelemetryModal(); break;
      case "sort": setSort(btn.dataset.scope, btn.dataset.key); render(); break;
      case "int-open": toggleIntegration(btn.dataset.name); break;
      case "int-toggle": setIntegrationEnabled(btn.dataset.name, btn.dataset.enabled === "true"); break;
      case "int-test": testIntegration(btn.dataset.name); break;
      case "int-remove": removeIntegration(btn.dataset.name); break;
      case "int-copy": copyText(btn.dataset.text || ""); break;
      case "view":
        state.view = btn.dataset.view === "list" ? "list" : "cards";
        store.set("obs.groupsView", state.view);
        render();
        break;
      case "filters-clear":
        (btn.dataset.scope === "groups" ? ["fGroupsQ", "fGroupsGpu", "fGroupsTraffic"] : ["fModelsQ", "fModelsServer", "fModelsStatus"])
          .forEach((id) => { const n = $(id); if (n) n.value = ""; });
        if (btn.dataset.scope === "groups") sorts.groups = { key: "name", dir: "asc" };
        render();
        break;
      case "traces-refresh": loadTraces(); break;
      case "alerts-refresh": refreshAlertCenter(); loadAlertRules(); break;
      case "com0-test": { const cf = $("obsCom0Form"); if (cf) testCom0(cf); break; }
      case "com0-clear-key":
        state.com0ClearKey = true;
        com0Result({ ok: true, message: "stored key will be removed on next save" });
        break;
      case "com0-inbox-refresh": loadInbox(); break;
      case "com0-inbox-read":
        notifApi("POST", "/inbox/" + encodeURIComponent(btn.dataset.id || "") + "/op", { op: "read" })
          .then(loadInbox)
          .catch((e) => showToast("Inbox", String(e.message || e), "error"));
        break;
      case "com0-inbox-read-all":
        notifApi("POST", "/inbox/read-all", {})
          .then(loadInbox)
          .catch((e) => showToast("Inbox", String(e.message || e), "error"));
        break;
      case "agents-refresh": refreshAgentIntelligence({ force: true }); break;
      case "portaccess-refresh": state.portAccessLoaded = true; refreshPortAccess({ force: true }); break;
      case "agent-run-toggle": toggleAgentRunDetail(btn.dataset.run); break;
      case "insight-show-run": {
        const rid = String(btn.dataset.run || "");
        if (rid && !state.agentRunsExpanded.has(rid)) toggleAgentRunDetail(rid);
        const row = document.querySelector('#obsAgentRunsBody [data-action="agent-run-toggle"][data-run="' + rid + '"]');
        if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
        break;
      }
      case "wf-toggle-group": toggleWfGroup(btn.dataset.group); break;
      case "alert-ack": ackAlertIncident(btn.dataset.id); break;
      case "alert-detail": toggleAlertDetail(btn.dataset.id); break;
      case "alert-rule-toggle": setAlertRuleEnabled(btn.dataset.id, btn.dataset.enabled !== "true"); break;
      case "alert-rule-new": openAlertRuleForm("create"); break;
      case "alert-rule-edit": openAlertRuleForm("edit", btn.dataset.id); break;
      case "alert-rule-cancel": closeAlertRuleForm(); break;
      case "alert-rule-delete": deleteAlertRule(btn.dataset.id); break;
      case "alert-rule-export": exportAlertRules(); break;
      case "alert-rule-import-pick": {
        const inp = $("obsAlertRuleImportFile");
        if (inp) inp.click();
        break;
      }
      case "alert-rule-test": testAlertRule(btn.dataset.id, btn); break;
      case "alerts-test-notify": sendTestAlertNotification(); break;
      case "traces-clear-filters":
        ["fTracesQ", "fTracesStatus", "fTracesCache"].forEach((id) => { const n = $(id); if (n) n.value = ""; });
        renderTraces();
        break;
      case "tracemalloc": toggleTracemalloc(); break;
      case "save-overrides": saveOverrides(); break;
      case "host-reset": hostFormReset(); break;
      case "host-add": openHostModal(); break;
      case "host-edit": hostFormFill(btn.dataset.name); break;
      case "host-modal-close": closeHostModal(); break;
      case "link-add": openLinkModal(); break;
      case "link-modal-close": closeLinkModal(); break;
      case "host-delete": deleteHost(btn.dataset.name); break;
      case "node-reset": nodeFormReset(); break;
      case "k8s-reset": k8sFormReset(); break;
      case "k8s-edit": k8sFormFill(btn.dataset.name); break;
      case "k8s-test": testK8sCluster(btn.dataset.name); break;
      case "k8s-delete": deleteK8sCluster(btn.dataset.name); break;
      case "node-edit": nodeFormFill(btn.dataset.name); break;
      case "node-delete": deleteNodeHost(btn.dataset.name); break;
      default: break;
    }
  });

  const groupSort = $("fGroupsSort");
  if (groupSort) groupSort.addEventListener("change", () => {
    sorts.groups = { key: groupSort.value, dir: TEXT_KEYS.has(groupSort.value) ? "asc" : "desc" };
    store.set("obs.sorts", JSON.stringify(sorts));
  });
  ["fModelsQ", "fModelsServer", "fModelsStatus", "fGroupsQ", "fGroupsGpu", "fGroupsTraffic", "fGroupsSort", "fIntQ", "fIntState"].forEach((id) => {
    const n = $(id);
    if (n) n.addEventListener(n.tagName === "SELECT" ? "change" : "input", render);
  });

  const hostForm = $("obsHostForm");
  if (hostForm) hostForm.addEventListener("submit", onHostSubmit);
  const nodeForm = $("obsNodeForm");
  if (nodeForm) nodeForm.addEventListener("submit", onNodeSubmit);
  const k8sForm = $("obsK8sForm");
  if (k8sForm) k8sForm.addEventListener("submit", onK8sSubmit);
  const linkForm = $("obsLinkForm");
  if (linkForm) linkForm.addEventListener("submit", onLinkSubmit);
  const alertRuleForm = $("obsAlertRuleForm");
  if (alertRuleForm) alertRuleForm.addEventListener("submit", onAlertRuleSubmit);
  const com0Form = $("obsCom0Form");
  if (com0Form) {
    com0Form.addEventListener("submit", (e) => { e.preventDefault(); saveCom0(com0Form); });
    com0Form.addEventListener("input", () => { com0Form.dataset.dirty = "1"; });
  }

  const telemetryModal = $("modelTelemetryModal");
  if (telemetryModal) {
    telemetryModal.addEventListener("click", (e) => {
      if (e.target === telemetryModal) {
        closeModelTelemetryModal();
      }
    });
  }

  // New GPU tab modals: click-outside-to-close like the telemetry modal.
  [["obsHostModal", () => closeHostModal()], ["obsLinkModal", () => closeLinkModal()]].forEach(([id, fn]) => {
    const m = $(id);
    if (m) m.addEventListener("click", (e) => { if (e.target === m) fn(); });
  });

  // ── Alert Center ─────────────────────────────────────────────────────
  function setAlertsAvailable(ok) {
    const n = $("obsAlertsNote");
    if (n) n.classList.toggle("hidden", ok);
  }

  async function alertsGet(url) {
    const res = await fetch(url, { credentials: "include", cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  // "4m 12s" style duration between two ISO timestamps (missing end = now).
  function fmtDuration(startIso, endIso) {
    const s = window.parseIsoDate ? window.parseIsoDate(startIso) : new Date(startIso);
    if (!s || Number.isNaN(s.getTime())) return DASH;
    let e = endIso ? (window.parseIsoDate ? window.parseIsoDate(endIso) : new Date(endIso)) : new Date();
    if (!e || Number.isNaN(e.getTime())) e = new Date();
    const sec = Math.max(0, Math.round((e.getTime() - s.getTime()) / 1000));
    if (sec < 60) return sec + "s";
    const m = Math.floor(sec / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
    if (d > 0) return d + "d " + (h % 24) + "h";
    if (h > 0) return h + "h " + (m % 60) + "m";
    return m + "m " + (sec % 60) + "s";
  }

  function severityBadge(sev) {
    const s = norm(sev);
    const tones = {
      critical: "bg-down/10 text-down border-down/25",
      warning: "bg-warn/10 text-warn border-warn/25",
      info: "bg-accent/10 text-accent border-accent/25",
    };
    return el("span", {
      cls: "inline-flex items-center rounded-control border px-2 py-0.5 text-caption font-semibold capitalize " + (tones[s] || "bg-surface-inset text-ink-muted border-hairline"),
      text: s || DASH,
    });
  }

  async function refreshAlertCenter() {
    if (state.alertsFetching) return;
    state.alertsFetching = true;
    try {
      const sev = norm(val("fAlertsSeverity"));
      const sevQ = sev && sev !== "all" ? "&severity=" + encodeURIComponent(sev) : "";
      const [summary, firing, resolved] = await Promise.all([
        alertsGet("/admin/alerts/summary"),
        alertsGet("/admin/alerts/incidents?state=firing&limit=100" + sevQ),
        alertsGet("/admin/alerts/incidents?state=resolved&limit=10" + sevQ),
      ]);
      state.alertsSummary = summary || {};
      state.alertsFiring = Array.isArray(firing.incidents) ? firing.incidents : [];
      state.alertsResolved = Array.isArray(resolved.incidents) ? resolved.incidents : [];
      setAlertsAvailable(true);
      renderAlerts();
      const updated = $("obsAlertsUpdated");
      if (updated) updated.textContent = "updated " + (window.formatTime ? window.formatTime(new Date().toISOString()) : new Date().toLocaleTimeString());
    } catch (err) {
      console.debug("Alert Center refresh failed", err);
      setAlertsAvailable(false);
    } finally {
      state.alertsFetching = false;
    }
  }

  // ── Com0 notifications (provider card + inbox in Alert Center) ──────
  async function notifApi(method, path, body) {
    const res = await fetchWithCsrf("/admin/notifications" + path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : undefined,
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await res.json(); } catch (e) { /* no body */ }
    if (!res.ok) {
      const d = data && data.detail;
      throw new Error(typeof d === "string" ? d : d ? JSON.stringify(d) : "HTTP " + res.status);
    }
    return data;
  }

  async function loadCom0() {
    const card = $("obsCom0Card");
    if (!card) return;
    try {
      const cfg = await notifApi("GET", "/com0");
      state.com0 = cfg;
      card.classList.remove("hidden");
      const badge = $("obsCom0State");
      if (badge) {
        badge.textContent = !cfg.configured ? (cfg.has_api_key ? "Enabled flag off" : "Not configured")
          : cfg.enabled ? "Active" : "Configured, off";
        badge.className = "rounded-full border px-2.5 py-0.5 text-micro font-medium " +
          (cfg.enabled && cfg.configured ? "border-ok/30 bg-ok/10 text-ok" : "border-hairline bg-surface-inset text-ink-muted");
      }
      const form = $("obsCom0Form");
      if (form && !form.dataset.dirty) fillCom0Form(form, cfg);
      const ro = $("obsCom0Readonly");
      if (ro) ro.classList.toggle("hidden", IS_ADMIN);
      if (IS_ADMIN && form) form.classList.remove("hidden");
      const inboxCard = $("obsInboxCard");
      if (inboxCard && cfg.configured) { inboxCard.classList.remove("hidden"); loadInbox(); }
    } catch (e) {
      console.debug("com0 config load failed", e);
    }
  }

  function fillCom0Form(f, cfg) {
    f.elements.enabled.checked = !!cfg.enabled;
    f.elements.alert_channel.value = cfg.alert_channel || "IN_APP";
    f.elements.recipients.value = cfg.recipients || "";
    f.elements.project_id.value = cfg.project_id || "";
    f.elements.inbox_workflow.value = cfg.inbox_workflow || "";
    f.elements.base_url.value = cfg.base_url && cfg.base_url !== "https://com0.deziss.com" ? cfg.base_url : "";
    f.elements.sender.value = cfg.sender || "";
    f.elements.api_key.value = "";
    f.elements.api_key.placeholder = cfg.has_api_key ? "•••• stored — leave blank to keep" : "com0_live_… (stored encrypted)";
  }

  function com0FormBody(f) {
    return {
      enabled: f.elements.enabled.checked,
      alert_channel: f.elements.alert_channel.value || "IN_APP",
      recipients: String(f.elements.recipients.value || "").trim(),
      project_id: String(f.elements.project_id.value || "").trim(),
      inbox_workflow: String(f.elements.inbox_workflow.value || "").trim(),
      base_url: String(f.elements.base_url.value || "").trim(),
      sender: String(f.elements.sender.value || "").trim(),
      api_key: String(f.elements.api_key.value || "").trim() || null,
      clear_api_key: !!state.com0ClearKey,
    };
  }

  function com0Result(r) {
    const node = $("obsCom0Result");
    if (!node) return;
    node.className = "text-caption " + (r.ok ? "text-ok" : "text-down");
    node.textContent = (r.ok ? "✓ " : "✗ ") + String(r.message || "") +
      (r.status_code ? ` (HTTP ${r.status_code})` : "") + (r.latency_ms ? ` · ${r.latency_ms} ms` : "");
  }

  async function saveCom0(f) {
    try {
      const cfg = await notifApi("PUT", "/com0", com0FormBody(f));
      state.com0 = cfg; state.com0ClearKey = false;
      f.dataset.dirty = "";
      fillCom0Form(f, cfg);
      com0Result({ ok: true, message: "settings saved" });
      loadCom0();
    } catch (e) { com0Result({ ok: false, message: String(e.message || e) }); }
  }

  async function testCom0(f) {
    const node = $("obsCom0Result");
    if (node) { node.className = "text-caption text-ink-muted"; node.textContent = "sending test…"; }
    const body = com0FormBody(f);
    delete body.enabled; delete body.clear_api_key;
    if (body.api_key === null) delete body.api_key;
    if (!body.base_url) delete body.base_url;
    try {
      const r = await notifApi("POST", "/com0/test", body);
      com0Result(r);
    } catch (e) { com0Result({ ok: false, message: String(e.message || e) }); }
  }

  function inboxRelTime(iso) {
    if (!iso) return "";
    const t = Date.parse(iso);
    if (!Number.isFinite(t)) return String(iso);
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }

  async function loadInbox() {
    const list = $("obsInboxList");
    if (!list) return;
    try {
      const data = await notifApi("GET", "/inbox?limit=25");
      state.inbox = data;
      const items = Array.isArray(data.items) ? data.items : [];
      const unread = Number((data.counts || {}).unread || 0);
      const badge = $("obsInboxUnread");
      if (badge) {
        badge.textContent = unread ? unread + " unread" : "";
        badge.classList.toggle("hidden", !unread);
      }
      const empty = $("obsInboxEmpty");
      if (empty) empty.classList.toggle("hidden", items.length > 0);
      list.replaceChildren(...items.map((n) => {
        const read = !!(n.readAt || n.read || n.isRead);
        const li = el("li", { cls: "flex items-start gap-3 px-4 py-3" });
        const dot = el("span", { cls: "mt-1.5 h-2 w-2 shrink-0 rounded-full " + (read ? "bg-hairline" : "bg-accent") });
        const main = el("div", { cls: "min-w-0 flex-1" });
        const title = el("p", { cls: "text-sm " + (read ? "text-ink-muted" : "font-semibold text-ink"), text: String(n.subject || n.title || "Notification") });
        const bodyText = String(n.body || n.text || n.message || "");
        const bodyEl = el("p", { cls: "mt-0.5 text-caption text-ink-muted break-words", text: bodyText.length > 220 ? bodyText.slice(0, 220) + "…" : bodyText });
        const meta = el("p", { cls: "mt-1 text-micro text-ink-muted", text: inboxRelTime(n.createdAt || n.created_at) });
        main.append(title, bodyEl, meta);
        li.append(dot, main);
        if (!read) li.append(el("button", {
          cls: "min-h-9 shrink-0 rounded-control border border-hairline px-3 py-1.5 text-xs font-medium text-ink hover:bg-surface-inset",
          text: "Mark read", data: { action: "com0-inbox-read", id: String(n.id || "") },
        }));
        return li;
      }));
    } catch (e) { console.debug("inbox load failed", e); }
  }

  async function loadAlertRules() {
    if (!state.alertsRulesLoaded) {
      try {
        const data = await alertsGet("/admin/alerts/rules");
        state.alertsRules = Array.isArray(data.rules) ? data.rules : [];
        state.alertsRulesLoaded = true;
        setAlertsAvailable(true);
      } catch (err) {
        console.debug("Alert rules load failed", err);
        setAlertsAvailable(false);
      }
    }
    // Metric catalog powers the New-rule form; failure is non-fatal here (retry on open).
    if (!state.alertsMetrics) {
      try {
        const meta = await alertsGet("/admin/alerts/metrics");
        state.alertsMetrics = Array.isArray(meta.metrics) ? meta.metrics : [];
        if (Array.isArray(meta.comparators) && meta.comparators.length) state.alertsComparators = meta.comparators;
        if (Array.isArray(meta.severities) && meta.severities.length) state.alertsSeverities = meta.severities;
      } catch (err) {
        console.debug("Alert metrics catalog load failed", err);
      }
    }
    renderAlertRules();
  }

  function renderAlerts() {
    const s = state.alertsSummary || {};
    const firingEl = $("obsAlertsFiring");
    if (firingEl) firingEl.textContent = fmtInt(s.firing);
    const resolvedEl = $("obsAlertsResolved");
    if (resolvedEl) resolvedEl.textContent = fmtInt(s.resolved_24h);
    const rulesEl = $("obsAlertsRules");
    if (rulesEl) rulesEl.textContent = fmtInt(s.rules_enabled);
    renderAlertsFiring();
    renderAlertsResolved();
  }

  function renderAlertsFiring() {
    const tbody = $("obsAlertsFiringBody");
    if (!tbody) return;
    const emptyMsg = $("obsAlertsFiringEmpty");
    const items = state.alertsFiring;
    if (!items.length) {
      tbody.replaceChildren();
      if (emptyMsg) emptyMsg.classList.remove("hidden");
      return;
    }
    if (emptyMsg) emptyMsg.classList.add("hidden");

    const rows = [];
    for (const inc of items) {
      const timeStr = inc.started_at ? (window.formatDateTime ? window.formatDateTime(inc.started_at) : inc.started_at) : DASH;
      const acked = !!inc.ack_at;
      const detailText = formatAlertDetail(inc.detail);
      const actions = el("div", { cls: "flex items-center justify-center gap-2" });
      if (acked) {
        actions.appendChild(el("span", { cls: "text-caption text-ink-muted", text: "Acked" + (inc.ack_by ? " by " + String(inc.ack_by) : "") }));
      } else {
        actions.appendChild(el("button", {
          cls: "min-h-touch rounded-control border border-hairline px-2.5 py-1 text-xs font-semibold text-accent hover:bg-surface-inset",
          text: "Ack",
          attrs: { type: "button", "aria-label": "Acknowledge incident " + String(inc.id) },
          data: { action: "alert-ack", id: String(inc.id) },
        }));
      }
      if (detailText) {
        actions.appendChild(el("button", {
          cls: "min-h-touch rounded-control border border-hairline px-2.5 py-1 text-xs font-medium text-ink-muted hover:bg-surface-inset",
          text: "Detail",
          attrs: { type: "button", "aria-label": "Toggle detail for incident " + String(inc.id) },
          data: { action: "alert-detail", id: String(inc.id) },
        }));
      }
      rows.push(el("tr", { data: { alertRow: String(inc.id) } }, [
        td(timeStr, "whitespace-nowrap text-caption"),
        el("td", { cls: "px-3 py-2" }, [severityBadge(inc.severity)]),
        td(inc.rule_name || inc.rule_id),
        td(inc.target),
        el("td", { cls: "px-3 py-2" }, [el("code", { cls: "text-caption text-ink-muted", text: inc.metric || DASH })]),
        td(inc.started_at ? fmtDuration(inc.started_at, null) : DASH, "text-right font-mono text-caption"),
        el("td", { cls: "px-3 py-2" }, [actions]),
      ]));
      if (detailText) {
        rows.push(el("tr", { attrs: { hidden: "" }, data: { alertDetail: String(inc.id) } }, [
          el("td", { attrs: { colspan: "7" }, cls: "px-3 pb-3 bg-surface-inset" }, [
            el("pre", { cls: "max-h-64 overflow-auto text-caption text-ink whitespace-pre-wrap break-all p-2 rounded-control border border-hairline", text: detailText }),
          ]),
        ]));
      }
    }
    replaceRows(tbody, rows);
  }

  function renderAlertsResolved() {
    const tbody = $("obsAlertsResolvedBody");
    if (!tbody) return;
    const emptyMsg = $("obsAlertsResolvedEmpty");
    const items = state.alertsResolved;
    if (!items.length) {
      tbody.replaceChildren();
      if (emptyMsg) emptyMsg.classList.remove("hidden");
      return;
    }
    if (emptyMsg) emptyMsg.classList.add("hidden");

    const fmtTime = (iso) => (iso ? (window.formatDateTime ? window.formatDateTime(iso) : iso) : DASH);
    replaceRows(tbody, items.map((inc) => el("tr", null, [
      td(fmtTime(inc.started_at), "whitespace-nowrap text-caption"),
      td(fmtTime(inc.resolved_at), "whitespace-nowrap text-caption"),
      td(inc.rule_name || inc.rule_id),
      td(inc.target),
      td(inc.started_at ? fmtDuration(inc.started_at, inc.resolved_at) : DASH, "text-right font-mono text-caption"),
    ])));
  }

  function formatAlertDetail(detail) {
    if (detail === null || detail === undefined || detail === "") return "";
    if (typeof detail === "string") return detail;
    try {
      return JSON.stringify(detail, null, 2);
    } catch (e) {
      return String(detail);
    }
  }

  function alertConditionText(r) {
    const win = isNum(r.window_s) && r.window_s > 0 ? " for " + r.window_s + "s" : "";
    return `${r.metric || DASH} ${r.comparator || "?"} ${isNum(r.threshold) ? r.threshold : (r.threshold ?? "?")}${win}`;
  }

  function renderAlertRules() {
    const tbody = $("obsAlertsRulesBody");
    if (!tbody) return;
    const emptyMsg = $("obsAlertsRulesEmpty");
    const items = state.alertsRules;
    if (!items.length) {
      tbody.replaceChildren();
      if (emptyMsg) emptyMsg.classList.remove("hidden");
      return;
    }
    if (emptyMsg) emptyMsg.classList.add("hidden");

    const rows = items.map((r) => {
      const enabled = !!r.enabled;
      const channels = Array.isArray(r.channels) ? r.channels.join(", ") : String(r.channels || "");
      const toggle = el("button", {
        cls: "min-h-touch rounded-control border px-3 py-1 text-xs font-semibold " + (enabled ? "border-hairline text-ok bg-ok/10" : "border-hairline text-ink-muted hover:bg-surface-inset"),
        text: enabled ? "Enabled" : "Disabled",
        attrs: {
          type: "button",
          "aria-pressed": enabled ? "true" : "false",
          "aria-label": (enabled ? "Disable rule " : "Enable rule ") + String(r.name || r.id),
        },
        data: { action: "alert-rule-toggle", id: String(r.id), enabled: enabled ? "true" : "false" },
      });
      const targetFilter = Array.isArray(r.target_filter) ? (r.target_filter.join(", ") || "any") : "any";
      const descText = String(r.description || "");
      const idStr = String(r.id);
      const actions = el("div", { cls: "flex items-center justify-center gap-1.5" });
      actions.appendChild(el("button", {
        cls: "min-h-touch rounded-control border border-hairline p-1.5 text-ink-muted hover:text-ink hover:bg-surface-inset",
        attrs: { type: "button", "aria-label": "Edit rule " + String(r.name || r.id), title: "Edit" },
        data: { action: "alert-rule-edit", id: idStr },
      }, [el("i", { cls: "h-3.5 w-3.5 block", attrs: { "data-lucide": "pencil", "aria-hidden": "true" } })]));
      actions.appendChild(el("button", {
        cls: "min-h-touch rounded-control border border-hairline p-1.5 text-ink-muted hover:text-accent hover:bg-surface-inset",
        attrs: { type: "button", "aria-label": "Test rule " + String(r.name || r.id), title: "Dry-run test (no notification sent)" },
        data: { action: "alert-rule-test", id: idStr },
      }, [el("i", { cls: "h-3.5 w-3.5 block", attrs: { "data-lucide": "zap", "aria-hidden": "true" } })]));
      if (r.custom) {
        actions.appendChild(el("button", {
          cls: "min-h-touch rounded-control border border-hairline p-1.5 text-ink-muted hover:text-down hover:bg-surface-inset",
          attrs: { type: "button", "aria-label": "Delete rule " + String(r.name || r.id), title: "Delete" },
          data: { action: "alert-rule-delete", id: idStr },
        }, [el("i", { cls: "h-3.5 w-3.5 block", attrs: { "data-lucide": "trash-2", "aria-hidden": "true" } })]));
      }
      const descNode = el("td", { cls: "px-3 py-2 max-w-48" });
      if (descText) {
        descNode.setAttribute("title", descText);
        descNode.appendChild(el("span", { cls: "block truncate text-caption text-ink-muted", text: descText }));
      } else {
        descNode.appendChild(el("span", { cls: "text-caption text-ink-muted", text: DASH }));
      }
      return el("tr", { data: { alertRuleRow: idStr } }, [
        td(r.name || r.id),
        el("td", { cls: "px-3 py-2" }, [
          el("code", { cls: "text-caption text-ink", text: r.metric || DASH }),
          el("span", { cls: "block text-micro text-ink-muted", text: r.target_kind || "" }),
        ]),
        el("td", { cls: "px-3 py-2" }, [el("code", { cls: "text-caption", text: alertConditionText(r) })]),
        el("td", { cls: "px-3 py-2" }, [severityBadge(r.severity)]),
        td(isNum(r.cooldown_s) ? r.cooldown_s + "s" : DASH, "text-right font-mono text-caption"),
        td(channels || DASH, "text-caption"),
        el("td", { cls: "px-3 py-2" }, [el("code", { cls: "text-caption text-ink-muted", text: targetFilter })]),
        descNode,
        el("td", { cls: "px-3 py-2 text-center" }, [toggle]),
        el("td", { cls: "px-3 py-2 align-middle" }, [actions]),
      ]);
    });
    replaceRows(tbody, rows);
    if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
  }

  async function ackAlertIncident(id) {
    try {
      const res = await fetchWithCsrf("/admin/alerts/incidents/" + encodeURIComponent(id) + "/ack", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "HTTP " + res.status);
      showToast("Alert", "Incident acknowledged");
      await refreshAlertCenter();
    } catch (err) {
      showToast("Alert", String(err.message || err), "error");
    }
  }

  async function setAlertRuleEnabled(id, enabled) {
    try {
      const res = await fetchWithCsrf("/admin/alerts/rules/" + encodeURIComponent(id), {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "HTTP " + res.status);
      const updated = await res.json().catch(() => null);
      const idx = state.alertsRules.findIndex((r) => String(r.id) === String(id));
      if (updated && typeof updated === "object" && updated.id !== undefined) {
        state.alertsRules[idx] = updated;
      } else if (idx >= 0) {
        state.alertsRules[idx].enabled = enabled;
      }
      renderAlertRules();
      showToast("Alert rule", updated && updated.name ? updated.name + " " + (enabled ? "enabled" : "disabled") : (enabled ? "Rule enabled" : "Rule disabled"));
    } catch (err) {
      showToast("Alert rule", String(err.message || err), "error");
    }
  }

  function toggleAlertDetail(id) {
    const row = document.querySelector(`#obsAlertsFiringBody [data-alert-detail="${CSS.escape(String(id))}"]`);
    if (row) row.hidden = !row.hidden;
  }

  // ── Alert rule customization (create / edit / test / delete) ────────
  const ALERT_DEFAULT_COMPARATORS = [">=", "<=", "drop_pct"];
  const ALERT_DEFAULT_SEVERITIES = ["info", "warning", "critical"];

  function alertErrorText(errBody, fallback) {
    const d = errBody && errBody.detail !== undefined ? errBody.detail : null;
    if (typeof d === "string" && d) return d;
    if (Array.isArray(d)) {
      try {
        return d.map((x) => (x && x.msg ? String(x.msg) : JSON.stringify(x))).join("; ");
      } catch (e) {
        return fallback;
      }
    }
    return fallback || "HTTP request failed";
  }

  function setAlertRuleMsg(text) {
    const n = $("obsAlertRuleMsg");
    if (!n) return;
    n.textContent = text || "";
    n.classList.toggle("hidden", !text);
  }

  function addSelectOption(select, value, label) {
    if (!select) return null;
    const o = el("option", { text: label, attrs: { value: String(value) } });
    select.appendChild(o);
    return o;
  }

  function alertMetricLabel(m) {
    const bits = [];
    if (m.unit) bits.push(m.unit);
    if (m.description) bits.push(m.description);
    return m.metric + (bits.length ? " — " + bits.join(" · ") : "");
  }

  function populateAlertRuleSelects(selectedMetric) {
    const f = $("obsAlertRuleForm");
    if (!f) return;
    const metricSel = f.elements.metric;
    const compSel = f.elements.comparator;
    const sevSel = f.elements.severity;
    if (metricSel) {
      const current = selectedMetric !== undefined ? selectedMetric : metricSel.value;
      metricSel.replaceChildren(el("option", { text: "Select a metric…", attrs: { value: "" } }));
      (state.alertsMetrics || []).forEach((m) => addSelectOption(metricSel, m.metric, alertMetricLabel(m)));
      if (current) {
        if (!Array.prototype.some.call(metricSel.options, (o) => o.value === current)) {
          addSelectOption(metricSel, current, current);
        }
        metricSel.value = current;
      }
    }
    if (compSel) {
      const current = compSel.value || ">=";
      compSel.replaceChildren();
      (state.alertsComparators.length ? state.alertsComparators : ALERT_DEFAULT_COMPARATORS).forEach((c) => addSelectOption(compSel, c, c));
      if (Array.prototype.some.call(compSel.options, (o) => o.value === current)) compSel.value = current;
    }
    if (sevSel) {
      const current = sevSel.value || "warning";
      sevSel.replaceChildren();
      (state.alertsSeverities.length ? state.alertsSeverities : ALERT_DEFAULT_SEVERITIES).forEach((s) => addSelectOption(sevSel, s, s));
      if (Array.prototype.some.call(sevSel.options, (o) => o.value === current)) sevSel.value = current;
    }
  }

  async function ensureAlertMetricsCatalog() {
    if (state.alertsMetrics) return true;
    try {
      const meta = await alertsGet("/admin/alerts/metrics");
      state.alertsMetrics = Array.isArray(meta.metrics) ? meta.metrics : [];
      if (Array.isArray(meta.comparators) && meta.comparators.length) state.alertsComparators = meta.comparators;
      if (Array.isArray(meta.severities) && meta.severities.length) state.alertsSeverities = meta.severities;
      return true;
    } catch (err) {
      console.debug("Alert metrics catalog load failed", err);
      return false;
    }
  }

  async function openAlertRuleForm(mode, ruleId) {
    const f = $("obsAlertRuleForm");
    if (!f) return;
    state.alertsRuleFormMode = mode;
    setAlertRuleMsg("");
    const title = $("obsAlertRuleFormTitle");
    if (title) title.textContent = mode === "edit" ? "Edit rule" : "New rule";
    f.classList.remove("hidden");
    let prefillMetric = "";
    if (mode === "edit") {
      const r = state.alertsRules.find((x) => String(x.id) === String(ruleId));
      if (!r) {
        showToast("Alert rule", "Rule not found — refresh and try again", "error");
        return;
      }
      prefillMetric = String(r.metric || "");
      f.elements.original_id.value = String(r.id);
      f.elements.name.value = String(r.name || "");
      f.elements.comparator.value = r.comparator || ">=";
      f.elements.threshold.value = isNum(r.threshold) ? String(r.threshold) : String(r.threshold ?? "");
      f.elements.window_s.value = isNum(r.window_s) ? String(r.window_s) : "60";
      f.elements.severity.value = r.severity || "warning";
      f.elements.cooldown_s.value = isNum(r.cooldown_s) ? String(r.cooldown_s) : "300";
      const chans = Array.isArray(r.channels) ? r.channels.map(String) : String(r.channels || "").split(",");
      const known = new Set(["webhook", "email", "com0"]);
      f.elements.ch_webhook.checked = chans.some((c) => c.trim() === "webhook");
      f.elements.ch_email.checked = chans.some((c) => c.trim() === "email");
      if (f.elements.ch_com0) f.elements.ch_com0.checked = chans.some((c) => c.trim() === "com0");
      f.elements.ch_advanced.value = chans.map((c) => c.trim()).filter((c) => c && !known.has(c)).join(", ");
      f.elements.target_filter.value = Array.isArray(r.target_filter) ? r.target_filter.join(", ") : "";
      f.elements.description.value = String(r.description || "");
    } else {
      f.reset();
      f.elements.original_id.value = "";
      f.elements.window_s.value = "60";
      f.elements.cooldown_s.value = "300";
      f.elements.ch_webhook.checked = true;
      if (f.elements.ch_com0) f.elements.ch_com0.checked = false;
    }
    const metricSel = f.elements.metric;
    if (metricSel) metricSel.disabled = mode === "edit"; // metric is fixed after creation
    await ensureAlertMetricsCatalog();
    populateAlertRuleSelects(prefillMetric);
    if (window.lucide && typeof window.lucide.createIcons === "function") window.lucide.createIcons();
    const nameInput = f.elements.name;
    if (nameInput && typeof nameInput.focus === "function") nameInput.focus();
  }

  function closeAlertRuleForm() {
    const f = $("obsAlertRuleForm");
    if (!f) return;
    state.alertsRuleFormMode = null;
    f.classList.add("hidden");
    f.reset();
    f.elements.original_id.value = "";
    const metricSel = f.elements.metric;
    if (metricSel) metricSel.disabled = false;
    setAlertRuleMsg("");
  }

  function alertRuleFormChannels(f) {
    const set = new Set();
    if (f.elements.ch_webhook.checked) set.add("webhook");
    if (f.elements.ch_email.checked) set.add("email");
    if (f.elements.ch_com0 && f.elements.ch_com0.checked) set.add("com0");
    String(f.elements.ch_advanced.value || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean)
      .forEach((c) => set.add(c));
    return Array.from(set);
  }

  function alertRuleFormBody(f) {
    const num = (v, dflt) => {
      const n = Number(v);
      return Number.isFinite(n) ? n : dflt;
    };
    return {
      name: String(f.elements.name.value || "").trim(),
      comparator: f.elements.comparator.value || ">=",
      threshold: num(f.elements.threshold.value, NaN),
      window_s: num(f.elements.window_s.value, 60),
      severity: f.elements.severity.value || "warning",
      cooldown_s: num(f.elements.cooldown_s.value, 300),
      channels: alertRuleFormChannels(f),
      target_filter: String(f.elements.target_filter.value || "").split(",").map((s) => s.trim()).filter(Boolean),
      description: String(f.elements.description.value || "").trim(),
    };
  }

  async function onAlertRuleSubmit(e) {
    e.preventDefault();
    const f = e.currentTarget;
    const original = f.elements.original_id.value;
    const body = alertRuleFormBody(f);
    if (!body.name) { setAlertRuleMsg("Name is required."); return; }
    if (Number.isNaN(body.threshold)) { setAlertRuleMsg("Threshold must be a number."); return; }
    if (!original && !f.elements.metric.value) { setAlertRuleMsg("Select a metric."); return; }
    if (!original) body.metric = f.elements.metric.value;
    setAlertRuleMsg("");
    try {
      const res = await fetchWithCsrf(original ? "/admin/alerts/rules/" + encodeURIComponent(original) : "/admin/alerts/rules", {
        method: original ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(alertErrorText(err, res.status === 409 ? "A rule with that id already exists." : "Save failed"));
      }
      showToast("Alert rule", original ? "Rule updated" : "Rule created");
      closeAlertRuleForm();
      state.alertsRulesLoaded = false;
      await loadAlertRules();
      refreshAlertCenter();
    } catch (err) {
      setAlertRuleMsg(String(err.message || err));
    }
  }

  // Canonical export format plus names accepted from exports made before the rename.
  const ALERT_RULES_EXPORT_FORMATS = ["llm-gateway-alert-rules", "deziss-alert-rules"];

  async function exportAlertRules() {
    try {
      const res = await fetch("/admin/alerts/rules/export", { credentials: "include", cache: "no-store" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const doc = await res.json();
      if (!ALERT_RULES_EXPORT_FORMATS.includes(doc.format)) throw new Error("Unexpected export format");
      const blob = new Blob([JSON.stringify(doc, null, 2)], { type: "application/json" });
      const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "llm-gateway-alert-rules-" + stamp + ".json";
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 5000);
      showToast("Alert rules", "Exported " + (doc.rules || []).length + " rule(s)");
    } catch (err) {
      showToast("Alert rules", "Export failed: " + (err.message || err), "error");
    }
  }

  async function importAlertRulesFromFile(input) {
    const file = input.files && input.files[0];
    input.value = ""; // allow re-picking the same file
    if (!file) return;
    let doc;
    try {
      doc = JSON.parse(await file.text());
    } catch (err) {
      showToast("Alert rules", "Import failed: not a valid JSON file", "error");
      return;
    }
    if (!doc || !ALERT_RULES_EXPORT_FORMATS.includes(doc.format) || !Array.isArray(doc.rules)) {
      showToast("Alert rules", "Import failed: not an LLM Secure Gateway alert-rules file", "error");
      return;
    }
    if (!doc.rules.length) {
      showToast("Alert rules", "No rules found in file");
      return;
    }
    const ok = await showConfirm("Import alert rules",
      "Import " + doc.rules.length + " rule(s) from '" + file.name + "'? Matching rules (by id or name) will be overwritten.");
    if (!ok) return;
    try {
      const res = await fetchWithCsrf("/admin/alerts/rules/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ format: doc.format, format_version: doc.format_version || 1, rules: doc.rules, update_existing: true }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(alertErrorText(err, "Import failed"));
      }
      const out = await res.json();
      const bits = [];
      if (out.created && out.created.length) bits.push(out.created.length + " created");
      if (out.updated && out.updated.length) bits.push(out.updated.length + " updated");
      if (out.errors && out.errors.length) bits.push(out.errors.length + " failed");
      showToast("Alert rules", "Import: " + (bits.join(", ") || "no changes"),
        out.errors && out.errors.length ? "error" : "success");
      state.alertsRulesLoaded = false;
      await loadAlertRules();
      refreshAlertCenter();
    } catch (err) {
      showToast("Alert rules", String(err.message || err), "error");
    }
  }

  async function deleteAlertRule(id) {    const r = state.alertsRules.find((x) => String(x.id) === String(id));
    const name = r ? String(r.name || r.id) : String(id);
    const ok = await showConfirm("Delete alert rule", "Delete alert rule '" + name + "'? This cannot be undone.");
    if (!ok) return;
    try {
      const res = await fetchWithCsrf("/admin/alerts/rules/" + encodeURIComponent(id), { method: "DELETE" });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(alertErrorText(err, "Delete failed"));
      }
      showToast("Alert rule", "Rule deleted");
      state.alertsRulesLoaded = false;
      await loadAlertRules();
      refreshAlertCenter();
    } catch (err) {
      showToast("Alert rule", String(err.message || err), "error");
    }
  }

  function removeAlertRuleTestRow(id) {
    const row = document.querySelector(`#obsAlertsRulesBody [data-alert-rule-test="${CSS.escape(String(id))}"]`);
    if (row) row.remove();
  }

  async function testAlertRule(id, btn) {
    const initialBtnCls = btn ? btn.className : "";
    if (btn) { btn.disabled = true; btn.classList.add("opacity-50"); }
    try {
      const res = await fetchWithCsrf("/admin/alerts/rules/" + encodeURIComponent(id) + "/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ send: false }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(alertErrorText(data, "Test failed"));
      const targets = Array.isArray(data.would_fire) ? data.would_fire.map(String) : [];
      const parts = [];
      parts.push(targets.length ? "Would fire on " + targets.length + " target" + (targets.length === 1 ? "" : "s") + ": " + targets.join(", ") : "Would not fire on any target right now.");
      if (data.fired_now) parts.push("Fired now (bypassed cooldown).");
      if (data.message) parts.push(String(data.message));
      const text = parts.join(" ");
      showToast("Rule test", text);
      // Show inline under the rule row.
      removeAlertRuleTestRow(id);
      const tbody = $("obsAlertsRulesBody");
      const row = tbody && tbody.querySelector(`[data-alert-rule-row="${CSS.escape(String(id))}"]`);
      if (row) {
        const detail = el("tr", { data: { alertRuleTest: String(id) } }, [
          el("td", { attrs: { colspan: "10" }, cls: "px-3 pb-3 bg-surface-inset" }, [
            el("p", { cls: "rounded-control border border-hairline px-2.5 py-1.5 text-caption text-ink whitespace-pre-wrap break-words", text: "Dry-run: " + text }),
          ]),
        ]);
        row.insertAdjacentElement("afterend", detail);
      }
    } catch (err) {
      showToast("Rule test", String(err.message || err), "error");
    } finally {
      if (btn) { btn.disabled = false; btn.className = initialBtnCls; }
    }
  }

  async function sendTestAlertNotification() {
    const btn = $("obsAlertsTestBtn");
    const channel = (val("fAlertsTestChannel") || "webhook").toLowerCase();
    if (btn) { btn.disabled = true; btn.classList.add("opacity-50"); }
    try {
      const res = await fetchWithCsrf("/admin/alerts/test-alert", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ channel }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(alertErrorText(data, "Test alert failed"));
      showToast("Test alert", data.message ? String(data.message) : "Test alert sent via " + channel, data.ok === false ? "error" : "success");
    } catch (err) {
      showToast("Test alert", String(err.message || err), "error");
    } finally {
      if (btn) { btn.disabled = false; btn.classList.remove("opacity-50"); }
    }
  }

  // ── Live Traces & Waterfall Explorer ─────────────────────────────────
  function startTracesPoll() {
    stopTracesPoll();
    state.tracesPollTimer = setInterval(() => {
      if (state.tab === "traces" && !document.hidden) {
        loadTraces();
      }
    }, 3000);
  }

  function stopTracesPoll() {
    if (state.tracesPollTimer) {
      clearInterval(state.tracesPollTimer);
      state.tracesPollTimer = null;
    }
  }

  async function loadTraces() {
    try {
      const res = await fetch("/admin/observability/traces?limit=100");
      if (!res.ok) return;
      const data = await res.json();
      state.traces = Array.isArray(data) ? data : [];
      updateCostAvoidanceWidget();
      if (state.tab === "traces") {
        renderTraces();
      }
    } catch (err) {
      console.warn("Failed to load live traces:", err);
    }
  }

  function updateCostAvoidanceWidget() {
    let totalSavedUsd = 0;
    let savedTokens = 0;
    let totalTokens = 0;
    let totalCost = 0;

    for (const t of state.traces) {
      const tok = (t.input_tokens || 0) + (t.output_tokens || 0);
      totalTokens += tok;
      totalCost += t.cost_usd || 0;
      if (t.cache_hit) {
        savedTokens += tok;
        totalSavedUsd += (tok / 1000) * 0.005;
      }
    }

    const savedEl = $("costSavedTotal");
    if (savedEl) savedEl.textContent = "$" + totalSavedUsd.toFixed(2);

    const tokEl = $("costSavedTokens");
    if (tokEl) tokEl.textContent = integer.format(savedTokens);

    const per1kEl = $("costPer1kTokens");
    if (per1kEl) {
      const blended = totalTokens > 0 ? (totalCost / totalTokens) * 1000 : 0.0018;
      per1kEl.textContent = "$" + blended.toFixed(4);
    }

    const pctEl = $("costReductionPct");
    if (pctEl) {
      const denom = totalCost + totalSavedUsd;
      const ratio = denom > 0 ? (totalSavedUsd / denom) * 100 : 0;
      pctEl.textContent = ratio.toFixed(1) + "%";
    }
  }

  function getTraceStatusPill(status, errorType) {
    let cls = "bg-surface-inset text-ink border-hairline";
    let label = String(status || 200);

    if (status === 200) {
      cls = "bg-ok/10 text-ok border-ok/25";
      label = "200 OK";
    } else if (status === 429) {
      cls = "bg-warn/10 text-warn border-warn/25";
      label = "429 Rate Limit";
    } else if (status === 400 || status === 403) {
      cls = "bg-accent/10 text-accent border-accent/25";
      if (errorType === "guardrail_blocked") {
        label = "Blocked (Shield)";
      } else if (status === 403) {
        label = "403 Forbidden";
      } else {
        label = "400 Bad Request";
      }
    } else if (status >= 500) {
      cls = "bg-down/10 text-down border-down/25";
      label = `${status} Upstream Err`;
    } else if (status === 499) {
      cls = "bg-surface-inset text-ink-muted border-hairline";
      label = "499 Client Abort";
    }

    return el("span", {
      cls: `inline-flex items-center rounded-control border px-2 py-0.5 text-xs font-semibold ${cls}`,
      text: label,
    });
  }

  function renderTraces() {
    const tbody = $("obsTracesBody");
    const emptyMsg = $("obsTracesEmpty");
    const countEl = $("fTracesCount");
    if (!tbody) return;

    const query = norm(val("fTracesQ"));
    const statusFilter = val("fTracesStatus");
    const cacheFilter = val("fTracesCache");

    const filtered = state.traces.filter((t) => {
      if (query) {
        const text = `${t.request_id || ""} ${t.model || ""} ${t.provider || ""} ${t.owner_id || ""}`.toLowerCase();
        if (!text.includes(query)) return false;
      }
      if (statusFilter) {
        if (statusFilter === "200" && t.status_code !== 200) return false;
        if (statusFilter === "429" && t.status_code !== 429) return false;
        if (statusFilter === "5xx" && (t.status_code < 500 || t.status_code >= 600)) return false;
        if (statusFilter === "blocked" && (t.status_code !== 400 && t.status_code !== 403 && t.error_type !== "guardrail_blocked")) return false;
        if (statusFilter === "error" && t.status_code < 400) return false;
      }
      if (cacheFilter) {
        if (cacheFilter === "hit" && !t.cache_hit) return false;
        if (cacheFilter === "miss" && t.cache_hit) return false;
      }
      return true;
    });

    if (countEl) countEl.textContent = `${filtered.length} trace${filtered.length === 1 ? "" : "s"}`;

    if (filtered.length === 0) {
      tbody.replaceChildren();
      if (emptyMsg) emptyMsg.classList.remove("hidden");
      return;
    }
    if (emptyMsg) emptyMsg.classList.add("hidden");

    const rows = filtered.map((t) => {
      const timeStr = t.timestamp ? (window.formatTime ? window.formatTime(t.timestamp) : (t.timestamp.includes("T") ? t.timestamp.split("T")[1].substring(0, 8) : t.timestamp)) : DASH;
      const timeFull = t.timestamp ? (window.formatDateTime ? window.formatDateTime(t.timestamp) : t.timestamp) : "";
      const reqIdTrunc = t.request_id ? (t.request_id.length > 12 ? t.request_id.substring(0, 10) + "…" : t.request_id) : DASH;
      const ttftStr = isNum(t.ttft_ms) ? `${Math.round(t.ttft_ms)} ms` : (t.ttft_ms ? `${t.ttft_ms} ms` : DASH);
      const durStr = isNum(t.duration_ms) ? (t.duration_ms >= 1000 ? `${(t.duration_ms / 1000).toFixed(2)} s` : `${Math.round(t.duration_ms)} ms`) : DASH;
      const tokensStr = `${integer.format(t.input_tokens || 0)} / ${integer.format(t.output_tokens || 0)}`;
      const costStr = t.cost_usd ? `$${t.cost_usd.toFixed(5)}` : "$0.00";

      const inspectBtn = el("button", {
        cls: "min-h-touch rounded-control border border-hairline px-2.5 py-1 text-xs font-semibold text-accent hover:bg-surface-inset flex items-center gap-1 mx-auto",
        text: "Inspect",
        attrs: { type: "button", "aria-label": `Inspect trace ${t.request_id}` },
      });
      inspectBtn.addEventListener("click", () => openTraceDrawer(t));

      const tr = el("tr", { cls: "hover:bg-surface-inset/50 transition-colors" }, [
        el("td", { cls: "p-3 font-mono text-xs text-ink-muted", text: timeStr, attrs: { title: timeFull } }),
        el("td", { cls: "p-3 font-mono text-xs text-accent font-semibold", text: reqIdTrunc, attrs: { title: t.request_id } }),
        el("td", { cls: "p-3 font-medium text-ink", text: t.model || DASH }),
        el("td", { cls: "p-3 text-ink-muted text-caption", text: t.provider || DASH }),
        el("td", { cls: "p-3 text-center" }, [getTraceStatusPill(t.status_code, t.error_type)]),
        el("td", { cls: "p-3 text-right font-mono text-xs text-ink", text: ttftStr }),
        el("td", { cls: "p-3 text-right font-mono text-xs font-semibold text-ink", text: durStr }),
        el("td", { cls: "p-3 text-right font-mono text-xs text-ink-muted", text: tokensStr }),
        el("td", { cls: "p-3 text-right font-mono text-xs text-ok font-medium", text: costStr }),
        el("td", { cls: "p-3 text-center" }, [inspectBtn]),
      ]);
      return tr;
    });

    tbody.replaceChildren(...rows);
  }

  function openTraceDrawer(t) {
    state.selectedTrace = t;
    const drawer = $("traceDetailDrawer");
    if (!drawer) return;

    // Header & Badges
    const reqIdEl = $("traceDrawerReqId");
    if (reqIdEl) {
      const timeFmt = t.timestamp ? (window.formatDateTime ? window.formatDateTime(t.timestamp) : t.timestamp) : "";
      reqIdEl.textContent = timeFmt ? `${t.request_id} · ${timeFmt}` : t.request_id;
    }

    const statusBadgeEl = $("drawerStatusBadge");
    if (statusBadgeEl) {
      statusBadgeEl.replaceChildren(getTraceStatusPill(t.status_code, t.error_type));
    }

    const modelEl = $("drawerModel");
    if (modelEl) modelEl.textContent = t.model || DASH;

    const durEl = $("drawerDuration");
    if (durEl) {
      durEl.textContent = isNum(t.duration_ms) ? `${t.duration_ms.toFixed(1)} ms` : DASH;
    }

    const cacheEl = $("drawerCache");
    if (cacheEl) {
      cacheEl.textContent = t.cache_hit ? "HIT (Avoided)" : "MISS";
      cacheEl.className = t.cache_hit ? "font-bold text-ok" : "font-bold text-ink-muted";
    }

    // Accounting
    const promptTokEl = $("drawerPromptTokens");
    if (promptTokEl) promptTokEl.textContent = integer.format(t.input_tokens || 0);

    const outTokEl = $("drawerOutputTokens");
    if (outTokEl) outTokEl.textContent = integer.format(t.output_tokens || 0);

    const totalTokEl = $("drawerTotalTokens");
    if (totalTokEl) totalTokEl.textContent = integer.format(t.total_tokens || ((t.input_tokens || 0) + (t.output_tokens || 0)));

    const costEl = $("drawerCost");
    if (costEl) costEl.textContent = `$${(t.cost_usd || 0).toFixed(6)}`;

    // Error section
    const errSection = $("drawerErrorSection");
    if (errSection) {
      if (t.status_code >= 400 || t.error_type) {
        errSection.classList.remove("hidden");
        const typeEl = $("drawerErrorType");
        if (typeEl) typeEl.textContent = `Error Type: ${t.error_type || "http_error"} (HTTP ${t.status_code})`;
        const detailEl = $("drawerErrorDetail");
        const timeFmt = t.timestamp ? (window.formatDateTime ? window.formatDateTime(t.timestamp) : t.timestamp) : "";
        if (detailEl) detailEl.textContent = `Execution returned error at ${timeFmt || t.timestamp}.`;
      } else {
        errSection.classList.add("hidden");
      }
    }

    // Build Execution Timing Waterfall
    const totalMs = Math.max(t.duration_ms || 1, 1);
    const phases = [];

    const recordedPhases = t.phases || {};
    const ingressMs = recordedPhases.ingress || Math.min(2.0, totalMs * 0.05);
    const authMs = recordedPhases.auth || Math.min(1.5, totalMs * 0.04);
    const policyMs = recordedPhases.policy || Math.min(1.0, totalMs * 0.03);
    const guardrailMs = recordedPhases.guardrail || Math.min(3.0, totalMs * 0.08);

    phases.push({ name: "Ingress & TLS", ms: ingressMs, color: "bg-accent", dot: "bg-accent" });
    phases.push({ name: "Auth & Key Check", ms: authMs, color: "bg-accent", dot: "bg-accent" });
    phases.push({ name: "Policy & Routing", ms: policyMs, color: "bg-accent", dot: "bg-accent" });
    phases.push({ name: "Shield & Guardrails", ms: guardrailMs, color: "bg-accent", dot: "bg-accent" });

    if (t.ttft_ms && t.ttft_ms > 0) {
      const ttftWait = Math.max(0, t.ttft_ms - (ingressMs + authMs + policyMs + guardrailMs));
      phases.push({ name: "Upstream First Token (TTFT)", ms: ttftWait, color: "bg-warn", dot: "bg-warn" });
      const streamMs = Math.max(0, totalMs - t.ttft_ms);
      if (streamMs > 0) {
        phases.push({ name: "Stream Token Generation", ms: streamMs, color: "bg-ok", dot: "bg-ok" });
      }
    } else {
      const upstreamWait = Math.max(0, totalMs - (ingressMs + authMs + policyMs + guardrailMs));
      phases.push({ name: "Upstream Inference", ms: upstreamWait, color: "bg-ok", dot: "bg-ok" });
    }

    // Waterfall bar segments
    const bar = $("drawerWaterfallBar");
    if (bar) {
      const segments = phases.map((p) => {
        const pct = Math.max(1, (p.ms / totalMs) * 100);
        return el("div", {
          cls: `h-full ${p.color} transition-all`,
          attrs: {
            style: `width: ${pct}%;`,
            title: `${p.name}: ${p.ms.toFixed(1)} ms (${pct.toFixed(1)}%)`,
          },
        });
      });
      bar.replaceChildren(...segments);
    }

    // Waterfall list
    const phasesContainer = $("drawerWaterfallPhases");
    if (phasesContainer) {
      const phaseItems = phases.map((p) => {
        const pct = ((p.ms / totalMs) * 100).toFixed(1);
        return el("div", { cls: "flex items-center justify-between text-caption py-1 border-b border-hairline/50" }, [
          el("div", { cls: "flex items-center gap-2" }, [
            el("span", { cls: `inline-block h-2.5 w-2.5 rounded-full ${p.dot}` }),
            el("span", { cls: "text-ink font-medium", text: p.name }),
          ]),
          el("div", { cls: "flex items-center gap-3 font-mono text-xs" }, [
            el("span", { cls: "text-ink-muted", text: `${pct}%` }),
            el("span", { cls: "text-ink font-bold", text: `${p.ms.toFixed(1)} ms` }),
          ]),
        ]);
      });
      phasesContainer.replaceChildren(...phaseItems);
    }

    drawer.classList.remove("hidden");
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  }

  function closeTraceDrawer() {
    state.selectedTrace = null;
    const drawer = $("traceDetailDrawer");
    if (drawer) drawer.classList.add("hidden");
  }

  const drawerCloseBtn = $("traceDrawerCloseBtn");
  if (drawerCloseBtn) drawerCloseBtn.addEventListener("click", closeTraceDrawer);
  const drawerBackdrop = $("traceDrawerBackdrop");
  if (drawerBackdrop) drawerBackdrop.addEventListener("click", closeTraceDrawer);
  ["fTracesQ", "fTracesStatus", "fTracesCache"].forEach((id) => {
    const n = $(id);
    if (n) n.addEventListener(n.tagName === "SELECT" ? "change" : "input", renderTraces);
  });
  const alertsSeverity = $("fAlertsSeverity");
  if (alertsSeverity) alertsSeverity.addEventListener("change", refreshAlertCenter);
  const alertRuleFile = $("obsAlertRuleImportFile");
  if (alertRuleFile) alertRuleFile.addEventListener("change", () => importAlertRulesFromFile(alertRuleFile));
  const agentsQ = $("fAgentsQ");
  if (agentsQ) agentsQ.addEventListener("change", () => refreshAgentIntelligence());
  const agentsStatus = $("fAgentsStatus");
  if (agentsStatus) agentsStatus.addEventListener("change", () => refreshAgentIntelligence());

  // ── Agent Intelligence ──────────────────────────────────────────────
  // Surfaces agent-run rollups from /admin/observability/agent-runs. The
  // backend may not be deployed yet: every fetch degrades to an inline note
  // and the rest of the page keeps working.
  function setAgentsAvailable(ok) {
    const n = $("obsAgentsNote");
    if (n) n.classList.toggle("hidden", ok);
  }

  function parseTs(iso) {
    if (!iso) return null;
    const d = window.parseIsoDate ? window.parseIsoDate(iso) : new Date(iso);
    return d && !Number.isNaN(d.getTime()) ? d : null;
  }

  function fmtTsLocal(iso) {
    if (!iso) return DASH;
    if (window.formatTime) return window.formatTime(iso);
    const d = parseTs(iso);
    return d ? d.toLocaleTimeString() : String(iso);
  }

  function agentStatusLabel(status) {
    return norm(status) || DASH;
  }

  function agentStatusBadge(status) {
    const s = norm(status);
    const tones = {
      active: "bg-accent/10 text-accent border-accent/25",
      completed: "bg-ok/10 text-ok border-ok/25",
      failed: "bg-down/10 text-down border-down/25",
    };
    return el("span", {
      cls: "inline-flex items-center rounded-control border px-2 py-0.5 text-caption font-semibold " + (tones[s] || "bg-surface-inset text-ink-muted border-hairline"),
      text: agentStatusLabel(status),
    });
  }

  // "coder -> reviewer": parent on the left, this run's agent on the right.
  function agentChainCell(run) {
    const parts = [];
    const parent = run.parent_agent ? String(run.parent_agent) : "";
    const self = run.agent ? String(run.agent) : DASH;
    if (parent) {
      parts.push(el("span", { cls: "text-ink-muted", text: parent }));
      parts.push(el("span", { cls: "mx-1 text-ink-muted", text: "\u2192" }));
    }
    parts.push(el("span", { cls: "font-medium text-ink", text: self }));
    const wrap = el("div", { cls: "flex flex-wrap items-center text-sm" }, parts);
    const meta = [];
    if (run.session_key) meta.push("session: " + String(run.session_key));
    if (run.owner_id) meta.push("owner: " + String(run.owner_id));
    const tdWrap = el("td", { cls: "px-3 py-2 align-top" });
    tdWrap.appendChild(wrap);
    if (meta.length) tdWrap.appendChild(el("div", { cls: "text-micro text-ink-muted mt-0.5", text: meta.join(" · ") }));
    if (run.run_id != null) tdWrap.setAttribute("title", "run " + String(run.run_id));
    return tdWrap;
  }

  async function refreshAgentIntelligence(opts) {
    if (state.agentsRunning) return;
    state.agentsRunning = true;
    if (opts && opts.force) {
      state.agentDetails.clear(); // manual refresh invalidates cached waterfalls
      state.wfExpandedGroups.clear();
    }
    try {
      const agent = String(val("fAgentsQ") || "").trim();
      const status = val("fAgentsStatus") || "all";
      const agentQ = agent ? "&agent=" + encodeURIComponent(agent) : "";
      const statusQ = status && status !== "all" ? "&status=" + encodeURIComponent(status) : "";
      const [summary, runs, insights] = await Promise.all([
        agentsGet("/admin/observability/agents/summary"),
        agentsGet("/admin/observability/agent-runs?limit=50" + agentQ + statusQ),
        agentsGet("/admin/observability/agent-insights?hours=24").catch(() => null),
      ]);
      renderAgentSummary(summary || {});
      state.agentRuns = Array.isArray(runs.runs) ? runs.runs : [];
      state.agentRunsLoaded = true;
      state.agentInsights = insights || null;
      state.agentAnomalies = (insights && insights.anomalies) || {};
      setAgentsAvailable(true);
      renderAgentRuns();
      renderInsights(insights);
      const updated = $("obsAgentsUpdated");
      if (updated) updated.textContent = "updated " + (window.formatTime ? window.formatTime(new Date().toISOString()) : new Date().toLocaleTimeString());
    } catch (err) {
      console.debug("Agent Intelligence refresh failed", err);
      setAgentsAvailable(false);
    } finally {
      state.agentsRunning = false;
    }
  }

  async function agentsGet(url) {
    const res = await fetch(url, { credentials: "include", cache: "no-store" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    return res.json();
  }

  function renderAgentSummary(summary) {
    const activeEl = $("obsAgentsActiveRuns");
    if (activeEl) activeEl.textContent = fmtInt(summary.active_runs);
    const runsEl = $("obsAgentsRuns1h");
    if (runsEl) runsEl.textContent = fmtInt(summary.runs_1h);
    const tbody = $("obsAgentsSummaryBody");
    const empty = $("obsAgentsSummaryEmpty");
    const agents = Array.isArray(summary.agents) ? summary.agents : [];
    if (!tbody) return;
    if (!agents.length) {
      tbody.replaceChildren();
      if (empty) empty.classList.remove("hidden");
      return;
    }
    if (empty) empty.classList.add("hidden");
    const rows = agents.map((a) => el("tr", null, [
      td(a.agent || DASH, "font-medium text-ink"),
      td(fmtInt(a.runs_1h), "text-right tabular-nums"),
      el("td", { cls: "px-3 py-2 text-right tabular-nums " + (Number(a.errors_1h) > 0 ? "text-down font-semibold" : ""), text: fmtInt(a.errors_1h) }),
      td(fmtInt(a.tokens_1h), "text-right tabular-nums"),
      td(isNum(a.cost_1h_usd) ? "$" + a.cost_1h_usd.toFixed(4) : DASH, "text-right tabular-nums text-ok"),
    ]));
    tbody.replaceChildren(...rows);
  }

  function renderAgentRuns() {
    if (state.tab !== "agents") return;
    const tbody = $("obsAgentRunsBody");
    if (!tbody) return;
    const empty = $("obsAgentRunsEmpty");
    const runs = state.agentRuns;
    if (!runs.length) {
      tbody.replaceChildren();
      if (empty) empty.classList.remove("hidden");
      return;
    }
    if (empty) empty.classList.add("hidden");

    const nodes = [];
    const detailRuns = [];
    for (const run of runs) {
      const runId = String(run.run_id != null ? run.run_id : "");
      const expanded = state.agentRunsExpanded.has(runId);
      const errors = Number(run.errors) || 0;
      const tr = el("tr", {
        cls: "cursor-pointer select-none hover:bg-surface-inset/50 transition-colors",
        attrs: { "data-action": "agent-run-toggle", "data-run": runId, "aria-expanded": expanded ? "true" : "false" },
      }, [
        el("td", { cls: "px-3 py-2 font-mono text-xs text-ink-muted", text: fmtTsLocal(run.first_ts), attrs: { title: String(run.first_ts || DASH) } }),
        // Active runs tick live against now; finished runs show first_ts..last_ts.
        td(fmtDuration(run.first_ts, norm(run.status) === "active" ? null : run.last_ts), "font-mono text-xs tabular-nums"),
        agentChainCell(run),
        el("td", { cls: "px-3 py-2" }, [agentStatusBadge(run.status)]),
        td(fmtInt(run.requests), "text-right tabular-nums"),
        el("td", { cls: "px-3 py-2 text-right tabular-nums " + (errors > 0 ? "text-down font-semibold" : ""), text: fmtInt(run.errors) }),
        td(`${fmtInt(run.tokens_in)} / ${fmtInt(run.tokens_out)}`, "text-right font-mono text-xs tabular-nums"),
        (() => {
          const tdEl = td(isNum(run.cost_usd) ? "$" + run.cost_usd.toFixed(4) : DASH, "text-right font-mono text-xs tabular-nums text-ok");
          const flags = state.agentAnomalies[String(run.run_id)] || [];
          if (flags.length) {
            tdEl.classList.remove("text-right");
            tdEl.classList.add("text-right", "whitespace-nowrap");
            const chips = el("div", { cls: "flex flex-wrap gap-1 justify-end mt-0.5" });
            for (const a of flags.slice(0, 3)) {
              chips.appendChild(el("button", {
                type: "button",
                cls: "inline-flex items-center rounded-control bg-warn/15 text-warn border border-warn/25 px-1.5 py-0.5 text-micro font-semibold cursor-help",
                text: anomalyLabel(a.type),
                attrs: { title: a.note || "", "data-action": "noop" },
              }));
            }
            tdEl.appendChild(chips);
          }
          return tdEl;
        })(),
      ]);
      nodes.push(tr);
      if (expanded) {
        detailRuns.push({ id: runId, run });
        const detail = el("tr", { cls: "bg-surface-inset/30" }, [el("td", { attrs: { colspan: "8" }, cls: "p-3" }, [el("div", { attrs: { id: "obsAgentDetail-" + cssSafeId(runId) } })])]);
        nodes.push(detail);
      }
    }
    tbody.replaceChildren(...nodes);
    // Fill detail rows only after they are attached to the document.
    for (const d of detailRuns) fillAgentDetailContainer(d.id, d.run);
  }

  function cssSafeId(s) {
    return String(s).replace(/[^A-Za-z0-9_-]/g, "_");
  }

  const ANOMALY_LABELS = { loop: "loop", error_burst: "error burst", stuck: "stalled", cost_spike: "cost spike" };
  function anomalyLabel(type) {
    return ANOMALY_LABELS[String(type)] || String(type || "anomaly");
  }

  function renderInsights(data) {
    const wrap = $("obsInsightsWrap");
    if (!wrap) return;
    wrap.classList.toggle("hidden", !data);
    if (!data) return;
    const lb = data.leaderboards || {};
    const win = $("obsInsightsWindow");
    if (win) win.textContent = "policy-detected, last " + (lb.window_h || 24) + " h";

    // --- anomaly chips -----------------------------------------------------
    const box = $("obsInsightsAnomalies");
    const empty = $("obsInsightsAnomaliesEmpty");
    const found = [];
    const anomalies = data.anomalies || {};
    for (const runId of Object.keys(anomalies)) {
      for (const a of anomalies[runId] || []) found.push({ runId, a });
    }
    found.sort((x, y) => String(y.runId).localeCompare(String(x.runId)));
    if (box) {
      box.replaceChildren(...found.slice(0, 30).map(({ runId, a }) => el("button", {
        type: "button",
        cls: "inline-flex items-center gap-1.5 rounded-control border border-warn/25 bg-warn/10 px-2 py-1 text-caption text-warn hover:bg-warn/20 transition-colors",
        attrs: { "data-action": "insight-show-run", "data-run": String(runId), title: a.note || "" },
      }, [
        el("span", { cls: "font-bold", text: anomalyLabel(a.type) }),
        el("span", { cls: "font-mono text-micro text-ink-muted", text: String(runId).slice(0, 8) + "\u2026" }),
        el("span", { cls: "text-micro text-ink-muted", text: a.target ? String(a.target).slice(0, 24) : "" }),
      ])));
    }
    if (empty) empty.classList.toggle("hidden", found.length > 0);

    // --- tool leaderboard ----------------------------------------------------
    const toolsBody = $("obsInsightsToolsBody");
    const tools = Array.isArray(lb.tools) ? lb.tools : [];
    if (toolsBody) {
      toolsBody.replaceChildren(...tools.map((t) => el("tr", null, [
        el("td", { cls: "px-3 py-2", }, [
          el("span", { cls: "font-medium text-ink", text: t.tool || DASH }),
          el("span", { cls: "ml-1.5 rounded-control border border-hairline px-1.5 py-0.5 text-micro uppercase text-ink-muted" , text: t.kind || "" }),
        ]),
        td(fmtInt(t.calls), "text-right tabular-nums"),
        td(isNum(t.share_pct) ? t.share_pct + "%" : DASH, "text-right tabular-nums text-ink-muted"),
        td(isNum(t.success_rate) ? (100 * t.success_rate).toFixed(1) + "%" : DASH,
           "text-right tabular-nums " + (isNum(t.success_rate) && t.success_rate < 0.9 ? "text-down font-semibold" : "")),
        td(isNum(t.p50_ms) ? Math.round(t.p50_ms) + " / " + Math.round(t.p95_ms || 0) + " ms" : DASH, "text-right font-mono text-xs tabular-nums"),
        td(t.top_error ? String(t.top_error).replace(/_/g, " ") : DASH, "text-caption text-ink-muted"),
      ])));
    }
    const toolsEmpty = $("obsInsightsToolsEmpty");
    if (toolsEmpty) toolsEmpty.classList.toggle("hidden", tools.length > 0);

    // --- spend by agent ------------------------------------------------------
    const spendBody = $("obsInsightsSpendBody");
    const spend = Array.isArray(lb.spend_by_agent) ? lb.spend_by_agent : [];
    const totals = lb.totals || {};
    const note = $("obsInsightsSpendNote");
    if (note) note.textContent = `${fmtInt(totals.runs)} runs · $${Number(totals.cost_usd || 0).toFixed(4)} total · $${Number(totals.wasted_spend_usd || 0).toFixed(4)} wasted on failed runs`;
    if (spendBody) {
      spendBody.replaceChildren(...spend.map((s) => el("tr", null, [
        td(s.key || DASH, "font-medium"),
        td("$" + Number(s.cost_usd || 0).toFixed(4), "text-right tabular-nums text-ok"),
        td(fmtInt(s.runs), "text-right tabular-nums"),
        td(s.cost_per_completed_run_usd != null ? "$" + Number(s.cost_per_completed_run_usd).toFixed(4) : DASH, "text-right tabular-nums"),
        td(Number(s.wasted_spend_usd) > 0 ? "$" + Number(s.wasted_spend_usd).toFixed(4) : DASH,
           "text-right tabular-nums " + (Number(s.wasted_spend_usd) > 0 ? "text-down" : "")),
      ])));
    }
    const spendEmpty = $("obsInsightsSpendEmpty");
    if (spendEmpty) spendEmpty.classList.toggle("hidden", spend.length > 0);

    // --- model reliability ----------------------------------------------------
    const relBody = $("obsInsightsReliabilityBody");
    const rel = Array.isArray(lb.model_reliability) ? lb.model_reliability : [];
    if (relBody) {
      relBody.replaceChildren(...rel.map((r) => el("tr", null, [
        td(r.agent || DASH, "font-medium"),
        td(r.model || DASH, "font-mono text-xs"),
        td(fmtInt(r.llm_calls), "text-right tabular-nums text-ink-muted"),
        td(isNum(r.success_rate) ? (100 * r.success_rate).toFixed(1) + "%" : DASH,
           "text-right tabular-nums " + (isNum(r.success_rate) && r.success_rate < 0.9 ? "text-down font-semibold" : "")),
        td(fmtInt(r.runs_with_failure), "text-right tabular-nums"),
      ])));
    }
    const relEmpty = $("obsInsightsReliabilityEmpty");
    if (relEmpty) relEmpty.classList.toggle("hidden", rel.length > 0);
  }

  function toggleWfGroup(groupKey) {
    if (!groupKey) return;
    const key = String(groupKey);
    if (state.wfExpandedGroups.has(key)) state.wfExpandedGroups.delete(key);
    else state.wfExpandedGroups.add(key);
    const runId = key.split("|")[0];
    const run = state.agentRuns.find((r) => String(r.run_id || "") === runId);
    if (run) fillAgentDetailContainer(runId, run);
  }

  function toggleAgentRunDetail(runId) {
    if (!runId) return;
    const id = String(runId);
    if (state.agentRunsExpanded.has(id)) {
      state.agentRunsExpanded.delete(id);
    } else {
      state.agentRunsExpanded.add(id);
    }
    renderAgentRuns();
    if (state.agentRunsExpanded.has(id)) loadAgentRunDetail(id);
  }

  async function loadAgentRunDetail(runId, retry) {
    const id = String(runId);
    const run = state.agentRuns.find((r) => String(r.run_id != null ? r.run_id : "") === id);
    if (!run) return;
    if (state.agentDetails.has(id) || state.agentDetailsPending.has(id)) {
      fillAgentDetailContainer(id, run);
      return;
    }
    state.agentDetailsPending.add(id);
    fillAgentDetailContainer(id, run);
    try {
      const data = await agentsGet("/admin/observability/agent-runs/" + encodeURIComponent(id));
      state.agentDetails.set(id, {
        steps: Array.isArray(data.steps) ? data.steps : [],
        handoffs: Array.isArray(data.run && data.run.handoffs) ? data.run.handoffs : [],
      });
    } catch (err) {
      console.debug("Agent run detail fetch failed", err);
      // One automatic retry covers a row expanded before its cache was warm;
      // anything persistent (404) shows up inline in the detail row.
      if (!retry) {
        state.agentDetailsPending.delete(id);
        setTimeout(() => {
          if (state.agentRunsExpanded.has(id)) loadAgentRunDetail(id, true);
        }, 3000);
        return;
      }
      state.agentDetails.set(id, { error: true });
    } finally {
      state.agentDetailsPending.delete(id);
      fillAgentDetailContainer(id, run);
    }
  }

  function fillAgentDetailContainer(runId, run) {
    const container = document.getElementById("obsAgentDetail-" + cssSafeId(runId));
    if (!container) return;
    const id = String(runId);
    container.replaceChildren(buildAgentDetail(run, state.agentDetails.get(id)));
    // Baseline comparison chips (this run vs the agent's trailing median).
    const slot = el("div", { cls: "flex flex-wrap items-center gap-1.5 text-micro" });
    const detailEl = container.firstElementChild;
    if (detailEl) detailEl.insertBefore(slot, detailEl.firstChild);
    const fill = (cmp) => {
      slot.replaceChildren();
      if (!cmp) return;
      const specs = [["dur", cmp.duration], ["cost", cmp.cost], ["tokens", cmp.tokens]];
      for (const [label, c] of specs) {
        if (!c || !c.comparable) {
          if (c && !c.comparable) slot.appendChild(el("span", { cls: "rounded-control border border-hairline px-1.5 py-0.5 text-ink-muted", text: label + ": n/a", attrs: { title: "not enough history for this agent (needs \u226520 runs)" } }));
          continue;
        }
        const hot = c.ratio >= 2;
        slot.appendChild(el("span", {
          cls: "rounded-control border px-1.5 py-0.5 font-semibold " + (hot ? "border-warn/25 bg-warn/10 text-warn" : "border-hairline text-ink-muted"),
          text: `${label} \u00d7${c.ratio}`,
          attrs: { title: `${c.ratio}x the agent's median ${label} (p50 ${c.baseline_p50}, n=${c.n} runs/21d)` },
        }));
      }
    };
    if (state.runComparisons.has(id)) { fill(state.runComparisons.get(id)); return; }
    agentsGet("/admin/observability/agent-runs/" + encodeURIComponent(id) + "/compare")
      .then((cmp) => { state.runComparisons.set(id, cmp); if (document.body.contains(container)) fill(cmp); })
      .catch(() => state.runComparisons.set(id, null));
  }

  function buildAgentDetail(run, detail) {
    const wrap = el("div", { cls: "space-y-2" });
    // Handoff chips ("coder → reviewer") live next to a run's identity.
    const handoffs = Array.isArray(run.handoffs) ? run.handoffs : [];
    const idRow = el("div", { cls: "flex flex-wrap items-center gap-2" }, [
      el("span", { cls: "text-micro font-bold uppercase tracking-wider text-ink-muted", text: "Run " + String(run.run_id || DASH) }),
    ]);
    if (handoffs.length) {
      idRow.appendChild(el("span", { cls: "text-micro text-ink-muted", text: "handoffs:" }));
      for (const h of handoffs) {
        idRow.appendChild(el("span", {
          cls: "inline-flex items-center rounded-control border border-accent/25 bg-accent/10 px-2 py-0.5 text-micro font-medium text-accent",
          text: `${h.from != null ? h.from : DASH} \u2192 ${h.to != null ? h.to : DASH}`,
          attrs: { title: h.ts ? String(h.ts) : "" },
        }));
      }
    }
    wrap.appendChild(idRow);

    if (!detail) {
      wrap.appendChild(el("p", { cls: "text-caption text-ink-muted flex items-center gap-1.5", text: "Loading steps\u2026" }));
      return wrap;
    }
    if (detail.error) {
      wrap.appendChild(el("p", { cls: "text-caption text-warn", text: "Step detail unavailable — run-steps endpoint may not be deployed yet." }));
      return wrap;
    }

    const steps = detail.steps;
    if (!steps.length) {
      wrap.appendChild(el("p", { cls: "text-caption text-ink-muted", text: "No steps recorded for this run." }));
      return wrap;
    }

    // Time axis spans the run duration, extended if a step falls outside it.
    const t0 = parseTs(run.first_ts);
    let spanMs = 1;
    if (t0) {
      const t1 = parseTs(run.last_ts);
      let end = t1 ? t1.getTime() : Date.now();
      for (const s of steps) {
        const st = parseTs(s.ts);
        if (st) end = Math.max(end, st.getTime() + Math.max(isNum(s.dur_ms) ? s.dur_ms : 0, 0));
      }
      spanMs = Math.max(1, end - t0.getTime());
    }

    const KIND_CLS = {
      llm: "bg-step-llm",
      tool: "bg-step-tool",
      mcp: "bg-step-mcp",
    };
    const KIND_FALLBACK = "bg-step-other";
    const ordered = steps.slice().sort((a, b) => (Number(a.seq) || 0) - (Number(b.seq) || 0));

    const grid = el("div", { cls: "rounded-control border border-hairline bg-surface-base p-2" });
    const header = el("div", { cls: "grid grid-cols-[9rem_1fr] sm:grid-cols-[14rem_1fr] gap-2 mb-1" }, [
      el("span", { cls: "text-micro font-bold uppercase tracking-wider text-ink-muted", text: "Step" }),
      el("div", { cls: "flex justify-between text-micro text-ink-muted tabular-nums" }, [
        el("span", { text: "0ms" }),
        el("span", { text: fmtMs(spanMs) }),
      ]),
    ]);
    grid.appendChild(header);

    const stepSpan = (s) => {
      const st = parseTs(s.ts);
      const offsetMs = st && t0 ? Math.max(0, st.getTime() - t0.getTime()) : 0;
      const durMs = isNum(s.dur_ms) && s.dur_ms > 0 ? s.dur_ms : Math.max(spanMs * 0.005, 1);
      return { offsetMs, durMs };
    };
    const detailTextOf = (s, kind) =>
      kind === "llm" ? (s.model || DASH) : (kind === "tool" || kind === "mcp" ? (s.tool || DASH) : (s.tool || s.model || DASH));
    const stepTip = (s) => {
      const tipBits = [];
      if (s.model) tipBits.push("model: " + s.model);
      if (s.server) tipBits.push("server: " + s.server);
      if (s.tool) tipBits.push("tool: " + s.tool);
      tipBits.push("dur: " + fmtMs(s.dur_ms));
      if (isNum(s.ttft_ms)) tipBits.push("ttft: " + fmtMs(s.ttft_ms));
      tipBits.push(`tokens: ${(s.tokens_in || 0).toLocaleString()} in / ${(s.tokens_out || 0).toLocaleString()} out`);
      if (s.error) tipBits.push("error: " + String(s.error));
      if (s.agent) tipBits.push("agent: " + String(s.agent));
      return tipBits.join(" \u00b7 ");
    };
    const isFailed = (s) => norm(s.status) === "failed" || norm(s.status) === "error";
    const barRow = (kind, labelParts, leftPct, widthPct, failed, tip) => {
      const bar = el("div", {
        cls: "h-3 rounded-sm opacity-90 hover:opacity-100 " + (KIND_CLS[kind] || KIND_FALLBACK) + (failed ? " ring-2 ring-down" : ""),
        attrs: { style: `margin-left:${leftPct.toFixed(2)}%;width:${widthPct.toFixed(2)}%;`, title: tip },
      });
      return el("div", {
        cls: "grid grid-cols-[9rem_1fr] sm:grid-cols-[14rem_1fr] gap-2 items-center py-0.5" + (failed ? " text-down" : ""),
        attrs: { title: tip },
      }, [
        el("div", { cls: "flex items-center gap-1.5 min-w-0" }, labelParts),
        el("div", { cls: "relative h-3 rounded-sm bg-surface-inset overflow-hidden" }, [bar]),
      ]);
    };
    const kindChip = (kind) => el("span", { cls: "inline-flex items-center rounded-control border border-hairline px-1 py-px text-micro uppercase font-bold text-ink-muted shrink-0", text: kind || DASH });

    // Runs can carry hundreds of repeating steps (agent loops hammering one
    // model/tool). Collapse consecutive identical (kind, target) steps into a
    // single "\u00d7N" row the user can expand; long runs stay scannable.
    const GROUP_THRESHOLD = 24;
    const groups = [];
    for (let i = 0; i < ordered.length; i++) {
      const s = ordered[i];
      const kind = norm(s.kind);
      const detailText = detailTextOf(s, kind);
      const prev = groups[groups.length - 1];
      if (prev && prev.kind === kind && prev.detailText === detailText) prev.members.push(s);
      else groups.push({ kind, detailText, members: [s] });
    }
    const collapsible = ordered.length >= GROUP_THRESHOLD;
    const runKey = String(run.run_id || "");

    for (const g of groups) {
      const collapse = collapsible && g.members.length > 1;
      const groupKey = runKey + "|" + g.kind + "|" + g.detailText + "|" + (g.members[0].seq != null ? g.members[0].seq : 0);
      const expanded = state.wfExpandedGroups.has(groupKey);

      const renderMember = (s) => {
        const { offsetMs, durMs } = stepSpan(s);
        const leftPct = Math.min(99.5, (offsetMs / spanMs) * 100);
        const widthPct = Math.max(0.5, Math.min(100 - leftPct, (durMs / spanMs) * 100));
        const labelParts = [
          el("span", { cls: "text-micro text-ink-muted w-6 shrink-0 tabular-nums", text: "#" + (s.seq != null ? s.seq : DASH) }),
          kindChip(g.kind),
          el("span", { cls: "truncate font-mono text-xs text-ink", text: g.detailText, attrs: { title: String(g.detailText) } }),
        ];
        return barRow(g.kind, labelParts, leftPct, widthPct, isFailed(s), stepTip(s));
      };

      if (!collapse || expanded) {
        if (collapse && expanded) {
          grid.appendChild(groupRow(g, groupKey, true));
          for (const s of g.members) grid.appendChild(renderMember(s));
        } else {
          for (const s of g.members) grid.appendChild(renderMember(s));
        }
        continue;
      }
      grid.appendChild(groupRow(g, groupKey, false));
    }

    function groupRow(g, groupKey, isOpen) {
      // Union span across members; duration is the sum (bar shows the span).
      let minOff = Infinity, maxEnd = 0, totalDur = 0, fails = 0;
      for (const s of g.members) {
        const { offsetMs, durMs } = stepSpan(s);
        minOff = Math.min(minOff, offsetMs);
        maxEnd = Math.max(maxEnd, offsetMs + durMs);
        totalDur += isNum(s.dur_ms) && s.dur_ms > 0 ? s.dur_ms : 0;
        if (isFailed(s)) fails++;
      }
      if (!isFinite(minOff)) minOff = 0;
      const leftPct = Math.min(99.5, (minOff / spanMs) * 100);
      const widthPct = Math.max(0.5, Math.min(100 - leftPct, ((maxEnd - minOff) / spanMs) * 100));
      const first = g.members[0], last = g.members[g.members.length - 1];

      const labelParts = [
        el("span", { cls: "text-micro text-ink-muted shrink-0 tabular-nums", text: "#" + (first.seq != null ? first.seq : DASH) + (g.members.length > 1 ? "\u2013" + (last.seq != null ? last.seq : DASH) : "") }),
        kindChip(g.kind),
        el("span", { cls: "truncate font-mono text-xs text-ink", text: g.detailText, attrs: { title: String(g.detailText) } }),
        el("button", {
          cls: "inline-flex items-center gap-0.5 rounded-control border border-accent/30 bg-accent/10 px-1.5 py-px text-micro font-bold text-accent hover:bg-accent/20 shrink-0",
          text: "\u00d7" + g.members.length,
          attrs: { type: "button", "data-action": "wf-toggle-group", "data-group": groupKey, "aria-expanded": isOpen ? "true" : "false", title: isOpen ? "Collapse " + g.members.length + " steps" : "Expand " + g.members.length + " steps" },
        }),
      ];
      const tip = `\u00d7${g.members.length} ${g.kind || "step"} steps \u00b7 total ${fmtMs(totalDur)} \u00b7 span ${fmtMs(maxEnd - minOff)}` + (fails ? ` \u00b7 ${fails} failed` : "");
      return barRow(g.kind, labelParts, leftPct, widthPct, fails > 0, tip);
    }
    wrap.appendChild(grid);

    // Legend
    wrap.appendChild(el("div", { cls: "flex flex-wrap items-center gap-3 text-micro text-ink-muted" }, [
      el("span", { cls: "flex items-center gap-1" }, [el("span", { cls: "inline-block h-2 w-2 rounded-sm bg-step-llm" }), el("span", { text: "LLM" })]),
      el("span", { cls: "flex items-center gap-1" }, [el("span", { cls: "inline-block h-2 w-2 rounded-sm bg-step-tool" }), el("span", { text: "Tool" })]),
      el("span", { cls: "flex items-center gap-1" }, [el("span", { cls: "inline-block h-2 w-2 rounded-sm bg-step-mcp" }), el("span", { text: "MCP" })]),
      el("span", { cls: "flex items-center gap-1" }, [el("span", { cls: "inline-block h-2 w-2 rounded-sm bg-step-other" }), el("span", { text: "Other" })]),
      el("span", { cls: "flex items-center gap-1" }, [el("span", { cls: "inline-block h-2 w-2 rounded-sm ring-2 ring-down" }), el("span", { text: "Failed step" })]),
    ]));
    return wrap;
  }

  // ── Port Access tab ─────────────────────────────────────────────────
  const PA_VERDICT_LABEL = {
    gateway: "gateway",
    trusted_proxy: "trusted proxy",
    trusted_by_agent: "agent allowlist",
    local: "local",
    unexplained: "unexplained",
  };
  const PA_SEVERITY = {
    clean: ["ok", "all hits explained"],
    unexplained_hits: ["down", "unexplained hits on model ports"],
    no_allowlist: ["warn", "agents without a trusted-IP allowlist"],
    no_agent_data: ["warn", "no agent reporting port data"],
    empty: ["muted", "no GPU hosts"],
    disabled: ["muted", "report disabled"],
  };

  async function refreshPortAccess(opts) {
    const note = $("obsPortAccessNote");
    try {
      const url = "/admin/observability/port-access" + (opts && opts.force ? "?refresh=true" : "");
      const report = await agentsGet(url);
      renderPortAccess(report || {});
      if (note) note.classList.add("hidden");
      const updated = $("obsPortAccessUpdated");
      if (updated) updated.textContent = "updated " + fmtTsLocal(new Date().toISOString());
    } catch (err) {
      console.debug("port-access refresh failed", err);
      if (note) {
        note.textContent = "Port Access unavailable — the report endpoint returned an error.";
        note.classList.remove("hidden");
      }
    }
  }

  function renderPortAccess(report) {
    const t = report.totals || {};
    setText($("obsPortAccessPorts"), fmtInt(t.ports_watched) + " (" + fmtInt(t.ports_listening) + " listening)");
    setText($("obsPortAccessHits"), fmtInt(t.hits));
    const un = $("obsPortAccessUnexplained");
    setText(un, fmtInt(t.hits_unexplained));
    if (un) un.className = "text-lg font-bold " + (Number(t.hits_unexplained) > 0 ? "text-down" : "text-ok");
    setText($("obsPortAccessRouted"), fmtInt(t.routed_requests));

    const sevEl = $("obsPortAccessSeverity");
    if (sevEl) {
      const sev = PA_SEVERITY[report.severity] || ["muted", report.severity || DASH];
      sevEl.textContent = sev[1];
      sevEl.className = "rounded-control border border-hairline px-2 py-1 text-caption font-medium " +
        (sev[0] === "down" ? "text-down" : sev[0] === "warn" ? "text-warn" : sev[0] === "ok" ? "text-ok" : "text-ink-muted");
    }
    setText($("obsPortAccessExplanation"), report.explanation || "");

    const wrap = $("obsPortAccessHosts");
    const empty = $("obsPortAccessEmpty");
    if (!wrap) return;
    const hosts = Array.isArray(report.hosts) ? report.hosts : [];
    if (!hosts.length) {
      wrap.replaceChildren();
      if (empty) empty.classList.remove("hidden");
      return;
    }
    if (empty) empty.classList.add("hidden");
    wrap.replaceChildren(...hosts.map(paHostCard));
  }

  function paHostCard(host) {
    const body = [];
    if (!host.reporting) {
      body.push(el("p", { cls: "text-caption text-warn", text: host.error || "agent did not report port data" }));
    } else {
      if (host.error) body.push(el("p", { cls: "text-caption text-warn", text: String(host.error) }));
      if (host.note) body.push(el("p", { cls: "text-caption text-ink-muted", text: String(host.note) }));
      const ports = Array.isArray(host.ports) ? host.ports : [];
      if (!ports.length) body.push(el("p", { cls: "text-caption text-ink-muted", text: "No ports watched on this host." }));
      ports.forEach((p) => body.push(paPortBlock(p)));
    }
    const meta = [];
    meta.push(el("span", { cls: "text-micro text-ink-muted", text: "egress " + paDash(host.egress_ip) + " · trusted " + ((host.trusted_ips || []).join(", ") || "none configured") + (host.observed_at ? " · observed " + fmtTsLocal(host.observed_at) : "") }));
    return el("div", { cls: "rounded-panel border border-hairline bg-surface-raised shadow-rest overflow-hidden" }, [
      el("div", { cls: "flex flex-wrap items-center gap-2 px-4 py-2 border-b border-hairline bg-surface-inset" }, [
        el("span", { cls: "text-sm font-bold text-ink", text: paDash(host.host) }),
        el("span", { cls: "text-micro text-ink-muted", text: paDash(host.url) }),
        el("span", { cls: "ml-auto text-micro " + (Number(host.hits_unexplained) > 0 ? "text-down font-semibold" : "text-ink-muted"),
                     text: fmtInt(host.hits) + " hits · " + fmtInt(host.hits_unexplained) + " unexplained · " + fmtInt(host.gateway_hits) + " routed" }),
      ]),
      el("div", { cls: "p-4 space-y-4" }, meta.concat(body)),
    ]);
  }

  function paPortBlock(port) {
    const head = el("div", { cls: "flex flex-wrap items-center gap-2" }, [
      el("span", { cls: "text-sm font-semibold text-ink", text: ":" + (isNum(port.port) ? port.port : DASH) }),
      paBadge(port.listening ? "listening" : "not listening", port.listening ? "ok" : "warn"),
      paBadge(port.gateway_routed ? "gateway routed here" : "no gateway traffic in window", port.gateway_routed ? "ok" : "muted"),
      el("span", { cls: "text-micro text-ink-muted", text: [port.kind, (port.engines || []).join("/"), (port.models || []).join("/")].filter(Boolean).join(" · ") || DASH }),
    ]);
    const children = [head];
    const wl = port.workload;
    if (wl && typeof wl === "object") children.push(paWorkload(wl));
    const peers = Array.isArray(port.peers) ? port.peers : [];
    if (peers.length) {
      const table = el("table", { cls: "w-full text-left text-caption" }, [
        el("thead", null, [el("tr", { cls: "text-micro uppercase tracking-wider text-ink-muted" }, [
          el("th", { cls: "py-1 pr-3 font-semibold", text: "Requester IP" }),
          el("th", { cls: "py-1 pr-3 font-semibold text-right", text: "Hits" }),
          el("th", { cls: "py-1 pr-3 font-semibold", text: "First seen" }),
          el("th", { cls: "py-1 pr-3 font-semibold", text: "Last seen" }),
          el("th", { cls: "py-1 pr-3 font-semibold", text: "Verdict" }),
          el("th", { cls: "py-1 font-semibold", text: "Tokens (gateway ledger)" }),
        ])]),
        el("tbody", { cls: "divide-y divide-hairline" }, peers.map(paPeerRow)),
      ]);
      children.push(el("div", { cls: "overflow-x-auto" }, [table]));
    } else {
      children.push(el("p", { cls: "text-caption text-ink-muted", text: "No connections observed on this port yet." }));
    }
    return el("div", { cls: "rounded-control border border-hairline bg-surface-inset p-3 space-y-2" }, children);
  }

  function paPeerRow(peer) {
    const verdict = String(peer.verdict || "");
    const tone = !peer.explained ? "down" : verdict === "gateway" ? "ok" : "muted";
    const reasons = (peer.reasons || []).join("; ");
    const tokens = Array.isArray(peer.tokens) ? peer.tokens : [];
    const tokenText = tokens.length
      ? tokens.slice(0, 4).map((tk) => (tk.key_prefix || DASH) + (tk.owner_name || tk.owner_email || tk.owner_id ? " · " + (tk.owner_name || tk.owner_email || tk.owner_id) : "") + (tk.model ? " · " + tk.model : "") + " ×" + fmtInt(tk.count) + (tk.last_seen ? " @" + fmtTsLocal(tk.last_seen) : "")).join("  |  ") + (tokens.length > 4 ? "  |  +" + (tokens.length - 4) + " more" : "")
      : peer.token_attribution === "none" ? "no gateway traffic from this IP" : DASH;
    const attribution = peer.token_attribution === "port" ? " (port candidates)" : peer.token_attribution === "ip" ? " (IP match)" : "";
    return el("tr", null, [
      el("td", { cls: "py-1.5 pr-3 font-mono text-ink", text: paDash(peer.ip) }),
      el("td", { cls: "py-1.5 pr-3 text-right tabular-nums" + (Number(peer.hits) > 0 ? " font-semibold" : ""), text: fmtInt(peer.hits) }),
      el("td", { cls: "py-1.5 pr-3 text-ink-muted whitespace-nowrap", text: fmtTsLocal(peer.first_seen) }),
      el("td", { cls: "py-1.5 pr-3 text-ink-muted whitespace-nowrap", text: fmtTsLocal(peer.last_seen) }),
      el("td", { cls: "py-1.5 pr-3" }, [el("span", { cls: "rounded border border-hairline px-1.5 py-0.5 text-micro " + (tone === "down" ? "text-down" : tone === "ok" ? "text-ok" : "text-ink-muted"), text: PA_VERDICT_LABEL[verdict] || verdict || DASH, attrs: reasons ? { title: reasons } : null })]),
      el("td", { cls: "py-1.5 text-micro text-ink-muted max-w-md truncate", text: tokenText + attribution, attrs: { title: tokenText + attribution } }),
    ]);
  }

  function paWorkload(wl) {
    const bits = [];
    const push = (label, value) => { if (value) bits.push(label + " " + value); };
    push("runtime:", wl.runtime);
    push("pod:", wl.pod && (wl.namespace ? wl.namespace + "/" + wl.pod : wl.pod));
    push("container:", wl.name || (wl.container_id ? String(wl.container_id).slice(0, 12) : null));
    push("image:", wl.image);
    push("process:", wl.process);
    if (wl.proxy_process) bits.push("docker-proxy listener");
    push("detected by:", wl.detected_by);
    const node = el("div", { cls: "flex flex-wrap items-center gap-2 text-micro text-ink-muted" }, [
      el("i", { cls: "h-3 w-3", attrs: { "data-lucide": wl.runtime === "kubernetes" ? "container" : "box" } }),
      el("span", { text: bits.join(" · ") || DASH }),
    ]);
    if (wl.note) node.appendChild(el("span", { cls: "text-warn", text: "— " + wl.note }));
    return node;
  }

  function paBadge(text, tone) {
    return el("span", { cls: "rounded border border-hairline px-1.5 py-0.5 text-micro " + (tone === "ok" ? "text-ok" : tone === "warn" ? "text-warn" : "text-ink-muted"), text: text });
  }

  function setText(node, text) { if (node) node.textContent = text; }
  function paDash(v) { return v === null || v === undefined || v === "" ? DASH : String(v); }

  // ── Boot ────────────────────────────────────────────────────────────
  initSortHeaders();
  applySortIndicators("models");
  setTab("models");
  const bootTf = store.get("obs.timeframe", "1h");
  setTimeframe(bootTf);
  startStream();
  loadTraces();
})();
