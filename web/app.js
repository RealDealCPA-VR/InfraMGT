/* InfraMGT dashboard frontend. Vanilla ES2020, same-origin only.
   All data comes from the read-only API; nothing here writes back.
   No external assets, no inline scripts or styles, no eval. */
"use strict";

/* ---- Constants and state ---- */
const OVERVIEW_URL = "/api/v1/overview";
const STREAM_URL = "/api/v1/stream";
const MODELS_URL = "/api/v1/models";
const EVENTS_URL = "/api/v1/events?limit=20";
const EVENTS_STALE_MS = 10000;
const HISTORY_WINDOW_S = 3600;
const HISTORY_STALE_MS = 60000;
const DETAIL_STALE_MS = 6000;
const MODELS_STALE_MS = 8000;
const SVG_NS = "http://www.w3.org/2000/svg";
const TOPO_MIN_STAGE_PX = 860;

const STATUS_META = {
  nominal: { label: "Nominal", cls: "ok" },
  degraded: { label: "Degraded", cls: "warn" },
  outage: { label: "Outage", cls: "crit" },
  idle: { label: "Idle", cls: "idle" },
};

const HERO_TITLES = {
  nominal: "All systems nominal",
  degraded: "Degraded capacity",
  outage: "Fleet outage",
  idle: "Idle",
};

const SEVERITY_CLS = {
  ok: "dot-ok", nominal: "dot-ok",
  info: "dot-idle",
  warning: "dot-warn", degraded: "dot-warn",
  error: "dot-crit", critical: "dot-crit", outage: "dot-crit",
};

const EMPTY_ENDPOINTS = "No endpoints configured. Run python -m inframgt --init or add an endpoint in config.json, then restart the server.";
const EMPTY_NODES = "No nodes configured. Run python -m inframgt --init or add a node in config.json, then restart the server.";

const CONN_LABEL = { connecting: "Connecting", live: "Live", reconnecting: "Reconnecting" };

const LOGO_SVG = '<svg class="logo" width="16" height="16" viewBox="0 0 20 20" aria-hidden="true" focusable="false">' +
  '<rect x="1.5" y="1.5" width="7" height="5.5" rx="1.2"></rect>' +
  '<rect x="11.5" y="13" width="7" height="5.5" rx="1.2"></rect>' +
  '<path d="M5 7v4.5a2 2 0 0 0 2 2h4.5"></path></svg>';

/* App state. Card DOM is keyed and updated in place so expanded panels,
   focus and scroll survive every state tick. */
const state = {
  overview: null,
  tab: "topology",
  expanded: new Set(),          // "endpoint:<id>" | "node:<id>"
  endpointDetails: new Map(),   // id -> full snapshot (null = fetch failed)
  endpointDetailAt: new Map(),  // id -> last fetch time
  endpointBusy: new Set(),
  histories: new Map(),         // "target|metric" -> { points, fetchedAt, error }
  historyBusy: new Set(),
  models: null,
  modelsAt: 0,
  modelsBusy: false,
  events: null,                // persisted events from GET /api/v1/events (null = not fetched)
  eventsAt: 0,                 // when events were last fetched
  eventsBusy: false,
  modelsFilter: "",
  lastUpdated: 0,
  conn: "connecting",
};

/* ---- Small helpers ---- */
function $(sel, root) { return (root || document).querySelector(sel); }

function esc(v) {
  return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

function naHTML() { return '<span class="na" title="unavailable">n/a</span>'; }

/* ---- Formatters ---- */
function fmtBytes(v) {
  if (v == null || isNaN(v)) return null;
  const units = ["B", "KB", "MB", "GB", "TB", "PB"];
  let n = v, u = 0;
  while (n >= 1024 && u < units.length - 1) { n /= 1024; u++; }
  return u === 0 ? Math.round(n) + " B" : n.toFixed(1) + " " + units[u];
}

function fmtPct(v) {
  if (v == null || isNaN(v)) return null;
  return (v < 10 ? v.toFixed(1) : String(Math.round(v))) + "%";
}

function fmtCompact(v) {
  if (v == null || isNaN(v)) return null;
  const abs = Math.abs(v);
  if (abs < 1000) return String(Math.round(v * 10) / 10);
  if (abs < 1e6) return (v / 1e3).toFixed(1) + "K";
  if (abs < 1e9) return (v / 1e6).toFixed(1) + "M";
  if (abs < 1e12) return (v / 1e9).toFixed(1) + "B";
  return (v / 1e12).toFixed(1) + "T";
}

function fmtRate(v) {
  const s = fmtCompact(v);
  return s == null ? null : s + " tok/s";
}

function fmtInt(v) {
  if (v == null || isNaN(v)) return null;
  return Math.round(v).toLocaleString("en-US");
}

function fmtDuration(s) {
  if (s == null || isNaN(s)) return null;
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d > 0) return d + "d " + h + "h";
  if (h > 0) return h + "h " + m + "m";
  if (m > 0) return m + "m";
  return Math.round(s) + "s";
}

function fmtWatt(v) { return v == null || isNaN(v) ? null : Math.round(v) + " W"; }
function fmtTemp(v) { return v == null || isNaN(v) ? null : Math.round(v) + "\u00B0C"; }

function relTime(ms) {
  if (!ms) return null;
  let s = Math.round((Date.now() - ms) / 1000);
  if (s < 0) s = 0;
  if (s < 60) return s + "s ago";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  if (h < 24) return h + "h ago";
  return Math.floor(h / 24) + "d ago";
}

function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }

/* ---- Provenance: plain = measured, marker prefix = estimated, n/a = unavailable ---- */
function provFor(q, path, value) {
  if (value == null) return "unavailable";
  if (q && q[path] === "estimated") return "estimated";
  return "measured";
}

function provHTML(path, value, formatted, q, marker) {
  marker = marker || "\u2248";
  if (value == null) return naHTML();
  if (q && q[path] === "estimated") return '<span title="estimated">' + marker + esc(formatted) + "</span>";
  return esc(formatted);
}

/* Detail cells carry an explicit provenance chip. */
function provCell(label, path, value, fmt, q) {
  const p = provFor(q, path, value);
  const shown = value == null ? null : fmt(value);
  let v = shown == null ? naHTML() : esc(shown);
  v += '<span class="prov prov-' + p + '">' + p + "</span>";
  return '<div class="stat"><span class="stat-k">' + esc(label) + '</span><span class="stat-v mono">' + v + "</span></div>";
}

function anyEstimated(ov, path) {
  return (ov.endpoints || []).some(function (e) { return (e.quality || {})[path] === "estimated"; });
}

/* Aggregated rates reuse the same marker language as the cards. */
function rateKPIHTML(ov, path, v) {
  if (v == null) return naHTML();
  if (anyEstimated(ov, path)) return '<span title="estimated from counter delta">~' + esc(fmtRate(v)) + "</span>";
  return esc(fmtRate(v));
}

/* ---- API helpers ---- */
function showBanner() {
  const b = $("#banner");
  if (b) { b.textContent = "Connection lost. Retrying."; b.hidden = false; }
}

function showUnauthorizedBanner() {
  const b = $("#banner");
  if (!b) return;
  b.textContent = "Unauthorized. Open the dashboard with ?token=YOUR_TOKEN once, " +
    "or configure server.auth_token_env.";
  b.hidden = false;
}

function hideBanner() { const b = $("#banner"); if (b) b.hidden = true; }

/* ---- Optional bearer token ----
   When the dashboard is opened as ?token=SECRET once, the token is kept in
   sessionStorage and removed from the address bar so it does not linger in
   the URL or history. Every API fetch then sends it as a Bearer header, and
   the SSE stream carries it as ?token= (EventSource cannot set headers). */
const TOKEN_STORAGE_KEY = "inframgt_token";
let TOKEN = "";

(function loadToken() {
  let fromUrl = null;
  try { fromUrl = new URLSearchParams(location.search).get("token"); } catch (e) { fromUrl = null; }
  if (fromUrl) {
    TOKEN = fromUrl;
    try { sessionStorage.setItem(TOKEN_STORAGE_KEY, fromUrl); } catch (e) { /* storage unavailable */ }
    try {
      const url = new URL(location.href);
      url.searchParams.delete("token");
      history.replaceState(null, "", url.toString());
    } catch (e) { /* keep the URL as-is on older engines */ }
  } else {
    try { TOKEN = sessionStorage.getItem(TOKEN_STORAGE_KEY) || ""; } catch (e) { TOKEN = ""; }
  }
})();

function authToken() {
  if (TOKEN) return TOKEN;
  try { return sessionStorage.getItem(TOKEN_STORAGE_KEY) || ""; } catch (e) { return ""; }
}

function authHeaders(base) {
  const headers = base || {};
  const token = authToken();
  if (token) headers.Authorization = "Bearer " + token;
  return headers;
}

async function apiGet(path) {
  const resp = await fetch(path, { headers: authHeaders({ Accept: "application/json" }) });
  if (!resp.ok) {
    const err = new Error(resp.status === 401 ? "HTTP 401: unauthorized" : "HTTP " + resp.status);
    err.status = resp.status;
    throw err;
  }
  return await resp.json();
}

/* ---- Header: status pill, live indicator, clock ---- */
function renderHeader() {
  const ov = state.overview;
  const pill = $("#status-pill");
  if (ov && pill) {
    const meta = STATUS_META[ov.status] || STATUS_META.idle;
    pill.className = "pill pill-" + meta.cls;
    pill.innerHTML = '<span class="pill-dot"></span>' + meta.label;
  }
}

function renderConn() {
  const el = $("#live-indicator");
  if (!el) return;
  let key = state.conn;
  if (document.hidden) key = "paused";
  const cls = key === "live" ? "live-ok" : key === "paused" ? "live-idle" : "live-warn";
  const label = key === "paused" ? "Paused" : CONN_LABEL[key] || "Connecting";
  el.className = "live " + cls;
  el.innerHTML = '<span class="live-dot"></span>' + label;
  updateHubConn();
}

/* Hub status line inside the topology view, kept current on connection change. */
function updateHubConn() {
  const hub = document.querySelector(".topo-hub-status");
  if (!hub) return;
  const live = state.conn === "live" && !document.hidden;
  const label = live ? "Live telemetry" : (state.conn === "connecting" ? "Connecting" : "Reconnecting");
  hub.className = "topo-hub-status " + (live ? "is-live" : "is-pending");
  hub.innerHTML = '<span class="live-dot"></span>' + esc(label);
}

function tickClock() {
  const el = $("#updated-clock");
  if (el && state.lastUpdated) {
    el.textContent = relTime(state.lastUpdated);
    el.title = new Date(state.lastUpdated).toLocaleString();
  }
  document.querySelectorAll(".ev-time").forEach(function (n) {
    const ts = Number(n.getAttribute("data-ts"));
    if (ts) n.textContent = relTime(ts);
  });
}

/* ---- Hero ---- */
function heroSubline(ov) {
  const s = ov.summary || {};
  const nodes = s.nodes || { total: 0, online: 0 };
  const eps = s.endpoints || { total: 0, healthy: 0 };
  const models = s.models || { loaded: 0 };
  if (ov.status === "idle") return "No targets configured yet. Add nodes and endpoints in config.json.";
  const parts = [];
  const offNodes = nodes.total - nodes.online;
  const unreach = eps.total - eps.healthy;
  if (offNodes > 0) parts.push(plural(offNodes, "physical node") + " offline");
  if (unreach > 0) parts.push(plural(unreach, "endpoint") + " unreachable");
  parts.push(plural(nodes.online, "physical node") + " online");
  parts.push(plural(eps.healthy, "logical endpoint") + " healthy");
  parts.push(plural(models.loaded, "model") + " loaded");
  return parts.join(" \u00B7 ");
}

function renderHero() {
  const t = $("#hero-title"), s = $("#hero-sub");
  if (!t || !s) return;
  const ov = state.overview;
  if (!ov) {
    t.textContent = "Awaiting telemetry";
    s.textContent = "Connecting to telemetry...";
    return;
  }
  t.textContent = HERO_TITLES[ov.status] || "Idle";
  s.textContent = heroSubline(ov);
}

/* ---- Tab count badges ---- */
function renderTabs() {
  const ov = state.overview;
  const counts = { endpoints: null, nodes: null, models: null };
  if (ov && ov.summary) {
    counts.endpoints = ov.summary.endpoints.total;
    counts.nodes = ov.summary.nodes.total;
    counts.models = ov.summary.models.loaded;
  }
  document.querySelectorAll(".tab").forEach(function (b) {
    const badge = b.querySelector(".tab-count");
    if (!badge) return;
    const v = counts[b.getAttribute("data-tab")];
    if (v == null) { badge.hidden = true; badge.textContent = ""; }
    else { badge.hidden = false; badge.textContent = String(v); }
  });
}

/* ---- KPI strip ---- */
function kpiCard(label, valueHTML, subHTML, valueCls) {
  const accent = valueCls === "crit-text" ? " kpi-crit" : valueCls === "warn-text" ? " kpi-warn" : "";
  return '<div class="kpi' + accent + '"><span class="kpi-label">' + esc(label) + '</span>' +
    '<span class="kpi-value mono' + (valueCls ? " " + valueCls : "") + '">' + valueHTML + "</span>" +
    '<span class="kpi-sub">' + (subHTML || "") + "</span></div>";
}

function ratioKPI(label, on, total, word) {
  const valueCls = total > 0 && on < total ? (on === 0 ? "crit-text" : "warn-text") : "";
  return kpiCard(label, esc(on + "/" + total), esc(word), valueCls);
}

function renderKPIs() {
  const ov = state.overview;
  if (!ov) return;
  const s = ov.summary;
  $("#kpis").innerHTML =
    ratioKPI("Nodes", s.nodes.online, s.nodes.total, "online") +
    ratioKPI("Endpoints", s.endpoints.healthy, s.endpoints.total, "healthy") +
    kpiCard("Models", esc(fmtInt(s.models.loaded)), esc(String(s.models.available)) + " available") +
    kpiCard("Requests", s.requests.active == null ? naHTML() : esc(fmtInt(s.requests.active)),
      "queued " + (s.requests.queued == null ? naHTML() : esc(fmtInt(s.requests.queued)))) +
    kpiCard("Token throughput", rateKPIHTML(ov, "tokens.generation_per_sec", s.tokens.generation_per_sec),
      "prompt " + rateKPIHTML(ov, "tokens.prompt_per_sec", s.tokens.prompt_per_sec)) +
    kpiCard("Events 24h", esc(fmtInt(s.events_24h)), "last 24 hours");
}

/* ---- Sparklines and history cache ---- */
function metricFmt(metric, v) {
  if (v == null) return null;
  if (/_bytes$/.test(metric)) return fmtBytes(v);
  if (/_pct$/.test(metric)) return fmtPct(v);
  if (/per_sec$/.test(metric)) return fmtRate(v);
  return fmtCompact(v);
}

function sparkSVG(pts) {
  const w = 240, h = 48, pad = 3;
  const vals = pts.map(function (p) { return p.v; });
  const min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
  const range = max - min;
  const t0 = pts[0].ts, t1 = pts[pts.length - 1].ts;
  const span = t1 - t0 || 1;
  const px = function (ts) { return pad + ((ts - t0) / span) * (w - 2 * pad); };
  const py = range === 0
    ? function () { return h / 2; }
    : function (v) { return h - pad - ((v - min) / range) * (h - 2 * pad); };
  const line = pts.map(function (p) {
    return px(p.ts).toFixed(1) + "," + py(p.v).toFixed(1);
  }).join(" ");
  const area = pad + "," + (h - pad) + " " + line + " " + (w - pad) + "," + (h - pad);
  return '<svg class="spark" viewBox="0 0 ' + w + " " + h + '" preserveAspectRatio="none" role="img" aria-label="sparkline">' +
    '<polygon class="spark-area" points="' + area + '"></polygon>' +
    '<polyline class="spark-line" points="' + line + '"></polyline></svg>';
}

function chartBlock(target, metric, label) {
  const key = target + "|" + metric;
  const entry = state.histories.get(key);
  let body;
  if (!entry) {
    body = '<div class="spark-loading" role="status" aria-label="Loading history"></div>';
  } else if (entry.error) {
    body = '<div class="muted">History unavailable.</div>';
  } else {
    const pts = entry.points.filter(function (p) { return p.v != null; });
    if (pts.length < 2) {
      body = '<div class="muted">No history yet.</div>';
    } else {
      const vals = pts.map(function (p) { return p.v; });
      const f = function (v) { return metricFmt(metric, v) || "-"; };
      body = sparkSVG(pts) +
        '<div class="spark-stats">min ' + esc(f(Math.min.apply(null, vals))) +
        " \u00B7 max " + esc(f(Math.max.apply(null, vals))) +
        " \u00B7 now " + esc(f(vals[vals.length - 1])) + "</div>";
    }
  }
  return '<div class="spark-block"><span class="spark-label">' + esc(label) + "</span>" + body + "</div>";
}

function chartsHTML(target, specs) {
  return '<div class="charts">' + specs.map(function (s) {
    return chartBlock(target, s[0], s[1]);
  }).join("") + "</div>";
}

function ensureHistory(target, metric) {
  const key = target + "|" + metric;
  const entry = state.histories.get(key);
  const staleMs = entry && entry.error ? 2 * HISTORY_STALE_MS : HISTORY_STALE_MS;
  if (entry && Date.now() - entry.fetchedAt < staleMs) return;
  if (state.historyBusy.has(key)) return;
  state.historyBusy.add(key);
  fetchHistory(target, metric);
}

async function fetchHistory(target, metric) {
  const key = target + "|" + metric;
  try {
    const data = await apiGet("/api/v1/history?target=" + encodeURIComponent(target) +
      "&metric=" + encodeURIComponent(metric) + "&window=" + HISTORY_WINDOW_S);
    state.histories.set(key, { points: data.points || [], fetchedAt: Date.now(), error: false });
  } catch (e) {
    state.histories.set(key, { points: [], fetchedAt: Date.now(), error: true });
  } finally {
    state.historyBusy.delete(key);
  }
  renderTab();
}

/* ---- Card fragments ---- */
function miniBar(pct) {
  const w = pct == null || isNaN(pct) ? 0 : Math.max(0, Math.min(100, pct));
  let cls = "bar";
  if (pct != null && !isNaN(pct)) {
    if (pct >= 90) cls += " bar-crit";
    else if (pct >= 75) cls += " bar-warn";
  }
  return '<span class="' + cls + '" data-w="' + w.toFixed(1) + '"><span class="bar-fill"></span></span>';
}

function applyBars(root) {
  root.querySelectorAll(".bar").forEach(function (bar) {
    bar.style.setProperty("--w", (Number(bar.getAttribute("data-w")) || 0).toFixed(1) + "%");
  });
}

function stat(k, v) {
  return '<div class="stat"><span class="stat-k">' + esc(k) + '</span><span class="stat-v mono">' + v + "</span></div>";
}

function section(label, inner) {
  return '<div class="detail-section"><h3 class="sec-label">' + esc(label) + "</h3>" + inner + "</div>";
}

function counterGrid(cells) { return '<div class="counter-grid">' + cells.join("") + "</div>"; }

function engineBadge(e) {
  const name = e.detected_engine || e.engine || "unknown";
  let html = '<span class="tag">' + esc(name) + "</span>";
  if (e.engine === "auto") html += '<span class="tag tag-auto" title="engine detected automatically">auto</span>';
  return html;
}

/* ---- Endpoint cards ---- */
function epSummaryHTML(e) {
  const q = e.quality || {};
  const req = e.requests || {};
  const tok = e.tokens || {};
  const met = e.metrics || {};
  const nodeChips = (e.nodes || []).length
    ? e.nodes.map(function (n) {
        return '<button type="button" class="chip" data-goto-node="' + esc(n) +
          '" title="Go to node ' + esc(n) + '">' + esc(n) + "</button>";
      }).join("")
    : '<span class="tag tag-muted">unbound / distributed</span>';
  const loaded = (e.models_loaded || []).length;
  const avail = e.models_available_count;
  const tokHTML = provHTML("tokens.generation_per_sec", tok.generation_per_sec, fmtRate(tok.generation_per_sec), q, "~");
  const kvHTML = provHTML("metrics.kv_cache_usage", met.kv_cache_usage, fmtPct(met.kv_cache_usage), q, "~");
  const gpuHTML = provHTML("metrics.gpu_memory_used_bytes", met.gpu_memory_used_bytes, fmtBytes(met.gpu_memory_used_bytes), q, "~");
  let html = '<div class="sum-head">' +
    '<span class="dot ' + (e.reachable ? "dot-ok" : "dot-crit") + '"></span>' +
    '<span class="sum-name" title="' + esc(e.name || e.id) + '">' + esc(e.name || e.id) + "</span>" +
    engineBadge(e) + "</div>";
  html += '<div class="sum-line">' + nodeChips + "</div>";
  html += '<div class="sum-line mono">' + esc(String(loaded)) + " loaded \u00B7 " + esc(String(avail)) + " available</div>";
  if (!e.reachable) {
    html += '<div class="err-line" title="' + esc(e.error || "unreachable") + '">Unreachable: ' +
      esc(e.error || "unknown error") + "</div>";
  }
  html += '<div class="metrics-row">' +
    '<span class="m"><span class="m-k">act</span><span class="m-v">' +
      provHTML("requests.active", req.active, fmtInt(req.active), q, "~") + "</span></span>" +
    '<span class="m"><span class="m-k">queued</span><span class="m-v">' +
      provHTML("requests.queued", req.queued, fmtInt(req.queued), q, "~") + "</span></span>" +
    '<span class="m"><span class="m-k">tok/s</span><span class="m-v">' + tokHTML + "</span></span>" +
    '<span class="m"><span class="m-k">kv</span><span class="m-v">' + kvHTML + "</span></span>" +
    '<span class="m"><span class="m-k">gpu</span><span class="m-v">' + gpuHTML + "</span></span>" +
    "</div>";
  return html;
}

function loadedModelsTable(e) {
  const rows = e.models_loaded || [];
  if (!rows.length) return '<div class="muted">No models loaded.</div>';
  return '<table class="table"><thead><tr><th>Model</th><th>Quant</th><th>Ctx</th><th>Size</th><th>State</th></tr></thead><tbody>' +
    rows.map(function (m) {
      return "<tr>" +
        '<td class="mono" title="' + esc(m.id) + '">' + esc(m.id) + "</td>" +
        "<td>" + esc(m.quantization || "-") + "</td>" +
        '<td class="mono">' + esc(fmtCompact(m.context_length) || "-") + "</td>" +
        '<td class="mono">' + esc(fmtBytes(m.size_bytes) || "-") + "</td>" +
        "<td>" + esc(m.state || "-") + "</td></tr>";
    }).join("") + "</tbody></table>";
}

function availableModelsHTML(id) {
  if (!state.endpointDetails.has(id)) return '<div class="muted">Loading available models...</div>';
  const det = state.endpointDetails.get(id);
  if (!det) return '<div class="muted">Endpoint details unavailable.</div>';
  const avail = det.models_available || [];
  if (!avail.length) return '<div class="muted">None reported.</div>';
  return '<div class="chip-wrap">' + avail.map(function (m) {
    const title = [m.id,
      m.quantization ? "quant " + m.quantization : null,
      m.context_length ? "ctx " + fmtCompact(m.context_length) : null,
      m.size_bytes ? fmtBytes(m.size_bytes) : null].filter(Boolean).join(" \u00B7 ");
    return '<span class="chip" title="' + esc(title) + '">' + esc(m.id) + "</span>";
  }).join("") + "</div>";
}

function epDetailHTML(e) {
  const q = e.quality || {};
  let html = "";
  const specs = [
    ["requests.active", "Requests active"],
    ["tokens.generation_per_sec", "Generation tok/s"],
  ];
  if (e.metrics && e.metrics.kv_cache_usage != null) {
    specs.push(["metrics.kv_cache_usage", "KV cache usage"]);
  }
  html += chartsHTML("endpoint:" + e.id, specs);
  html += section("Loaded models", loadedModelsTable(e));
  html += section("Available models", availableModelsHTML(e.id));
  html += section("Requests", counterGrid([
    provCell("Active", "requests.active", e.requests.active, fmtInt, q),
    provCell("Queued", "requests.queued", e.requests.queued, fmtInt, q),
    provCell("Max concurrency", "requests.max_concurrency", e.requests.max_concurrency, fmtInt, q),
    provCell("Completed", "requests.total_completed", e.requests.total_completed, fmtInt, q),
    provCell("Failed", "requests.failed", e.requests.failed, fmtInt, q),
  ]));
  html += section("Tokens", counterGrid([
    provCell("Prompt rate", "tokens.prompt_per_sec", e.tokens.prompt_per_sec, fmtRate, q),
    provCell("Generation rate", "tokens.generation_per_sec", e.tokens.generation_per_sec, fmtRate, q),
    provCell("Prompt total", "tokens.total_prompt", e.tokens.total_prompt, fmtCompact, q),
    provCell("Generation total", "tokens.total_generation", e.tokens.total_generation, fmtCompact, q),
  ]));
  html += section("Metrics", counterGrid([
    provCell("GPU memory used", "metrics.gpu_memory_used_bytes", e.metrics.gpu_memory_used_bytes, fmtBytes, q),
    provCell("GPU utilization", "metrics.gpu_utilization_pct", e.metrics.gpu_utilization_pct, fmtPct, q),
    provCell("Memory used", "metrics.memory_used_bytes", e.metrics.memory_used_bytes, fmtBytes, q),
    provCell("KV cache", "metrics.kv_cache_usage", e.metrics.kv_cache_usage, fmtPct, q),
  ]));
  html += section("Capabilities", (e.capabilities || []).length
    ? '<div class="chip-wrap">' + e.capabilities.map(function (c) {
        return '<span class="tag">' + esc(c) + "</span>";
      }).join("") + "</div>"
    : '<div class="muted">None reported.</div>');
  if ((e.notes || []).length) {
    html += section("Notes", '<ul class="notes">' + e.notes.map(function (n) {
      return "<li>" + esc(n) + "</li>";
    }).join("") + "</ul>");
  }
  const foot = [];
  if (e.base_url) foot.push(esc(e.base_url));
  if (e.latency_ms != null) foot.push(Math.round(e.latency_ms) + " ms latency");
  if (e.last_seen) foot.push("last seen " + esc(String(e.last_seen)));
  if (foot.length) html += '<div class="muted detail-foot">' + foot.join(" \u00B7 ") + "</div>";
  return html;
}

/* ---- Node cards ---- */
function osLine(n) {
  const os = n.os || {};
  return [n.hostname, [os.name, os.version].filter(Boolean).join(" ")].filter(Boolean).join(" \u00B7 ");
}

function nodeSummaryHTML(n) {
  const q = n.quality || {};
  const gpus = n.gpus || [];
  const temps = gpus.map(function (g) { return g.temperature_c; }).filter(function (v) { return v != null; });
  const hot = temps.length ? Math.max.apply(null, temps) : null;
  const gpuLine = gpus.length
    ? gpus.length + " GPU" + (gpus.length === 1 ? "" : "s") + (hot != null ? " \u00B7 " + Math.round(hot) + "\u00B0C hottest" : "")
    : "No GPUs";
  const lat = n.latency_ms == null ? naHTML() : esc(Math.round(n.latency_ms) + " ms");
  let html = '<div class="sum-head">' +
    '<span class="dot ' + (n.online ? "dot-ok" : "dot-crit") + '"></span>' +
    '<span class="sum-name" title="' + esc(n.name || n.id) + '">' + esc(n.name || n.id) + "</span>" +
    (n.role ? '<span class="tag">' + esc(n.role) + "</span>" : "") + "</div>";
  html += '<div class="sum-line">' + esc(osLine(n) || "host unknown") + " \u00B7 " + lat + "</div>";
  if (!n.online && n.error) {
    html += '<div class="err-line" title="' + esc(n.error) + '">Offline: ' + esc(n.error) + "</div>";
  }
  html += '<div class="metrics-row">' +
    '<span class="m"><span class="m-k">cpu</span><span class="m-v">' +
      provHTML("cpu.usage_pct", n.cpu.usage_pct, fmtPct(n.cpu.usage_pct), q) + "</span>" + miniBar(n.cpu.usage_pct) + "</span>" +
    '<span class="m"><span class="m-k">mem</span><span class="m-v">' +
      provHTML("memory.usage_pct", n.memory.usage_pct, fmtPct(n.memory.usage_pct), q) + "</span>" + miniBar(n.memory.usage_pct) + "</span>" +
    '<span class="m"><span class="m-k">gpus</span><span class="m-v">' + esc(gpuLine) + "</span></span>" +
    "</div>";
  return html;
}

function gpuTableHTML(n) {
  const q = n.quality || {};
  const gpus = n.gpus || [];
  if (!gpus.length) return '<div class="muted">No GPUs reported.</div>';
  return '<table class="table"><thead><tr><th>GPU</th><th>VRAM</th><th>Util</th><th>Temp</th><th>Power</th><th>Fan</th></tr></thead><tbody>' +
    gpus.map(function (g) {
      const base = "gpus." + g.index + ".";
      const vramPct = (g.memory_used_bytes != null && g.memory_total_bytes)
        ? (g.memory_used_bytes / g.memory_total_bytes) * 100 : null;
      return "<tr>" +
        '<td class="mono" title="' + esc(g.name || "") + '">' + esc(g.name || "GPU " + g.index) + "</td>" +
        '<td class="mono">' +
          provHTML(base + "memory_used_bytes", g.memory_used_bytes, fmtBytes(g.memory_used_bytes), q) + " / " +
          provHTML(base + "memory_total_bytes", g.memory_total_bytes, fmtBytes(g.memory_total_bytes), q) +
          miniBar(vramPct) + "</td>" +
        '<td class="mono">' + provHTML(base + "utilization_pct", g.utilization_pct, fmtPct(g.utilization_pct), q) + "</td>" +
        '<td class="mono">' + provHTML(base + "temperature_c", g.temperature_c, fmtTemp(g.temperature_c), q) + "</td>" +
        '<td class="mono">' +
          provHTML(base + "power_w", g.power_w, fmtWatt(g.power_w), q) + " / " +
          provHTML(base + "power_limit_w", g.power_limit_w, fmtWatt(g.power_limit_w), q) + "</td>" +
        '<td class="mono">' + provHTML(base + "fan_pct", g.fan_pct, fmtPct(g.fan_pct), q) + "</td>" +
        "</tr>";
    }).join("") + "</tbody></table>";
}

function disksHTML(n) {
  const q = n.quality || {};
  const disks = n.disks || [];
  if (!disks.length) return "";
  return section("Disks", disks.map(function (d, i) {
    const pct = d.total_bytes ? ((d.used_bytes || 0) / d.total_bytes) * 100 : null;
    return '<div class="disk-row">' +
      '<span class="disk-mount mono" title="' + esc(d.mount || "") + '">' + esc(d.mount || "disk " + i) + "</span>" +
      miniBar(pct) +
      '<span class="mono">' +
        provHTML("disks." + i + ".used_bytes", d.used_bytes, fmtBytes(d.used_bytes), q) + " / " +
        provHTML("disks." + i + ".total_bytes", d.total_bytes, fmtBytes(d.total_bytes), q) +
      "</span></div>";
  }).join(""));
}

function boundEndpointsHTML(nodeId) {
  const eps = (((state.overview || {}).endpoints) || []).filter(function (e) {
    return (e.nodes || []).indexOf(nodeId) !== -1;
  });
  if (!eps.length) return '<div class="muted">No bound endpoints.</div>';
  return '<div class="chip-wrap">' + eps.map(function (e) {
    return '<button type="button" class="chip" data-goto-endpoint="' + esc(e.id) +
      '" title="Go to endpoint ' + esc(e.name || e.id) + '">' + esc(e.name || e.id) + "</button>";
  }).join("") + "</div>";
}

function nodeDetailHTML(n) {
  const q = n.quality || {};
  let html = "";
  const specs = [["cpu.usage_pct", "CPU percent"], ["memory.usage_pct", "Memory percent"]];
  if ((n.gpus || []).length) specs.push(["gpus.0.temperature_c", "GPU 0 temperature"]);
  html += chartsHTML("node:" + n.id, specs);

  html += section("CPU", counterGrid([
    stat("Model", n.cpu.model == null ? naHTML() : esc(n.cpu.model)),
    stat("Cores", provHTML("cpu.cores", n.cpu.cores, fmtInt(n.cpu.cores), q)),
    stat("Usage", provHTML("cpu.usage_pct", n.cpu.usage_pct, fmtPct(n.cpu.usage_pct), q)),
    stat("Load 1m", provHTML("cpu.load_1m", n.cpu.load_1m, fmtCompact(n.cpu.load_1m), q)),
  ]));

  const memBar = '<div class="bar bar-lg" data-w="' +
    (n.memory.usage_pct == null ? 0 : Math.max(0, Math.min(100, n.memory.usage_pct)).toFixed(1)) +
    '"><span class="bar-fill"></span></div>';
  html += section("Memory", memBar + '<div class="legend">' +
    provHTML("memory.used_bytes", n.memory.used_bytes, fmtBytes(n.memory.used_bytes), q) + " used of " +
    provHTML("memory.total_bytes", n.memory.total_bytes, fmtBytes(n.memory.total_bytes), q) + " \u00B7 " +
    provHTML("memory.available_bytes", n.memory.available_bytes, fmtBytes(n.memory.available_bytes), q) +
    " available</div>");

  html += section("GPUs", gpuTableHTML(n));
  const disks = disksHTML(n);
  if (disks) html += disks;

  html += section("System", counterGrid([
    stat("Uptime", provHTML("uptime_s", n.uptime_s, fmtDuration(n.uptime_s), q)),
    stat("Last seen", n.last_seen ? esc(String(n.last_seen)) : naHTML()),
    stat("Collected", n.collected_at ? esc(String(n.collected_at)) : naHTML()),
  ]));

  html += section("Bound endpoints", boundEndpointsHTML(n.id));

  if ((n.notes || []).length) {
    html += section("Notes", '<ul class="notes">' + n.notes.map(function (x) {
      return "<li>" + esc(x) + "</li>";
    }).join("") + "</ul>");
  }
  if (!n.online && n.error) {
    html += '<div class="err-line">Offline: ' + esc(n.error) + "</div>";
  }
  return html;
}

/* ---- Keyed card sync: create, update in place, drop stale ---- */
function stripVolatile(item) {
  const copy = {};
  for (const k in item) if (k !== "latency_ms" && k !== "last_seen" && k !== "collected_at") copy[k] = item[k];
  return JSON.stringify(copy);
}

function ensureCard(grid, key) {
  let card = grid.querySelector('.card[data-key="' + cssEscape(key) + '"]');
  if (!card) {
    card = document.createElement("article");
    card.className = "card";
    card.setAttribute("data-key", key);
    card.innerHTML = '<div class="card-head" role="button" tabindex="0" aria-expanded="false">' +
      '<span class="card-summary"></span></div><div class="card-body" hidden></div>';
    grid.appendChild(card);
  }
  return card;
}

function cssEscape(v) { return (window.CSS && CSS.escape) ? CSS.escape(v) : v.replace(/["\\]/g, "\\$&"); }

/* Whether history for the given metrics has landed (and how many points),
   folded into the detail signature so charts re-render when it arrives. */
function historySig(target, specs) {
  return specs.map(function (m) {
    const e = state.histories.get(target + "|" + m);
    return e ? String(e.points.length) + (e.error ? "e" : "") : "-";
  }).join(",");
}

/* Canonical card key: singular kind prefix, regardless of tab (plural) kind. */
function cardKey(kind, id) {
  return (kind === "endpoints" ? "endpoint:" : "node:") + id;
}

function updateCard(card, kind, item) {
  const key = cardKey(kind, item.id);
  const expanded = state.expanded.has(key);
  const head = card.querySelector(".card-head");
  const summary = card.querySelector(".card-summary");
  const sumSig = JSON.stringify(item);
  card.classList.toggle("st-ok", kind === "endpoints" ? !!item.reachable : !!item.online);
  card.classList.toggle("st-crit", kind === "endpoints" ? !item.reachable : !item.online);
  if (card._sumSig !== sumSig) {
    card._sumSig = sumSig;
    summary.innerHTML = kind === "endpoints" ? epSummaryHTML(item) : nodeSummaryHTML(item);
    applyBars(summary);
  }
  if (head.getAttribute("aria-expanded") !== String(expanded)) {
    head.setAttribute("aria-expanded", String(expanded));
  }
  const body = card.querySelector(".card-body");
  if (!expanded) {
    body.hidden = true;
    body.innerHTML = "";
    card._detailSig = null;
    return;
  }
  body.hidden = false;
  let dSig = stripVolatile(item);
  if (kind === "endpoints") {
    if (state.endpointDetails.has(item.id)) {
      dSig += "|" + JSON.stringify(state.endpointDetails.get(item.id) || null);
    }
    const specs = ["requests.active", "tokens.generation_per_sec"];
    if (item.metrics && item.metrics.kv_cache_usage != null) specs.push("metrics.kv_cache_usage");
    dSig += "|h:" + historySig("endpoint:" + item.id, specs);
  } else {
    const specs = ["cpu.usage_pct", "memory.usage_pct"];
    if ((item.gpus || []).length) specs.push("gpus.0.temperature_c");
    dSig += "|h:" + historySig("node:" + item.id, specs);
  }
  if (card._detailSig !== dSig) {
    card._detailSig = dSig;
    body.innerHTML = kind === "endpoints" ? epDetailHTML(item) : nodeDetailHTML(item);
    applyBars(body);
  }
}

function syncCards(grid, items, kind) {
  const seen = new Set();
  for (const item of items) {
    const key = cardKey(kind, item.id);
    seen.add(key);
    updateCard(ensureCard(grid, key), kind, item);
  }
  Array.from(grid.children).forEach(function (child) {
    if (!child.classList.contains("card") || !seen.has(child.getAttribute("data-key"))) child.remove();
  });
}

/* ---- Topology view ---- */
function topoSig(ov) {
  if (!ov) return "awaiting";
  return JSON.stringify([
    ov.status, ov.summary,
    (ov.nodes || []).map(stripVolatile),
    (ov.endpoints || []).map(stripVolatile),
  ]);
}

function hubHTML() {
  const ov = state.overview;
  const s = ov.summary || {};
  const nodes = s.nodes || { total: 0, online: 0 };
  const eps = s.endpoints || { total: 0, healthy: 0 };
  const live = state.conn === "live" && !document.hidden;
  const hubLabel = live ? "Live telemetry" : (state.conn === "connecting" ? "Connecting" : "Reconnecting");
  return '<div class="topo-core">' +
    '<span class="logo-mark logo-mark-lg" aria-hidden="true">' + LOGO_SVG + "</span>" +
    '<span class="topo-core-name">InfraMGT Hub</span>' +
    '<span class="topo-hub-status ' + (live ? "is-live" : "is-pending") + '"><span class="live-dot"></span>' + esc(hubLabel) + "</span>" +
    '<span class="topo-core-counts mono">' + esc(nodes.online + "/" + nodes.total + " nodes \u00B7 " + eps.healthy + "/" + eps.total + " endpoints") + "</span>" +
    "</div>";
}

function topoNodeItem(n) {
  const q = n.quality || {};
  const cpu = n.cpu || {}, mem = n.memory || {};
  const gpus = n.gpus || [];
  const temps = gpus.map(function (g) { return g.temperature_c; }).filter(function (v) { return v != null; });
  const hot = temps.length ? Math.max.apply(null, temps) : null;
  let gpuLine;
  if (!gpus.length) {
    gpuLine = "No GPUs";
  } else {
    gpuLine = plural(gpus.length, "GPU") + (hot != null ? " \u00B7 " + Math.round(hot) + "\u00B0C hottest" : "");
    if (hot == null) {
      const named = gpus.find(function (g) { return g.name; });
      if (named) gpuLine += " \u00B7 " + named.name;
    }
  }
  const subLine = n.online ? (osLine(n) || "host unknown") : (n.error || "offline");
  return '<button type="button" class="topo-item topo-node ' + (n.online ? "is-ok" : "is-crit") +
    '" data-goto-node="' + esc(n.id) + '" title="Open node ' + esc(n.name || n.id) + '">' +
    '<span class="topo-item-top">' +
      '<span class="dot ' + (n.online ? "dot-ok" : "dot-crit") + '"></span>' +
      '<span class="topo-item-name">' + esc(n.name || n.id) + "</span>" +
      (n.role ? '<span class="tag">' + esc(n.role) + "</span>" : "") +
      '<span class="topo-state ' + (n.online ? "st-ok" : "st-crit") + '">' + (n.online ? "Online" : "Offline") + "</span>" +
    "</span>" +
    '<span class="topo-item-sub" title="' + esc(subLine) + '">' + esc(subLine) + "</span>" +
    '<span class="topo-metrics">' +
      '<span class="tm"><span class="m-k">cpu</span><span class="m-v">' +
        provHTML("cpu.usage_pct", cpu.usage_pct, fmtPct(cpu.usage_pct), q) + "</span>" + miniBar(cpu.usage_pct) + "</span>" +
      '<span class="tm"><span class="m-k">mem</span><span class="m-v">' +
        provHTML("memory.usage_pct", mem.usage_pct, fmtPct(mem.usage_pct), q) + "</span>" + miniBar(mem.usage_pct) + "</span>" +
      '<span class="tm tm-wide"><span class="m-k">gpu</span><span class="m-v">' + esc(gpuLine) + "</span></span>" +
      '<span class="tm"><span class="m-k">lat</span><span class="m-v">' +
        (n.latency_ms == null ? naHTML() : esc(Math.round(n.latency_ms) + " ms")) + "</span></span>" +
    "</span></button>";
}

function topoEndpointItem(e) {
  const q = e.quality || {};
  const req = e.requests || {}, tok = e.tokens || {}, met = e.metrics || {};
  const loaded = e.models_loaded || [];
  const binding = (e.nodes || []).length
    ? e.nodes.map(function (n) {
        return '<span class="chip chip-static" title="Runs on node ' + esc(n) + '">' + esc(n) + "</span>";
      }).join("")
    : '<span class="tag tag-muted">unbound / distributed</span>';
  const modelLine = esc(String(loaded.length)) + " loaded \u00B7 " + esc(String(e.models_available_count)) + " available" +
    (loaded.length ? " \u00B7 " + esc(loaded[0].id) : "");
  let html = '<button type="button" class="topo-item topo-endpoint ' + (e.reachable ? "is-ok" : "is-crit") +
    '" data-goto-endpoint="' + esc(e.id) + '" title="Open endpoint ' + esc(e.name || e.id) + '">' +
    '<span class="topo-item-top">' +
      '<span class="dot ' + (e.reachable ? "dot-ok" : "dot-crit") + '"></span>' +
      '<span class="topo-item-name">' + esc(e.name || e.id) + "</span>" + engineBadge(e) +
      '<span class="topo-state ' + (e.reachable ? "st-ok" : "st-crit") + '">' + (e.reachable ? "Reachable" : "Unreachable") + "</span>" +
    "</span>" +
    '<span class="topo-item-sub">' + binding + "</span>" +
    '<span class="topo-item-sub mono">' + modelLine + "</span>";
  if (!e.reachable) {
    html += '<span class="topo-err" title="' + esc(e.error || "unreachable") + '">Unreachable: ' +
      esc(e.error || "unknown error") + "</span>";
  }
  html += '<span class="topo-metrics">' +
    '<span class="tm"><span class="m-k">act</span><span class="m-v">' +
      provHTML("requests.active", req.active, fmtInt(req.active), q, "~") + "</span></span>" +
    '<span class="tm"><span class="m-k">queued</span><span class="m-v">' +
      provHTML("requests.queued", req.queued, fmtInt(req.queued), q, "~") + "</span></span>" +
    '<span class="tm"><span class="m-k">tok/s</span><span class="m-v">' +
      provHTML("tokens.generation_per_sec", tok.generation_per_sec, fmtRate(tok.generation_per_sec), q, "~") + "</span></span>" +
    '<span class="tm"><span class="m-k">kv</span><span class="m-v">' +
      provHTML("metrics.kv_cache_usage", met.kv_cache_usage, fmtPct(met.kv_cache_usage), q, "~") + "</span></span>" +
    "</span></button>";
  return html;
}

function topoHTML(ov) {
  let subHTML = '<p class="topo-sub">Monitoring hub</p>';
  const head =
    '<div class="topo-head">' +
      '<div><h2 class="topo-title">Network fabric</h2>' + subHTML + "</div>" +
      '<ul class="topo-legend" aria-label="Topology legend">' +
        '<li><span class="lg-swatch lg-node"></span>Physical node</li>' +
        '<li><span class="lg-swatch lg-endpoint"></span>Logical endpoint</li>' +
        '<li><span class="lg-swatch lg-healthy"></span>Healthy link</li>' +
        '<li><span class="lg-swatch lg-disrupted"></span>Disrupted link</li>' +
      "</ul></div>";
  if (!ov) {
    return '<section class="panel topo-panel">' + head +
      '<div class="topo-wait muted">Connecting to telemetry...</div></section>';
  }
  const nodes = ov.nodes || [], eps = ov.endpoints || [];
  const s = ov.summary;
  subHTML = '<p class="topo-sub">Monitoring hub polling ' + esc(plural(s.nodes.total, "node")) +
    " and " + esc(plural(s.endpoints.total, "endpoint")) + "</p>";
  let inner;
  if (!nodes.length && !eps.length) {
    inner = '<div class="topo-empty">' +
      '<div class="events-ring" aria-hidden="true"></div>' +
      '<h3 class="topo-empty-title">No fabric configured yet</h3>' +
      '<p class="muted">Two quick steps and your fleet appears here:</p>' +
      '<ol class="topo-steps">' +
        '<li><span class="topo-cmd"><span class="topo-cmd-k">1</span><code>' +
          esc("python collector.py serve --bind <tailscale-ip> --port 8788") +
          '</code></span><span class="topo-cmd-note">Run on each compute node.</span></li>' +
        '<li><span class="topo-cmd"><span class="topo-cmd-k">2</span><code>' +
          esc("copy example.config.json to config.json and edit endpoints and nodes") +
          '</code></span><span class="topo-cmd-note">Then restart the server.</span></li>' +
      "</ol></div>";
  } else {
    const nodesCol = '<div class="topo-col topo-col-nodes">' +
      '<div class="topo-col-head">Physical nodes<span class="topo-count">' + esc(String(nodes.length)) + "</span></div>" +
      nodes.map(topoNodeItem).join("") + "</div>";
    const epsCol = '<div class="topo-col topo-col-eps">' +
      '<div class="topo-col-head">Logical endpoints<span class="topo-count">' + esc(String(eps.length)) + "</span></div>" +
      eps.map(topoEndpointItem).join("") + "</div>";
    const ghostCol = '<div class="topo-col topo-col-ghost" aria-hidden="true"></div>';
    inner = '<div class="topo-stage">' +
      '<svg class="topo-links" aria-hidden="true" focusable="false"></svg>' +
      (nodes.length ? nodesCol : ghostCol) +
      '<div class="topo-hub">' + hubHTML() + "</div>" +
      (eps.length ? epsCol : ghostCol) +
      "</div>";
  }
  return '<section class="panel topo-panel">' + head + inner + "</section>";
}

let topoRO = null;

function buildTopology(grid) {
  grid.innerHTML = topoHTML(state.overview);
  applyBars(grid);
  const stage = grid.querySelector(".topo-stage");
  if (topoRO) { topoRO.disconnect(); topoRO = null; }
  if (stage && typeof ResizeObserver !== "undefined") {
    topoRO = new ResizeObserver(function () { requestAnimationFrame(drawTopologyLinks); });
    topoRO.observe(stage);
  }
}

function clearLinks(svg) {
  while (svg.firstChild) svg.removeChild(svg.firstChild);
}

/* Draw the fabric links: cubic beziers from each node card's right edge to
   the hub's left edge, and from the hub's right edge to each endpoint card's
   left edge. Coordinates are stage-relative CSS px, so the SVG needs no
   viewBox. Links are cleared when not on topology, the stage is too narrow,
   or there are no targets. */
function drawTopologyLinks() {
  const grid = $("#grid");
  if (!grid || state.tab !== "topology") return;
  const svg = grid.querySelector(".topo-links");
  const stage = grid.querySelector(".topo-stage");
  if (!svg || !stage) return;
  if (!state.overview) { clearLinks(svg); return; }
  const stageRect = stage.getBoundingClientRect();
  if (stageRect.width < TOPO_MIN_STAGE_PX) { clearLinks(svg); return; }
  const nodes = state.overview.nodes || [], eps = state.overview.endpoints || [];
  if (!nodes.length && !eps.length) { clearLinks(svg); return; }
  const hub = stage.querySelector(".topo-core");
  if (!hub) { clearLinks(svg); return; }
  const hubRect = hub.getBoundingClientRect();
  const hubL = hubRect.left - stageRect.left;
  const hubR = hubRect.right - stageRect.left;
  const hubY = hubRect.top + hubRect.height / 2 - stageRect.top;
  const frag = document.createDocumentFragment();
  const addLink = function (x1, y1, x2, y2, healthy) {
    const dx = Math.max(36, Math.min(140, Math.abs(x2 - x1) / 2));
    const d = "M " + x1.toFixed(1) + " " + y1.toFixed(1) +
      " C " + (x1 + dx).toFixed(1) + " " + y1.toFixed(1) +
      ", " + (x2 - dx).toFixed(1) + " " + y2.toFixed(1) +
      ", " + x2.toFixed(1) + " " + y2.toFixed(1);
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    path.setAttribute("class", "topo-link " + (healthy ? "healthy" : "disrupted"));
    frag.appendChild(path);
  };
  nodes.forEach(function (n) {
    const el = stage.querySelector('.topo-node[data-goto-node="' + cssEscape(n.id) + '"]');
    if (!el) return;
    const r = el.getBoundingClientRect();
    addLink(r.right - stageRect.left, r.top + r.height / 2 - stageRect.top, hubL, hubY, !!n.online);
  });
  eps.forEach(function (e) {
    const el = stage.querySelector('.topo-endpoint[data-goto-endpoint="' + cssEscape(e.id) + '"]');
    if (!el) return;
    const r = el.getBoundingClientRect();
    addLink(hubR, hubY, r.left - stageRect.left, r.top + r.height / 2 - stageRect.top, !!e.reachable);
  });
  clearLinks(svg);
  svg.appendChild(frag);
}

/* ---- Models view ---- */
function buildModelsPanel(grid) {
  grid.innerHTML = '<div class="panel">' +
    '<div class="panel-head"><h2 class="sec-label">Models</h2>' +
    '<input id="models-filter" class="input" type="search" placeholder="Filter by model id" ' +
    'aria-label="Filter models"></div>' +
    '<div id="models-body" class="models-body"><div class="muted">Loading...</div></div></div>';
  const input = $("#models-filter");
  input.value = state.modelsFilter;
  input.addEventListener("input", function (e) {
    state.modelsFilter = e.target.value.trim().toLowerCase();
    updateModelsBody();
  });
}

function chipsOrNone(chips) { return chips.length ? '<div class="chip-wrap">' + chips.join("") + "</div>" : '<span class="muted">-</span>'; }

function updateModelsBody() {
  const body = $("#models-body");
  if (!body) return;
  const models = state.models;
  if (!models) { body.innerHTML = '<div class="muted">Loading...</div>'; return; }
  const filtered = models.filter(function (m) {
    return !state.modelsFilter || m.id.toLowerCase().indexOf(state.modelsFilter) !== -1;
  });
  if (!filtered.length) {
    body.innerHTML = '<div class="muted">' + (models.length ? "No models match." : "No models reported.") + "</div>";
    return;
  }
  body.innerHTML = '<table class="table"><thead><tr>' +
    "<th>Model</th><th>Quant</th><th>Ctx</th><th>Size</th><th>Loaded on</th><th>Available on</th>" +
    "</tr></thead><tbody>" + filtered.map(function (m) {
      return "<tr>" +
        '<td class="mono" title="' + esc(m.id) + '">' + esc(m.id) + "</td>" +
        "<td>" + esc(m.quantization || "-") + "</td>" +
        '<td class="mono">' + esc(fmtCompact(m.context_length) || "-") + "</td>" +
        '<td class="mono">' + esc(fmtBytes(m.size_bytes) || "-") + "</td>" +
        "<td>" + chipsOrNone((m.loaded || []).map(function (l) {
          return '<button type="button" class="chip" data-goto-endpoint="' + esc(l.endpoint_id) +
            '" title="state: ' + esc(l.state || "unknown") + '">' + esc(l.endpoint_id) + "</button>";
        })) + "</td>" +
        "<td>" + chipsOrNone((m.available || []).map(function (id) {
          return '<button type="button" class="chip" data-goto-endpoint="' + esc(id) + '">' + esc(id) + "</button>";
        })) + "</td></tr>";
    }).join("") + "</tbody></table>";
}

async function fetchModels() {
  if (state.modelsBusy) return;
  state.modelsBusy = true;
  try {
    const data = await apiGet(MODELS_URL);
    state.models = data.models || [];
    state.modelsAt = Date.now();
    updateModelsBody();
  } catch (e) { /* keep last known list */ }
  state.modelsBusy = false;
}

async function fetchEvents() {
  if (state.eventsBusy) return;
  state.eventsBusy = true;
  try {
    const data = await apiGet(EVENTS_URL);
    state.events = data.events || [];
    state.eventsAt = Date.now();
    renderEvents();
  } catch (e) { /* fetch failed: keep previous events */ }
  state.eventsBusy = false;
}

/* ---- Events rail ---- */
function renderEvents() {
  const list = $("#events-list");
  if (!list || !state.overview) return;
  const source = (state.events && state.events.length)
    ? state.events
    : ((state.overview && state.overview.events) || []);
  const events = source.slice().sort(function (a, b) { return b.ts - a.ts; }).slice(0, 20);
  if (!events.length) {
    list.innerHTML = '<li class="events-empty"><span class="events-ring" aria-hidden="true"></span>No transitions recorded yet.</li>';
    return;
  }
  const epIds = {};
  (state.overview.endpoints || []).forEach(function (e) { epIds[e.id] = true; });
  const nodeIds = {};
  (state.overview.nodes || []).forEach(function (n) { nodeIds[n.id] = true; });
  list.innerHTML = events.map(function (e) {
    const ts = e.ts ? e.ts * 1000 : null;
    const sev = SEVERITY_CLS[e.severity] || "dot-idle";
    const inner = '<span class="dot ' + sev + '"></span>' +
      '<span class="ev-time" data-ts="' + (ts || "") + '">' + esc(relTime(ts) || "-") + "</span>" +
      '<span class="ev-msg" title="' + esc(e.message || "") + '">' + esc(e.message || "") + "</span>";
    const tt = e.target_type, tid = e.target_id;
    if (tt === "endpoint" && tid && epIds[tid]) {
      return '<li class="ev ev-goto" role="button" tabindex="0" data-goto-endpoint="' + esc(tid) +
        '" title="Go to endpoint ' + esc(tid) + '">' + inner + "</li>";
    }
    if (tt === "node" && tid && nodeIds[tid]) {
      return '<li class="ev ev-goto" role="button" tabindex="0" data-goto-node="' + esc(tid) +
        '" title="Go to node ' + esc(tid) + '">' + inner + "</li>";
    }
    return "<li class=\"ev\">" + inner + "</li>";
  }).join("");
}

/* ---- Render pipeline ---- */
function renderTab() {
  const grid = $("#grid");
  if (!grid) return;
  if (state.tab === "models") {
    if (grid._view !== "models") {
      grid._view = "models";
      buildModelsPanel(grid);
    }
    updateModelsBody();
    if (Date.now() - state.modelsAt > MODELS_STALE_MS) fetchModels();
    return;
  }
  if (state.tab === "topology") {
    const sig = topoSig(state.overview);
    if (grid._view !== "topology" || grid._topoSig !== sig) {
      grid._view = "topology";
      grid._topoSig = sig;
      buildTopology(grid);
    }
    requestAnimationFrame(drawTopologyLinks);
    return;
  }
  if (grid._view !== state.tab) grid._view = state.tab;
  if (!state.overview) {
    grid.innerHTML = '<div class="empty">Loading...</div>';
    return;
  }
  const items = state.tab === "endpoints" ? state.overview.endpoints : state.overview.nodes;
  if (!items.length) {
    grid.innerHTML = '<div class="empty">' + esc(state.tab === "endpoints" ? EMPTY_ENDPOINTS : EMPTY_NODES) + "</div>";
    return;
  }
  syncCards(grid, items, state.tab);
}

function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll(".tab").forEach(function (b) {
    const active = b.getAttribute("data-tab") === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  });
  renderTab();
  refreshExpandedData();
}

function gotoEndpoint(id) {
  setTab("endpoints");
  const key = cardKey("endpoints", id);
  state.expanded.add(key);
  renderTab();
  refreshExpandedData();
  const card = $("#grid").querySelector('.card[data-key="' + cssEscape(key) + '"]');
  if (card) card.scrollIntoView({ block: "nearest" });
}

function gotoNode(id) {
  setTab("nodes");
  const key = cardKey("nodes", id);
  state.expanded.add(key);
  renderTab();
  refreshExpandedData();
  const card = $("#grid").querySelector('.card[data-key="' + cssEscape(key) + '"]');
  if (card) card.scrollIntoView({ block: "nearest" });
}

function applyOverview(ov) {
  state.overview = ov;
  state.lastUpdated = Date.now();
  hideBanner();
  renderHeader();
  renderHero();
  renderTabs();
  renderKPIs();
  renderTab();
  renderEvents();
  if (!state.eventsBusy && Date.now() - state.eventsAt > EVENTS_STALE_MS) fetchEvents();
  refreshExpandedData();
}

/* ---- Data refresh for expanded cards ---- */
async function fetchEndpointDetail(id) {
  if (state.endpointBusy.has(id)) return;
  state.endpointBusy.add(id);
  try {
    const data = await apiGet("/api/v1/endpoints/" + encodeURIComponent(id));
    state.endpointDetails.set(id, data.endpoint || null);
  } catch (e) {
    state.endpointDetails.set(id, null);
  }
  state.endpointDetailAt.set(id, Date.now());
  state.endpointBusy.delete(id);
  renderTab();
}

function refreshExpandedData() {
  if (!state.overview) return;
  const epIds = {};
  (state.overview.endpoints || []).forEach(function (e) { epIds[e.id] = true; });
  const nodeIds = {};
  (state.overview.nodes || []).forEach(function (n) { nodeIds[n.id] = true; });
  state.expanded.forEach(function (key) {
    const i = key.indexOf(":");
    const kind = key.slice(0, i), id = key.slice(i + 1);
    if (kind === "endpoint" && epIds[id]) {
      const ep = (state.overview.endpoints || []).find(function (x) { return x.id === id; });
      const at = state.endpointDetailAt.get(id) || 0;
      if (Date.now() - at > DETAIL_STALE_MS) fetchEndpointDetail(id);
      ensureHistory("endpoint:" + id, "requests.active");
      ensureHistory("endpoint:" + id, "tokens.generation_per_sec");
      if (ep && ep.metrics && ep.metrics.kv_cache_usage != null) {
        ensureHistory("endpoint:" + id, "metrics.kv_cache_usage");
      }
    } else if (kind === "node" && nodeIds[id]) {
      const node = (state.overview.nodes || []).find(function (n) { return n.id === id; });
      ensureHistory("node:" + id, "cpu.usage_pct");
      ensureHistory("node:" + id, "memory.usage_pct");
      if (node && (node.gpus || []).length) ensureHistory("node:" + id, "gpus.0.temperature_c");
    }
  });
}

async function fetchOverview() {
  try {
    const ov = await apiGet(OVERVIEW_URL);
    applyOverview(ov);
  } catch (e) {
    if (e && e.status === 401) showUnauthorizedBanner();
    else showBanner();
  }
}

/* ---- Wiring and boot ---- */
function onGridClick(e) {
  const gotoEp = e.target.closest("[data-goto-endpoint]");
  if (gotoEp) { gotoEndpoint(gotoEp.getAttribute("data-goto-endpoint")); return; }
  const gotoNode_ = e.target.closest("[data-goto-node]");
  if (gotoNode_) { gotoNode(gotoNode_.getAttribute("data-goto-node")); return; }
  const head = e.target.closest(".card-head");
  if (head) toggleCard(head);
}

function toggleCard(head) {
  const card = head.closest(".card");
  const key = card.getAttribute("data-key");
  if (state.expanded.has(key)) state.expanded.delete(key);
  else state.expanded.add(key);
  renderTab();
  refreshExpandedData();
}

/* Keyboard parity for the div-based card head: Enter or Space toggles like a
   click. Keys coming from inner buttons (goto chips) keep their own behavior. */
function onGridKeydown(e) {
  if (e.key !== "Enter" && e.key !== " ") return;
  if (e.target.closest("button")) return;
  const head = e.target.closest(".card-head");
  if (!head) return;
  if (e.key === " ") e.preventDefault();
  toggleCard(head);
}

function onEventsActivate(e) {
  const el = e.target.closest("[data-goto-endpoint],[data-goto-node]");
  if (!el) return;
  if (el.hasAttribute("data-goto-endpoint")) gotoEndpoint(el.getAttribute("data-goto-endpoint"));
  else gotoNode(el.getAttribute("data-goto-node"));
}

function streamURL() {
  const token = authToken();
  return token ? STREAM_URL + "?token=" + encodeURIComponent(token) : STREAM_URL;
}

function connectStream() {
  let es;
  try { es = new EventSource(streamURL()); } catch (e) { state.conn = "reconnecting"; renderConn(); return; }
  es.addEventListener("state", function (ev) {
    try { applyOverview(JSON.parse(ev.data)); } catch (err) { /* malformed frame: keep last state */ }
  });
  es.onopen = function () {
    state.conn = "live";
    hideBanner();
    renderConn();
  };
  es.onerror = function () {
    state.conn = "reconnecting";
    renderConn(); // EventSource reconnects on its own
  };
}

function boot() {
  $("#refresh-btn").addEventListener("click", fetchOverview);
  document.querySelector(".tabs").addEventListener("click", function (e) {
    const tab = e.target.closest(".tab");
    if (tab) setTab(tab.getAttribute("data-tab"));
  });
  $("#grid").addEventListener("click", onGridClick);
  $("#grid").addEventListener("keydown", onGridKeydown);
  const evList = $("#events-list");
  if (evList) {
    evList.addEventListener("click", onEventsActivate);
    evList.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      const row = e.target.closest(".ev-goto");
      if (!row) return;
      e.preventDefault();
      onEventsActivate({ target: row });
    });
  }
  document.addEventListener("visibilitychange", function () {
    renderConn();
    if (!document.hidden && Date.now() - state.lastUpdated > 15000) fetchOverview();
  });
  window.addEventListener("resize", function () { requestAnimationFrame(drawTopologyLinks); });
  if (document.fonts && document.fonts.ready && document.fonts.ready.then) {
    document.fonts.ready.then(function () { requestAnimationFrame(drawTopologyLinks); });
  }
  renderConn();
  renderHero();
  renderTab();
  fetchOverview();
  connectStream();
  setInterval(tickClock, 1000);
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot);
} else {
  boot();
}
