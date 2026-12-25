/* InfraMGT dashboard frontend. Vanilla ES2020, same-origin only.
   All data comes from the read-only API; nothing here writes back.
   No external assets, no inline scripts or styles, no eval. */
"use strict";

/* ---- Constants and state ---- */
const HEALTH_URL = "/api/v1/health";
const CONFIG_URL = "/api/v1/config";
const OVERVIEW_URL = "/api/v1/overview";
const STREAM_URL = "/api/v1/stream";
const MODELS_URL = "/api/v1/models";
const EVENTS_WINDOW_S = 86400;
const EVENTS_STALE_MS = 4000;
const HISTORY_DEFAULT_WINDOW_S = 3600;
const HISTORY_STALE_MS = 60000;
const DETAIL_STALE_MS = 6000;
const MODELS_STALE_MS = 8000;
const SSE_RETRY_MIN_MS = 1000;
const SSE_RETRY_MAX_MS = 30000;
const TOPO_COLLAPSE_PX = 860;
const SVG_NS = "http://www.w3.org/2000/svg";
const TOKEN_STORAGE_KEY = "inframgt_token";

const VALID_TABS = ["topology", "endpoints", "nodes", "models"];

const HISTORY_WINDOWS = [
  { seconds: 900, label: "15m" },
  { seconds: 3600, label: "1h" },
  { seconds: 21600, label: "6h" },
  { seconds: 86400, label: "24h" },
  { seconds: 604800, label: "7d" },
];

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

const VENDOR_META = {
  nvidia: { label: "NVIDIA", cls: "tag-vendor-nvidia" },
  apple: { label: "Apple", cls: "tag-vendor-apple" },
  amd: { label: "AMD", cls: "tag-vendor-amd" },
  intel: { label: "Intel", cls: "tag-vendor-intel" },
};

const VOLATILE_KEYS = new Set(["latency_ms", "last_seen", "collected_at", "uptime_s"]);

const EMPTY_ENDPOINTS = "No endpoints configured. Edit config.json to add endpoints " +
  "(or delete it and run python -m inframgt --init --tailscale), then restart the server.";
const EMPTY_NODES = "No nodes configured. Start collector.py on a host " +
  "(with --tailscale and --token-env) and add it to config.json, then restart the server.";

const LOGO_SVG = '<svg class="logo" width="16" height="16" viewBox="0 0 20 20" aria-hidden="true" focusable="false">' +
  '<rect x="1.5" y="1.5" width="7" height="5.5" rx="1.2"></rect>' +
  '<rect x="11.5" y="13" width="7" height="5.5" rx="1.2"></rect>' +
  '<path d="M5 7v4.5a2 2 0 0 0 2 2h4.5"></path></svg>';

const CHEVRON_SVG = '<svg class="card-chevron" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
  '<path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"></path></svg>';

/* App state. Card DOM is keyed and updated in place so expanded panels,
   focus and scroll survive every state tick. */
const state = {
  overview: null,
  health: null,
  healthBusy: false,
  config: null,
  configLoaded: false,
  configBusy: false,
  historyEnabled: true,
  pollIntervalS: 10,
  historyWindowS: HISTORY_DEFAULT_WINDOW_S,
  tab: "topology",
  expanded: new Set(),            // "endpoint:<id>" | "node:<id>"
  nodeGpuIndex: new Map(),        // nodeId -> selected GPU array index
  endpointDetails: new Map(),     // id -> full snapshot (null = initial fetch failed)
  endpointDetailAt: new Map(),    // id -> last fetch time
  endpointDetailStale: new Set(), // id -> last refresh failed, showing cached detail
  endpointBusy: new Set(),
  histories: new Map(),           // "target|metric|window" -> { points, fetchedAt, error, stale }
  historyBusy: new Set(),
  models: null,
  modelsAt: 0,
  modelsBusy: false,
  modelsError: null,
  events: null,                   // persisted events from GET /api/v1/events
  eventsAt: 0,
  eventsBusy: false,
  seenOverviewEvents: new Set(),
  modelsFilter: "",
  filters: {
    endpoints: { query: "", status: "all" },
    nodes: { query: "", status: "all" },
  },
  lastUpdated: 0,
  generatedAtMs: 0,
  generatedAtIso: "",
  conn: "connecting",             // "connecting" | "live" | "reconnecting" | "unauthorized" | "forbidden"
  blockedStatus: null,            // null | 401 | 403
};

let TOKEN = "";
let eventSource = null;
let sseReconnectTimer = null;
let sseRetryDelay = SSE_RETRY_MIN_MS;
let topoRO = null;
let topoRafId = 0;

/* ---- Safe object lookup & small helpers ---- */
function hasOwn(obj, key) {
  return obj != null && Object.prototype.hasOwnProperty.call(obj, key);
}

function ownGet(obj, key, fallback) {
  return hasOwn(obj, key) ? obj[key] : fallback;
}

function $(sel, root) { return (root || document).querySelector(sel); }

function esc(v) {
  return String(v == null ? "" : v).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

function safeDomId(prefix, key) {
  return prefix + "-" + String(key).replace(/[^a-zA-Z0-9_-]/g, function (ch) {
    return "_" + ch.charCodeAt(0).toString(16) + "_";
  });
}

function naHTML() { return '<span class="na" title="unavailable">n/a</span>'; }

function scrubUrl(url) {
  if (url == null || url === "") return "";
  return String(url).replace(/([a-z][a-z0-9+.-]*:\/\/)[^\s/@]+@/gi, "$1***@");
}

function severityClass(severity) {
  return ownGet(SEVERITY_CLS, String(severity || ""), "dot-idle");
}

function vendorBadge(vendor) {
  if (!vendor) return "";
  const key = String(vendor).trim().toLowerCase();
  if (!key) return "";
  const meta = ownGet(VENDOR_META, key, null);
  if (meta) {
    return '<span class="tag tag-vendor ' + meta.cls + '">' + esc(meta.label) + "</span>";
  }
  return '<span class="tag tag-vendor">' + esc(String(vendor)) + "</span>";
}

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

function relTime(ms, nowMs) {
  if (!ms || isNaN(ms)) return null;
  const now = nowMs != null ? nowMs : Date.now();
  let s = Math.round((now - ms) / 1000);
  if (s < 0) s = 0;
  if (s < 60) return s + "s ago";
  const m = Math.floor(s / 60);
  if (m < 60) return m + "m ago";
  const h = Math.floor(m / 60);
  if (h < 24) return h + "h ago";
  return Math.floor(h / 24) + "d ago";
}

function fmtTimestampHTML(iso, liveField) {
  const fieldAttr = liveField ? ' data-live-field="' + esc(liveField) + '"' : "";
  if (!iso) return "<span" + fieldAttr + ">" + naHTML() + "</span>";
  const s = String(iso);
  const ms = Date.parse(s);
  if (!isNaN(ms)) {
    const shown = relTime(ms) || s;
    return '<span' + fieldAttr + ' data-iso="' + esc(s) + '" title="' + esc(s) + '">' + esc(shown) + "</span>";
  }
  return '<span' + fieldAttr + ' title="' + esc(s) + '">' + esc(s) + "</span>";
}

function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }

/* ---- Provenance: plain = measured, ~ prefix = estimated, n/a = unavailable ---- */
function provFor(q, path, value) {
  if (value == null) return "unavailable";
  if (ownGet(q, path, null) === "estimated") return "estimated";
  return "measured";
}

function provHTML(path, value, formatted, q, marker) {
  marker = marker || "~";
  if (value == null || formatted == null) return naHTML();
  if (ownGet(q, path, null) === "estimated") {
    return '<span title="estimated">' + esc(marker) + esc(formatted) + "</span>";
  }
  return esc(formatted);
}

/* Detail cells carry an explicit provenance chip and unified ~ prefix when estimated. */
function provCell(label, path, value, fmt, q) {
  const p = provFor(q, path, value);
  const shown = value == null ? null : fmt(value);
  let v;
  if (shown == null) {
    v = naHTML();
  } else if (p === "estimated") {
    v = '<span title="estimated">~' + esc(shown) + "</span>";
  } else {
    v = esc(shown);
  }
  v += '<span class="prov prov-' + p + '">' + p + "</span>";
  return '<div class="stat"><span class="stat-k">' + esc(label) + '</span><span class="stat-v mono">' + v + "</span></div>";
}

function anyEstimated(ov, path) {
  return (ov.endpoints || []).some(function (e) {
    return ownGet(e.quality, path, null) === "estimated";
  });
}

/* Aggregated rates reuse the same marker language as the cards. */
function rateKPIHTML(ov, path, v) {
  if (v == null) return naHTML();
  if (anyEstimated(ov, path)) return '<span title="estimated from counter delta">~' + esc(fmtRate(v)) + "</span>";
  return esc(fmtRate(v));
}

function modelFieldHTML(value, formatted, qualityValue) {
  if (value == null || formatted == null) return "-";
  if (qualityValue === "estimated") {
    return '<span title="estimated from model name">~' + esc(formatted) + "</span>";
  }
  return esc(formatted);
}

/* ---- Token extraction, storage, and URL handling ---- */
function extractTokenFromSearch(search, storage) {
  let params = null;
  try { params = new URLSearchParams(search || ""); } catch (e) { params = null; }
  if (params && params.has("token")) {
    const raw = params.get("token");
    if (raw === "") {
      if (storage) {
        try { storage.removeItem(TOKEN_STORAGE_KEY); } catch (e) { /* storage unavailable */ }
      }
      return { token: "", hadParam: true, cleared: true };
    }
    if (storage) {
      try { storage.setItem(TOKEN_STORAGE_KEY, raw); } catch (e) { /* storage unavailable */ }
    }
    return { token: raw, hadParam: true, cleared: false };
  }
  let stored = "";
  if (storage) {
    try { stored = storage.getItem(TOKEN_STORAGE_KEY) || ""; } catch (e) { stored = ""; }
  }
  return { token: stored, hadParam: false, cleared: false };
}

function initToken() {
  if (typeof location === "undefined") return;
  let storage = null;
  try { storage = typeof sessionStorage !== "undefined" ? sessionStorage : null; } catch (e) { storage = null; }
  const res = extractTokenFromSearch(location.search, storage);
  TOKEN = res.token;
  if (res.hadParam) {
    try {
      const url = new URL(location.href);
      url.searchParams.delete("token");
      if (typeof history !== "undefined" && history.replaceState) {
        history.replaceState(null, "", url.toString());
      }
    } catch (e) { /* keep URL as-is on older engines */ }
  }
}

function authToken() {
  if (TOKEN) return TOKEN;
  try {
    return (typeof sessionStorage !== "undefined" && sessionStorage.getItem(TOKEN_STORAGE_KEY)) || "";
  } catch (e) {
    return "";
  }
}

function setStoredToken(raw) {
  const val = String(raw == null ? "" : raw).trim();
  TOKEN = val;
  try {
    if (typeof sessionStorage !== "undefined") {
      if (val) sessionStorage.setItem(TOKEN_STORAGE_KEY, val);
      else sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch (e) { /* storage unavailable */ }
  updateSignoutBtn();
}

function clearStoredToken() {
  setStoredToken("");
  const input = $("#token-input");
  if (input) input.value = "";
}

function updateSignoutBtn() {
  if (typeof document === "undefined") return;
  const btn = $("#signout-btn");
  if (btn) btn.hidden = !authToken();
}

function authHeaders(base) {
  const headers = Object.assign({}, base || {});
  const token = authToken();
  if (token) headers.Authorization = "Bearer " + token;
  return headers;
}

/* ---- Banner & API error handling ---- */
function showBanner(text, opts) {
  if (typeof document === "undefined") return;
  opts = opts || {};
  const b = $("#banner");
  const t = $("#banner-text");
  const form = $("#auth-form");
  if (!b) return;
  if (t) t.textContent = text || "Connection lost. Retrying.";
  else b.textContent = text || "Connection lost. Retrying.";
  b.classList.toggle("banner-crit", !!opts.crit);
  if (form) {
    form.hidden = !opts.showAuth;
    const clearBtn = $("#token-clear-btn");
    if (clearBtn) clearBtn.hidden = !authToken();
  }
  b.hidden = false;
}

function showAuthBanner() {
  const hasToken = !!authToken();
  const ver = state.health && state.health.version ? " (InfraMGT v" + state.health.version + ")" : "";
  const msg = hasToken
    ? "Authentication failed (401)" + ver + ". The stored token was rejected — enter a valid bearer token or clear it."
    : "Authentication required (401)" + ver + ". Enter a bearer token to connect.";
  showBanner(msg, { showAuth: true, crit: false });
}

function showForbiddenBanner() {
  showBanner("Access denied (403) \u2014 client IP is not in server.allowed_cidrs.", { showAuth: false, crit: true });
}

function hideBanner() {
  if (typeof document === "undefined") return;
  const b = $("#banner");
  const form = $("#auth-form");
  if (form) form.hidden = true;
  if (b) {
    b.classList.remove("banner-crit");
    b.hidden = true;
  }
}

function handleAuthBlock(status) {
  state.blockedStatus = status;
  closeStream();
  if (status === 401) {
    state.conn = "unauthorized";
    showAuthBanner();
    renderConn();
    renderHero();
    if (!state.health) fetchHealth();
  } else if (status === 403) {
    state.conn = "forbidden";
    showForbiddenBanner();
    renderConn();
    renderHero();
  }
}

async function apiGet(path, opts) {
  opts = opts || {};
  const headers = opts.noAuth
    ? { Accept: "application/json" }
    : authHeaders({ Accept: "application/json" });
  const resp = await fetch(path, { headers: headers });
  if (!resp.ok) {
    const err = new Error(resp.status === 401 ? "HTTP 401: unauthorized"
      : resp.status === 403 ? "HTTP 403: forbidden"
      : "HTTP " + resp.status);
    err.status = resp.status;
    if (!opts.skipAuthHandler && (resp.status === 401 || resp.status === 403)) {
      handleAuthBlock(resp.status);
    }
    throw err;
  }
  return await resp.json();
}

function computeHistoryEnabled(health, config) {
  const healthAllows = health ? health.history_enabled !== false : true;
  const configAllows = !(config && config.history && config.history.enabled === false);
  return healthAllows && configAllows;
}

function updateHistoryEnabled() {
  const next = computeHistoryEnabled(state.health, state.config);
  if (next !== state.historyEnabled) {
    state.historyEnabled = next;
    renderTab();
  }
}

async function fetchHealth() {
  if (state.healthBusy) return { ok: !!state.health, data: state.health };
  state.healthBusy = true;
  try {
    const data = await apiGet(HEALTH_URL, { noAuth: true, skipAuthHandler: true });
    state.health = data || null;
    renderServerVersion();
    updateHistoryEnabled();
    if (state.blockedStatus === 401) showAuthBanner();
    return { ok: true, data: data };
  } catch (e) {
    if (e && e.status === 403) {
      handleAuthBlock(403);
      return { ok: false, status: 403 };
    }
    return { ok: false, status: (e && e.status) || 0 };
  } finally {
    state.healthBusy = false;
  }
}

async function fetchConfig(force) {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  if (state.configBusy) return;
  if (!force && state.configLoaded) return;
  state.configBusy = true;
  try {
    const data = await apiGet(CONFIG_URL);
    const cfg = (data && data.config) || {};
    state.config = cfg;
    state.configLoaded = true;
    state.historyEnabled = computeHistoryEnabled(state.health, state.config);
    if (cfg.poll && Number(cfg.poll.interval_s) > 0) {
      state.pollIntervalS = Number(cfg.poll.interval_s);
    }
    renderTab();
    tickClock();
  } catch (e) {
    /* keep defaults on transient config fetch error */
  } finally {
    state.configBusy = false;
  }
}

/* ---- URL hash sync ---- */
function parseHash(hash) {
  const raw = String(hash || "").replace(/^#/, "").trim();
  if (!raw) return { tab: null, open: null };
  if (VALID_TABS.indexOf(raw) !== -1) return { tab: raw, open: null };
  try {
    const params = new URLSearchParams(raw);
    const t = params.get("tab");
    const open = params.get("open");
    return {
      tab: VALID_TABS.indexOf(t) !== -1 ? t : null,
      open: open || null,
    };
  } catch (e) {
    return { tab: null, open: null };
  }
}

function buildHash(tab, openKey) {
  const safeTab = VALID_TABS.indexOf(tab) !== -1 ? tab : "topology";
  let h = "#tab=" + encodeURIComponent(safeTab);
  if (openKey) h += "&open=" + encodeURIComponent(openKey);
  return h;
}

function syncHashFromState(openKey) {
  if (typeof location === "undefined" || typeof history === "undefined" || !history.replaceState) return;
  const next = buildHash(state.tab, openKey || null);
  if (location.hash !== next) {
    try { history.replaceState(null, "", next); } catch (e) { /* ignore */ }
  }
}

/* ---- Connection status display (shared by topbar and Topology hub) ---- */
function connDisplayState(conn, isHidden) {
  if (conn === "unauthorized") {
    return { cls: "live-warn", hubCls: "is-pending", label: "Auth required", hubLabel: "Auth required" };
  }
  if (conn === "forbidden") {
    return { cls: "live-crit", hubCls: "is-crit", label: "Access denied", hubLabel: "Access denied" };
  }
  if (isHidden) {
    return { cls: "live-idle", hubCls: "is-paused", label: "Paused", hubLabel: "Paused" };
  }
  if (conn === "live") {
    return { cls: "live-ok", hubCls: "is-live", label: "Live", hubLabel: "Live telemetry" };
  }
  if (conn === "connecting") {
    return { cls: "live-connecting", hubCls: "is-pending", label: "Connecting", hubLabel: "Connecting" };
  }
  return { cls: "live-warn", hubCls: "is-pending", label: "Reconnecting", hubLabel: "Reconnecting" };
}

/* ---- Header: status pill, live indicator, clock, server version ---- */
function renderServerVersion() {
  const el = $("#server-version");
  if (!el) return;
  const ver = state.health && state.health.version;
  if (ver) {
    el.textContent = "v" + ver + " ";
    el.hidden = false;
  } else {
    el.hidden = true;
  }
}

function renderHeader() {
  const ov = state.overview;
  const pill = $("#status-pill");
  if (ov && pill) {
    const meta = ownGet(STATUS_META, ov.status, STATUS_META.idle);
    pill.className = "pill pill-" + meta.cls;
    pill.innerHTML = '<span class="pill-dot"></span>' + esc(meta.label);
  }
}

function renderConn() {
  const el = $("#live-indicator");
  if (!el) return;
  const disp = connDisplayState(state.conn, typeof document !== "undefined" && !!document.hidden);
  el.className = "live " + disp.cls;
  el.innerHTML = '<span class="live-dot"></span>' + esc(disp.label);
  updateHubConn();
}

function updateHubConn() {
  const hub = document.querySelector(".topo-hub-status");
  if (!hub) return;
  const disp = connDisplayState(state.conn, typeof document !== "undefined" && !!document.hidden);
  hub.className = "topo-hub-status " + disp.hubCls;
  hub.innerHTML = '<span class="live-dot"></span>' + esc(disp.hubLabel);
}

function isPollerStale(generatedAtMs, pollIntervalS, nowMs) {
  if (!generatedAtMs || isNaN(generatedAtMs)) return false;
  const now = nowMs != null ? nowMs : Date.now();
  const thresholdMs = Math.max(30000, (Number(pollIntervalS) || 10) * 3 * 1000);
  return (now - generatedAtMs) > thresholdMs;
}

function tickClock() {
  const el = $("#updated-clock");
  const now = Date.now();
  const refMs = state.generatedAtMs || state.lastUpdated;
  if (el && refMs) {
    const stale = isPollerStale(state.generatedAtMs, state.pollIntervalS, now);
    const ago = relTime(refMs, now) || "-";
    el.textContent = stale ? ago + " (stale)" : ago;
    el.classList.toggle("clock-stale", stale);
    const localStr = new Date(refMs).toLocaleString();
    el.title = state.generatedAtIso
      ? (stale ? "Poller stale \u2014 snapshot generated: " : "Snapshot generated: ") + localStr + " (" + state.generatedAtIso + ")"
      : localStr;
  }
  document.querySelectorAll(".ev-time").forEach(function (n) {
    const ts = Number(n.getAttribute("data-ts"));
    if (ts) n.textContent = relTime(ts, now);
  });
  document.querySelectorAll("[data-iso]").forEach(function (n) {
    const iso = n.getAttribute("data-iso");
    const ms = iso ? Date.parse(iso) : NaN;
    if (!isNaN(ms)) n.textContent = relTime(ms, now) || iso;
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
    s.textContent = state.blockedStatus === 401
      ? "Authentication required to load telemetry."
      : state.blockedStatus === 403
        ? "Access denied by server.allowed_cidrs."
        : "Connecting to telemetry...";
    return;
  }
  t.textContent = ownGet(HERO_TITLES, ov.status, "Idle");
  s.textContent = heroSubline(ov);
}

/* ---- Tab count badges ---- */
function renderTabs() {
  const ov = state.overview;
  const counts = new Map();
  const titles = new Map();
  if (ov && ov.summary) {
    counts.set("endpoints", String(ov.summary.endpoints.total));
    counts.set("nodes", String(ov.summary.nodes.total));
    const loaded = ov.summary.models.loaded;
    const avail = ov.summary.models.available;
    counts.set("models", avail > 0 ? (loaded + "/" + avail) : "0");
    titles.set("models", loaded + " loaded / " + avail + " available");
  }
  document.querySelectorAll(".tab").forEach(function (b) {
    const badge = b.querySelector(".tab-count");
    if (!badge) return;
    const tab = b.getAttribute("data-tab");
    if (!counts.has(tab)) {
      badge.hidden = true;
      badge.textContent = "";
      badge.removeAttribute("title");
    } else {
      badge.hidden = false;
      badge.textContent = counts.get(tab);
      if (titles.has(tab)) badge.title = titles.get(tab);
      else badge.removeAttribute("title");
    }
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

/* ---- Sparklines, history specs, and history cache ---- */
function metricFmt(metric, v) {
  if (v == null || isNaN(v)) return null;
  const m = String(metric || "");
  if (/_bytes$/.test(m)) return fmtBytes(v);
  if (/_pct$/.test(m) || /(?:^|\.)kv_cache_usage$/.test(m)) return fmtPct(v);
  if (/_c$/.test(m)) return fmtTemp(v);
  if (/_w$/.test(m)) return fmtWatt(v);
  if (/per_sec$/.test(m)) return fmtRate(v);
  if (m === "uptime_s") return fmtDuration(v);
  return fmtCompact(v);
}

function historyKey(target, metric, windowS) {
  const win = windowS != null ? windowS : state.historyWindowS;
  return target + "|" + metric + "|" + win;
}

/* Single source of truth for which history metrics to chart and poll for a
   given node or endpoint, gated on platform/engine capabilities & values. */
function historySpecsFor(kind, item, gpuIndex) {
  if (!item) return [];
  if (kind === "node" || kind === "nodes") {
    const specs = [
      ["cpu.usage_pct", "CPU usage"],
      ["memory.usage_pct", "Memory usage"],
    ];
    const gpus = item.gpus || [];
    if (gpus.length > 0) {
      const idx = Math.max(0, Math.min(gpus.length - 1, Number(gpuIndex) || 0));
      const g = gpus[idx] || {};
      const prefix = gpus.length > 1 ? ("GPU " + idx + " ") : "GPU ";
      const isApple = String(g.vendor || "").toLowerCase() === "apple";
      if (g.utilization_pct != null) {
        specs.push(["gpus." + idx + ".utilization_pct", prefix + "utilization"]);
      }
      if (g.temperature_c != null) {
        specs.push(["gpus." + idx + ".temperature_c", prefix + "temperature"]);
      }
      if (g.memory_used_bytes != null && (isApple || g.temperature_c == null || g.utilization_pct == null)) {
        specs.push(["gpus." + idx + ".memory_used_bytes", prefix + "VRAM used"]);
      }
      if (isApple && g.utilization_pct == null && g.memory_used_bytes == null) {
        specs.push(["gpus." + idx + ".utilization_pct", prefix + "utilization"]);
        specs.push(["gpus." + idx + ".memory_used_bytes", prefix + "VRAM used"]);
      }
    }
    return specs;
  }

  // Endpoint charts gated on capabilities and observed numeric metrics.
  const caps = new Set(item.capabilities || []);
  const req = item.requests || {};
  const tok = item.tokens || {};
  const met = item.metrics || {};
  const specs = [];
  if (req.active != null || caps.has("requests")) {
    specs.push(["requests.active", "Requests active"]);
  }
  if (tok.generation_per_sec != null || tok.total_generation != null || caps.has("tokens")) {
    specs.push(["tokens.generation_per_sec", "Generation tok/s"]);
  }
  if (met.kv_cache_usage != null || caps.has("metrics.kv_cache")) {
    specs.push(["metrics.kv_cache_usage", "KV cache usage"]);
  }
  if (met.gpu_memory_used_bytes != null && specs.length < 3) {
    specs.push(["metrics.gpu_memory_used_bytes", "GPU memory used"]);
  }
  return specs;
}

function sparkSVG(pts, ariaLabel) {
  if (!Array.isArray(pts) || pts.length < 2) return "";
  const valid = pts.filter(function (p) { return p && p.v != null && !isNaN(p.v); });
  if (valid.length < 2) return "";
  const w = 240, h = 48, pad = 3;
  const vals = valid.map(function (p) { return p.v; });
  const min = Math.min.apply(null, vals), max = Math.max.apply(null, vals);
  const range = max - min;
  const t0 = valid[0].ts, t1 = valid[valid.length - 1].ts;
  const sameTs = (t1 === t0 || isNaN(t0) || isNaN(t1));
  const span = t1 - t0;
  const px = sameTs
    ? function (_, idx) { return pad + (idx / (valid.length - 1)) * (w - 2 * pad); }
    : function (ts) { return pad + ((ts - t0) / span) * (w - 2 * pad); };
  const py = range === 0
    ? function () { return h / 2; }
    : function (v) { return h - pad - ((v - min) / range) * (h - 2 * pad); };
  const line = valid.map(function (p, idx) {
    return px(p.ts, idx).toFixed(1) + "," + py(p.v).toFixed(1);
  }).join(" ");
  const area = pad + "," + (h - pad) + " " + line + " " + (w - pad) + "," + (h - pad);
  const label = ariaLabel || "Metric history sparkline";
  return '<svg class="spark" viewBox="0 0 ' + w + " " + h +
    '" preserveAspectRatio="none" role="img" aria-label="' + esc(label) + '">' +
    '<polygon class="spark-area" points="' + area + '"></polygon>' +
    '<polyline class="spark-line" points="' + line + '"></polyline></svg>';
}

function chartBlock(target, metric, label) {
  if (!state.historyEnabled) {
    return '<div class="spark-block"><span class="spark-label">' + esc(label) +
      '</span><div class="muted">History disabled.</div></div>';
  }
  const key = historyKey(target, metric, state.historyWindowS);
  const entry = state.histories.get(key);
  let body;
  let badges = "";
  if (!entry) {
    body = '<div class="spark-loading" role="status" aria-label="Loading history"></div>';
  } else if (entry.error) {
    body = '<div class="muted">History unavailable.</div>';
  } else {
    const pts = (entry.points || []).filter(function (p) { return p && p.v != null && !isNaN(p.v); });
    if (pts.length < 2) {
      body = '<div class="muted">No history yet.</div>';
    } else {
      const vals = pts.map(function (p) { return p.v; });
      const minV = Math.min.apply(null, vals);
      const maxV = Math.max.apply(null, vals);
      const nowPt = pts[pts.length - 1];
      const hasEst = pts.some(function (p) { return p.q === "estimated"; });
      const nowEst = nowPt.q === "estimated";
      const f = function (v) { return metricFmt(metric, v) || "-"; };
      const minS = f(minV), maxS = f(maxV), nowS = (nowEst ? "~" : "") + f(nowPt.v);
      const aria = label + " history: min " + minS + ", max " + maxS + ", current " + nowS +
        (hasEst ? " (includes estimated values)" : "");
      if (hasEst) {
        badges += '<span class="prov prov-estimated" title="includes estimated history points">~est</span>';
      }
      if (entry.stale) {
        badges += '<span class="spark-stale" title="Last refresh failed; showing cached history">stale</span>';
      }
      body = sparkSVG(pts, aria) +
        '<div class="spark-stats">min ' + esc(minS) +
        " \u00B7 max " + esc(maxS) +
        " \u00B7 now " + esc(nowS) + "</div>";
    }
  }
  return '<div class="spark-block"><div class="spark-head"><span class="spark-label">' +
    esc(label) + "</span>" + (badges ? "<span>" + badges + "</span>" : "") + "</div>" + body + "</div>";
}

function windowSelectorHTML() {
  return '<div class="win-group" role="group" aria-label="History time window">' +
    HISTORY_WINDOWS.map(function (w) {
      const active = state.historyWindowS === w.seconds;
      return '<button type="button" class="win-btn' + (active ? " active" : "") +
        '" data-history-window="' + w.seconds + '" aria-pressed="' + String(active) + '">' +
        esc(w.label) + "</button>";
    }).join("") + "</div>";
}

function gpuSelectorHTML(node) {
  const gpus = (node && node.gpus) || [];
  if (gpus.length <= 1) return "";
  const selected = getNodeGpuIndex(node);
  return '<select class="gpu-select" data-node-gpu-select="' + esc(node.id) + '" aria-label="Select GPU to chart">' +
    gpus.map(function (g, i) {
      const name = g.name ? ("GPU " + i + ": " + g.name) : ("GPU " + i);
      return '<option value="' + i + '"' + (i === selected ? " selected" : "") + ">" + esc(name) + "</option>";
    }).join("") + "</select>";
}

function chartsSectionHTML(target, specs, nodeForGpuSelect) {
  if (!state.historyEnabled) {
    return '<div class="detail-section"><h3 class="sec-label">History</h3>' +
      '<div class="muted history-disabled">History disabled in server configuration.</div></div>';
  }
  if (!specs.length) {
    return '<div class="detail-section"><h3 class="sec-label">History</h3>' +
      '<div class="muted history-disabled">No time-series metrics reported by this engine.</div></div>';
  }
  const controls = gpuSelectorHTML(nodeForGpuSelect) + windowSelectorHTML();
  return '<div class="detail-section">' +
    '<div class="charts-bar"><h3 class="sec-label">History</h3><div class="charts-controls">' + controls + "</div></div>" +
    '<div class="charts">' + specs.map(function (s) {
      return chartBlock(target, s[0], s[1]);
    }).join("") + "</div></div>";
}

function ensureHistory(target, metric, force) {
  if (!state.historyEnabled) return;
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  const win = state.historyWindowS;
  const key = historyKey(target, metric, win);
  const entry = state.histories.get(key);
  const staleMs = entry && entry.error ? 2 * HISTORY_STALE_MS : HISTORY_STALE_MS;
  if (!force && entry && Date.now() - entry.fetchedAt < staleMs) return;
  if (state.historyBusy.has(key)) return;
  state.historyBusy.add(key);
  fetchHistory(target, metric, win);
}

async function fetchHistory(target, metric, windowS) {
  const win = windowS != null ? windowS : state.historyWindowS;
  const key = historyKey(target, metric, win);
  try {
    const data = await apiGet("/api/v1/history?target=" + encodeURIComponent(target) +
      "&metric=" + encodeURIComponent(metric) + "&window=" + encodeURIComponent(String(win)));
    state.histories.set(key, { points: data.points || [], fetchedAt: Date.now(), error: false, stale: false });
  } catch (e) {
    const prev = state.histories.get(key);
    if (prev && !prev.error && prev.points && prev.points.length) {
      state.histories.set(key, {
        points: prev.points,
        fetchedAt: Date.now(),
        error: false,
        stale: true,
      });
    } else {
      state.histories.set(key, { points: [], fetchedAt: Date.now(), error: true, stale: false });
    }
  } finally {
    state.historyBusy.delete(key);
  }
  renderTab();
}

/* ---- Card fragments ---- */
function barHTML(pct, extraCls) {
  const valid = pct != null && !isNaN(pct);
  const w = valid ? Math.max(0, Math.min(100, pct)) : 0;
  let cls = extraCls ? ("bar " + extraCls) : "bar";
  if (valid) {
    if (pct >= 90) cls += " bar-crit";
    else if (pct >= 75) cls += " bar-warn";
  }
  return '<span class="' + cls + '" data-w="' + w.toFixed(1) + '"><span class="bar-fill"></span></span>';
}

function miniBar(pct) { return barHTML(pct, ""); }

function applyBars(root) {
  root.querySelectorAll(".bar").forEach(function (bar) {
    bar.style.setProperty("--w", (Number(bar.getAttribute("data-w")) || 0).toFixed(1) + "%");
  });
}

function stat(k, vHTML, titleVal) {
  const tAttr = titleVal ? ' title="' + esc(titleVal) + '"' : "";
  return '<div class="stat"><span class="stat-k">' + esc(k) + '</span><span class="stat-v mono"' +
    tAttr + ">" + vHTML + "</span></div>";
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

function knownNodeIdSet() {
  const set = new Set();
  (((state.overview || {}).nodes) || []).forEach(function (n) { set.add(n.id); });
  return set;
}

function knownEndpointIdSet() {
  const set = new Set();
  (((state.overview || {}).endpoints) || []).forEach(function (e) { set.add(e.id); });
  return set;
}

/* ---- Endpoint cards ---- */
function epBindingsHTML(e, nodeIds) {
  const nodes = e.nodes || [];
  if (!nodes.length) return '<span class="tag tag-muted">unbound / distributed</span>';
  return nodes.map(function (n) {
    if (nodeIds && nodeIds.has(n)) {
      return '<button type="button" class="chip" data-goto-node="' + esc(n) +
        '" title="Go to node ' + esc(n) + '">' + esc(n) + "</button>";
    }
    return '<span class="chip chip-static chip-unknown" title="Node not configured in nodes[]">' + esc(n) + "</span>";
  }).join("");
}

function epSummaryHTML(e) {
  const q = e.quality || {};
  const req = e.requests || {};
  const tok = e.tokens || {};
  const met = e.metrics || {};
  const loaded = (e.models_loaded || []).length;
  const avail = e.models_available_count;
  const tokHTML = provHTML("tokens.generation_per_sec", tok.generation_per_sec, fmtRate(tok.generation_per_sec), q, "~");
  const kvHTML = provHTML("metrics.kv_cache_usage", met.kv_cache_usage, fmtPct(met.kv_cache_usage), q, "~");
  const gpuHTML = provHTML("metrics.gpu_memory_used_bytes", met.gpu_memory_used_bytes, fmtBytes(met.gpu_memory_used_bytes), q, "~");
  let html = '<div class="sum-head">' +
    '<span class="dot ' + (e.reachable ? "dot-ok" : "dot-crit") + '"></span>' +
    '<span class="sum-name" title="' + esc(e.name || e.id) + '">' + esc(e.name || e.id) + "</span>" +
    engineBadge(e) + CHEVRON_SVG + "</div>";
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
  const q = e.quality || {};
  const quantQ = ownGet(q, "models.quantization", null);
  const ctxQ = ownGet(q, "models.context_length", null);
  return '<div class="table-wrap"><table class="table"><thead><tr><th>Model</th><th>Quant</th><th>Ctx</th><th>Size</th><th>State</th></tr></thead><tbody>' +
    rows.map(function (m) {
      return "<tr>" +
        '<td class="mono" title="' + esc(m.id) + '">' + esc(m.id) + "</td>" +
        "<td>" + modelFieldHTML(m.quantization, m.quantization, quantQ) + "</td>" +
        '<td class="mono">' + modelFieldHTML(m.context_length, fmtCompact(m.context_length), ctxQ) + "</td>" +
        '<td class="mono">' + esc(fmtBytes(m.size_bytes) || "-") + "</td>" +
        "<td>" + esc(m.state || "-") + "</td></tr>";
    }).join("") + "</tbody></table></div>";
}

function availableModelsHTML(e) {
  const id = e.id;
  if (!state.endpointDetails.has(id)) return '<div class="muted">Loading available models...</div>';
  const det = state.endpointDetails.get(id);
  if (!det) return '<div class="muted">Endpoint details unavailable.</div>';
  const avail = det.models_available || [];
  const q = det.quality || e.quality || {};
  const quantPrefix = ownGet(q, "models.quantization", null) === "estimated" ? "~" : "";
  const ctxPrefix = ownGet(q, "models.context_length", null) === "estimated" ? "~" : "";
  let note = "";
  if (state.endpointDetailStale.has(id)) {
    note = '<div class="stale-note">Showing cached model list (last refresh failed).</div>';
  }
  if (!avail.length) return note + '<div class="muted">None reported.</div>';
  return note + '<div class="chip-wrap">' + avail.map(function (m) {
    const title = [m.id,
      m.quantization ? "quant " + quantPrefix + m.quantization : null,
      m.context_length ? "ctx " + ctxPrefix + fmtCompact(m.context_length) : null,
      m.size_bytes ? fmtBytes(m.size_bytes) : null].filter(Boolean).join(" \u00B7 ");
    return '<span class="chip chip-static" title="' + esc(title) + '">' + esc(m.id) + "</span>";
  }).join("") + "</div>";
}

function epDetailHTML(e) {
  const q = e.quality || {};
  const req = e.requests || {};
  const tok = e.tokens || {};
  const met = e.metrics || {};
  let html = "";
  const specs = historySpecsFor("endpoint", e);
  html += chartsSectionHTML("endpoint:" + e.id, specs, null);
  html += section("Loaded models", loadedModelsTable(e));
  html += section("Available models", availableModelsHTML(e));
  html += section("Requests", counterGrid([
    provCell("Active", "requests.active", req.active, fmtInt, q),
    provCell("Queued", "requests.queued", req.queued, fmtInt, q),
    provCell("Max concurrency", "requests.max_concurrency", req.max_concurrency, fmtInt, q),
    provCell("Completed", "requests.total_completed", req.total_completed, fmtInt, q),
    provCell("Failed", "requests.failed", req.failed, fmtInt, q),
  ]));
  html += section("Tokens", counterGrid([
    provCell("Prompt rate", "tokens.prompt_per_sec", tok.prompt_per_sec, fmtRate, q),
    provCell("Generation rate", "tokens.generation_per_sec", tok.generation_per_sec, fmtRate, q),
    provCell("Prompt total", "tokens.total_prompt", tok.total_prompt, fmtCompact, q),
    provCell("Generation total", "tokens.total_generation", tok.total_generation, fmtCompact, q),
  ]));
  html += section("Metrics", counterGrid([
    provCell("GPU memory used", "metrics.gpu_memory_used_bytes", met.gpu_memory_used_bytes, fmtBytes, q),
    provCell("GPU utilization", "metrics.gpu_utilization_pct", met.gpu_utilization_pct, fmtPct, q),
    provCell("Memory used", "metrics.memory_used_bytes", met.memory_used_bytes, fmtBytes, q),
    provCell("KV cache", "metrics.kv_cache_usage", met.kv_cache_usage, fmtPct, q),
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
  if (e.base_url) foot.push('<span class="mono">' + esc(scrubUrl(e.base_url)) + "</span>");
  foot.push('latency <span class="mono" data-live-field="latency_ms">' +
    (e.latency_ms == null ? naHTML() : esc(Math.round(e.latency_ms) + " ms")) + "</span>");
  foot.push("last seen " + fmtTimestampHTML(e.last_seen, "last_seen"));
  html += '<div class="muted detail-foot">' + foot.join(" \u00B7 ") + "</div>";
  return html;
}

/* ---- Node cards ---- */
function osLine(n) {
  const os = n.os || {};
  return [n.hostname, [os.name, os.version].filter(Boolean).join(" ")].filter(Boolean).join(" \u00B7 ");
}

function gpuSummaryLine(gpus) {
  gpus = gpus || [];
  if (!gpus.length) return "No GPUs";
  const temps = gpus.map(function (g) { return g.temperature_c; }).filter(function (v) { return v != null && !isNaN(v); });
  const utils = gpus.map(function (g) { return g.utilization_pct; }).filter(function (v) { return v != null && !isNaN(v); });
  const hot = temps.length ? Math.max.apply(null, temps) : null;
  const peakUtil = utils.length ? Math.max.apply(null, utils) : null;
  if (gpus.length === 1) {
    const g = gpus[0] || {};
    const parts = [g.name || "1 GPU"];
    if (hot != null) parts.push(Math.round(hot) + "\u00B0C");
    if (peakUtil != null) parts.push(fmtPct(peakUtil) + " util");
    else if (hot == null && g.memory_used_bytes != null) parts.push(fmtBytes(g.memory_used_bytes) + " VRAM");
    return parts.join(" \u00B7 ");
  }
  const parts = [plural(gpus.length, "GPU")];
  if (hot != null) parts.push(Math.round(hot) + "\u00B0C hottest");
  if (peakUtil != null) parts.push(fmtPct(peakUtil) + " max util");
  if (hot == null && peakUtil == null) {
    const named = gpus.find(function (g) { return g && g.name; });
    if (named) parts.push(named.name);
  }
  return parts.join(" \u00B7 ");
}

function getNodeGpuIndex(n) {
  const gpus = (n && n.gpus) || [];
  if (!gpus.length) return 0;
  const saved = state.nodeGpuIndex.get(n.id) || 0;
  return Math.max(0, Math.min(gpus.length - 1, saved));
}

function nodeSummaryHTML(n) {
  const q = n.quality || {};
  const cpu = n.cpu || {};
  const mem = n.memory || {};
  const gpuLine = gpuSummaryLine(n.gpus);
  const lat = n.latency_ms == null ? naHTML() : esc(Math.round(n.latency_ms) + " ms");
  const os = osLine(n) || "host unknown";
  let html = '<div class="sum-head">' +
    '<span class="dot ' + (n.online ? "dot-ok" : "dot-crit") + '"></span>' +
    '<span class="sum-name" title="' + esc(n.name || n.id) + '">' + esc(n.name || n.id) + "</span>" +
    (n.role ? '<span class="tag">' + esc(n.role) + "</span>" : "") + CHEVRON_SVG + "</div>";
  html += '<div class="sum-line" title="' + esc(os) + '">' + esc(os) +
    ' \u00B7 <span class="mono" data-live-field="latency_ms">' + lat + "</span></div>";
  if (!n.online && n.error) {
    html += '<div class="err-line" title="' + esc(n.error) + '">Offline: ' + esc(n.error) + "</div>";
  }
  html += '<div class="metrics-row">' +
    '<span class="m"><span class="m-k">cpu</span><span class="m-v">' +
      provHTML("cpu.usage_pct", cpu.usage_pct, fmtPct(cpu.usage_pct), q, "~") + "</span>" + miniBar(cpu.usage_pct) + "</span>" +
    '<span class="m"><span class="m-k">mem</span><span class="m-v">' +
      provHTML("memory.usage_pct", mem.usage_pct, fmtPct(mem.usage_pct), q, "~") + "</span>" + miniBar(mem.usage_pct) + "</span>" +
    '<span class="m"><span class="m-k">gpus</span><span class="m-v" title="' + esc(gpuLine) + '">' + esc(gpuLine) + "</span></span>" +
    "</div>";
  return html;
}

function gpuTableHTML(n) {
  const q = n.quality || {};
  const gpus = n.gpus || [];
  if (!gpus.length) return '<div class="muted">No GPUs reported.</div>';
  return '<div class="table-wrap"><table class="table"><thead><tr><th>GPU</th><th>VRAM</th><th>Util</th><th>Temp</th><th>Power</th><th>Fan</th></tr></thead><tbody>' +
    gpus.map(function (g, i) {
      const base = "gpus." + i + ".";
      const vramPct = (g.memory_used_bytes != null && g.memory_total_bytes)
        ? (g.memory_used_bytes / g.memory_total_bytes) * 100 : null;
      const label = g.name || ("GPU " + (g.index != null ? g.index : i));
      return "<tr>" +
        '<td class="mono" title="' + esc(label) + '">' + esc(label) + vendorBadge(g.vendor) + "</td>" +
        '<td class="mono">' +
          provHTML(base + "memory_used_bytes", g.memory_used_bytes, fmtBytes(g.memory_used_bytes), q, "~") + " / " +
          provHTML(base + "memory_total_bytes", g.memory_total_bytes, fmtBytes(g.memory_total_bytes), q, "~") +
          " " + miniBar(vramPct) + "</td>" +
        '<td class="mono">' + provHTML(base + "utilization_pct", g.utilization_pct, fmtPct(g.utilization_pct), q, "~") + "</td>" +
        '<td class="mono">' + provHTML(base + "temperature_c", g.temperature_c, fmtTemp(g.temperature_c), q, "~") + "</td>" +
        '<td class="mono">' +
          provHTML(base + "power_w", g.power_w, fmtWatt(g.power_w), q, "~") + " / " +
          provHTML(base + "power_limit_w", g.power_limit_w, fmtWatt(g.power_limit_w), q, "~") + "</td>" +
        '<td class="mono">' + provHTML(base + "fan_pct", g.fan_pct, fmtPct(g.fan_pct), q, "~") + "</td>" +
        "</tr>";
    }).join("") + "</tbody></table></div>";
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
        provHTML("disks." + i + ".used_bytes", d.used_bytes, fmtBytes(d.used_bytes), q, "~") + " / " +
        provHTML("disks." + i + ".total_bytes", d.total_bytes, fmtBytes(d.total_bytes), q, "~") +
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
  const cpu = n.cpu || {};
  const mem = n.memory || {};
  let html = "";
  const gpuIdx = getNodeGpuIndex(n);
  const specs = historySpecsFor("node", n, gpuIdx);
  html += chartsSectionHTML("node:" + n.id, specs, n);

  html += section("CPU", counterGrid([
    stat("Model", cpu.model == null ? naHTML() : esc(cpu.model), cpu.model || ""),
    stat("Cores", provHTML("cpu.cores", cpu.cores, fmtInt(cpu.cores), q, "~")),
    stat("Usage", provHTML("cpu.usage_pct", cpu.usage_pct, fmtPct(cpu.usage_pct), q, "~")),
    stat("Load 1m", provHTML("cpu.load_1m", cpu.load_1m, fmtCompact(cpu.load_1m), q, "~")),
  ]));

  const memBar = barHTML(mem.usage_pct, "bar-lg");
  html += section("Memory", memBar + '<div class="legend">' +
    provHTML("memory.used_bytes", mem.used_bytes, fmtBytes(mem.used_bytes), q, "~") + " used of " +
    provHTML("memory.total_bytes", mem.total_bytes, fmtBytes(mem.total_bytes), q, "~") + " \u00B7 " +
    provHTML("memory.available_bytes", mem.available_bytes, fmtBytes(mem.available_bytes), q, "~") +
    " available</div>");

  html += section("GPUs", gpuTableHTML(n));
  const disks = disksHTML(n);
  if (disks) html += disks;

  html += section("System", counterGrid([
    stat("Uptime", '<span data-live-field="uptime_s">' +
      provHTML("uptime_s", n.uptime_s, fmtDuration(n.uptime_s), q, "~") + "</span>"),
    stat("Last seen", fmtTimestampHTML(n.last_seen, "last_seen")),
    stat("Collected", fmtTimestampHTML(n.collected_at, "collected_at")),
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
  const foot = [];
  if (n.url) foot.push('<span class="mono">' + esc(scrubUrl(n.url)) + "</span>");
  foot.push('latency <span class="mono" data-live-field="latency_ms">' +
    (n.latency_ms == null ? naHTML() : esc(Math.round(n.latency_ms) + " ms")) + "</span>");
  html += '<div class="muted detail-foot">' + foot.join(" \u00B7 ") + "</div>";
  return html;
}

/* ---- Volatile stripping, live field patching & keyed card sync ---- */
function stripVolatile(item) {
  if (!item || typeof item !== "object") return JSON.stringify(item == null ? null : item);
  const copy = {};
  Object.keys(item).forEach(function (k) {
    if (!VOLATILE_KEYS.has(k)) copy[k] = item[k];
  });
  return JSON.stringify(copy);
}

function patchLiveFields(root, item) {
  if (!root || !item) return;
  const q = item.quality || {};
  root.querySelectorAll("[data-live-field]").forEach(function (el) {
    const field = el.getAttribute("data-live-field");
    if (field === "latency_ms") {
      el.innerHTML = item.latency_ms == null ? naHTML() : esc(Math.round(item.latency_ms) + " ms");
    } else if (field === "uptime_s") {
      el.innerHTML = provHTML("uptime_s", item.uptime_s, fmtDuration(item.uptime_s), q, "~");
    } else if (field === "last_seen" || field === "collected_at") {
      const iso = item[field];
      if (!iso) {
        el.removeAttribute("data-iso");
        el.removeAttribute("title");
        el.innerHTML = naHTML();
      } else {
        const s = String(iso);
        const ms = Date.parse(s);
        el.title = s;
        if (!isNaN(ms)) {
          el.setAttribute("data-iso", s);
          el.textContent = relTime(ms) || s;
        } else {
          el.removeAttribute("data-iso");
          el.textContent = s;
        }
      }
    }
  });
}

function cssEscape(v) { return (typeof CSS !== "undefined" && CSS.escape) ? CSS.escape(v) : String(v).replace(/["\\]/g, "\\$&"); }

function ensureCard(grid, key) {
  let card = grid.querySelector('.card[data-key="' + cssEscape(key) + '"]');
  if (!card) {
    const bodyId = safeDomId("card-body", key);
    card = document.createElement("article");
    card.className = "card";
    card.setAttribute("data-key", key);
    card.innerHTML = '<div class="card-head">' +
      '<button type="button" class="card-toggle" aria-expanded="false" aria-controls="' + esc(bodyId) + '">' +
      '<span class="card-summary"></span></button>' +
      '<div class="card-bindings" hidden></div></div>' +
      '<div class="card-body" id="' + esc(bodyId) + '" hidden></div>';
    grid.appendChild(card);
  }
  return card;
}

/* Fold length, fetch timestamp, error/stale flags, and last point (ts, v, q)
   so sparklines keep updating even once the 1h bucket window reaches steady length. */
function historySig(target, specs, historiesMap, windowS) {
  const map = historiesMap || state.histories;
  const win = windowS != null ? windowS : state.historyWindowS;
  return (specs || []).map(function (spec) {
    const m = Array.isArray(spec) ? spec[0] : spec;
    const e = map.get(historyKey(target, m, win));
    if (!e) return "-";
    const pts = e.points || [];
    const last = pts.length ? pts[pts.length - 1] : null;
    return [
      pts.length,
      e.fetchedAt || 0,
      e.error ? "e" : "",
      e.stale ? "s" : "",
      last ? (last.ts + ":" + last.v + ":" + (last.q || "")) : "",
    ].join("/");
  }).join(",");
}

function cardKey(kind, id) {
  return (kind === "endpoints" ? "endpoint:" : "node:") + id;
}

function updateCard(card, kind, item, nodeIds) {
  const key = cardKey(kind, item.id);
  const expanded = state.expanded.has(key);
  const toggle = card.querySelector(".card-toggle");
  const summary = card.querySelector(".card-summary");
  const bindings = card.querySelector(".card-bindings");
  const baseSig = stripVolatile(item);

  card.classList.toggle("st-ok", kind === "endpoints" ? !!item.reachable : !!item.online);
  card.classList.toggle("st-crit", kind === "endpoints" ? !item.reachable : !item.online);

  let sumSig = baseSig;
  if (kind === "endpoints") {
    const bindKey = (item.nodes || []).map(function (nid) {
      return nid + ":" + (nodeIds && nodeIds.has(nid) ? "1" : "0");
    }).join(",");
    sumSig += "|b:" + bindKey;
  }

  if (card._sumSig !== sumSig) {
    card._sumSig = sumSig;
    summary.innerHTML = kind === "endpoints" ? epSummaryHTML(item) : nodeSummaryHTML(item);
    applyBars(summary);
    if (kind === "endpoints") {
      bindings.hidden = false;
      bindings.innerHTML = epBindingsHTML(item, nodeIds);
    } else {
      bindings.hidden = true;
      bindings.innerHTML = "";
    }
  } else {
    patchLiveFields(summary, item);
  }

  if (toggle.getAttribute("aria-expanded") !== String(expanded)) {
    toggle.setAttribute("aria-expanded", String(expanded));
  }

  const body = card.querySelector(".card-body");
  if (!expanded) {
    body.hidden = true;
    body.innerHTML = "";
    card._detailSig = null;
    return;
  }

  body.hidden = false;
  let dSig = baseSig + "|he:" + (state.historyEnabled ? "1" : "0") + "|hw:" + state.historyWindowS;
  if (kind === "endpoints") {
    if (state.endpointDetails.has(item.id)) {
      dSig += "|det:" + stripVolatile(state.endpointDetails.get(item.id) || null) +
        (state.endpointDetailStale.has(item.id) ? "|s" : "");
    }
    const specs = historySpecsFor("endpoint", item);
    dSig += "|h:" + historySig("endpoint:" + item.id, specs);
  } else {
    const gpuIdx = getNodeGpuIndex(item);
    const specs = historySpecsFor("node", item, gpuIdx);
    const boundEps = (((state.overview || {}).endpoints) || [])
      .filter(function (e) { return (e.nodes || []).indexOf(item.id) !== -1; })
      .map(function (e) { return e.id + ":" + (e.name || ""); })
      .join(",");
    dSig += "|g:" + gpuIdx + "|ep:" + boundEps + "|h:" + historySig("node:" + item.id, specs);
  }

  if (card._detailSig !== dSig) {
    card._detailSig = dSig;
    body.innerHTML = kind === "endpoints" ? epDetailHTML(item) : nodeDetailHTML(item);
    applyBars(body);
  } else {
    patchLiveFields(body, item);
  }
}

function syncCards(grid, items, kind) {
  const seen = new Set();
  const nodeIds = kind === "endpoints" ? knownNodeIdSet() : null;
  for (const item of items) {
    const key = cardKey(kind, item.id);
    seen.add(key);
    updateCard(ensureCard(grid, key), kind, item, nodeIds);
  }
  Array.from(grid.children).forEach(function (child) {
    if (!child.classList.contains("card") || !seen.has(child.getAttribute("data-key"))) child.remove();
  });
}

/* ---- List filtering (Endpoints & Nodes tabs) ---- */
function filterItems(kind, items, filter) {
  const q = String((filter && filter.query) || "").trim().toLowerCase();
  const st = (filter && filter.status) || "all";
  return (items || []).filter(function (item) {
    if (kind === "endpoints") {
      if (st === "ok" && !item.reachable) return false;
      if (st === "crit" && item.reachable) return false;
      if (!q) return true;
      const hay = [item.id, item.name, item.engine, item.detected_engine]
        .concat(item.nodes || [])
        .join(" ").toLowerCase();
      return hay.indexOf(q) !== -1;
    }
    if (st === "ok" && !item.online) return false;
    if (st === "crit" && item.online) return false;
    if (!q) return true;
    const gpuNames = (item.gpus || []).map(function (g) { return g && g.name; });
    const hay = [item.id, item.name, item.hostname, item.role, item.os && item.os.name]
      .concat(gpuNames)
      .join(" ").toLowerCase();
    return hay.indexOf(q) !== -1;
  });
}

function renderListToolbar(kind, totalCount, shownCount) {
  const bar = $("#list-toolbar");
  if (!bar) return;
  if (kind !== "endpoints" && kind !== "nodes") {
    bar.hidden = true;
    return;
  }
  bar.hidden = totalCount === 0;
  const f = state.filters[kind];
  const search = $("#list-search");
  if (search) {
    const ph = kind === "endpoints" ? "Filter endpoints by name, engine, node..." : "Filter nodes by name, host, role, GPU...";
    if (search.placeholder !== ph) search.placeholder = ph;
    if (search.value !== f.query) search.value = f.query;
  }
  const group = $("#list-status-filters");
  if (group) {
    const opts = kind === "endpoints"
      ? [["all", "All"], ["ok", "Reachable"], ["crit", "Unreachable"]]
      : [["all", "All"], ["ok", "Online"], ["crit", "Offline"]];
    const sig = kind + ":" + f.status;
    if (group._sig !== sig) {
      group._sig = sig;
      group.innerHTML = opts.map(function (o) {
        const active = f.status === o[0];
        return '<button type="button" class="filter-btn' + (active ? " active" : "") +
          '" data-filter-status="' + o[0] + '" aria-pressed="' + String(active) + '">' +
          esc(o[1]) + "</button>";
      }).join("");
    }
  }
  const countEl = $("#list-filter-count");
  if (countEl) {
    if (shownCount < totalCount) {
      countEl.hidden = false;
      countEl.textContent = "Showing " + shownCount + " of " + totalCount;
    } else {
      countEl.hidden = true;
      countEl.textContent = "";
    }
  }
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
  const disp = connDisplayState(state.conn, typeof document !== "undefined" && !!document.hidden);
  return '<div class="topo-core">' +
    '<span class="logo-mark logo-mark-lg" aria-hidden="true">' + LOGO_SVG + "</span>" +
    '<span class="topo-core-name">InfraMGT Hub</span>' +
    '<span class="topo-hub-status ' + disp.hubCls + '"><span class="live-dot"></span>' + esc(disp.hubLabel) + "</span>" +
    '<span class="topo-core-counts mono">' + esc(nodes.online + "/" + nodes.total + " nodes \u00B7 " + eps.healthy + "/" + eps.total + " endpoints") + "</span>" +
    "</div>";
}

function topoNodeItem(n) {
  const q = n.quality || {};
  const cpu = n.cpu || {}, mem = n.memory || {};
  const gpuLine = gpuSummaryLine(n.gpus);
  const subLine = n.online ? (osLine(n) || "host unknown") : (n.error || "offline");
  return '<button type="button" class="topo-item topo-node ' + (n.online ? "is-ok" : "is-crit") +
    '" data-goto-node="' + esc(n.id) + '" data-topo-node="' + esc(n.id) +
    '" title="Open node ' + esc(n.name || n.id) + '">' +
    '<span class="topo-item-top">' +
      '<span class="dot ' + (n.online ? "dot-ok" : "dot-crit") + '"></span>' +
      '<span class="topo-item-name">' + esc(n.name || n.id) + "</span>" +
      (n.role ? '<span class="tag">' + esc(n.role) + "</span>" : "") +
      '<span class="topo-state ' + (n.online ? "st-ok" : "st-crit") + '">' + (n.online ? "Online" : "Offline") + "</span>" +
    "</span>" +
    '<span class="topo-item-sub" title="' + esc(subLine) + '">' + esc(subLine) + "</span>" +
    '<span class="topo-metrics">' +
      '<span class="tm"><span class="m-k">cpu</span><span class="m-v">' +
        provHTML("cpu.usage_pct", cpu.usage_pct, fmtPct(cpu.usage_pct), q, "~") + "</span>" + miniBar(cpu.usage_pct) + "</span>" +
      '<span class="tm"><span class="m-k">mem</span><span class="m-v">' +
        provHTML("memory.usage_pct", mem.usage_pct, fmtPct(mem.usage_pct), q, "~") + "</span>" + miniBar(mem.usage_pct) + "</span>" +
      '<span class="tm tm-wide"><span class="m-k">gpu</span><span class="m-v" title="' + esc(gpuLine) + '">' + esc(gpuLine) + "</span></span>" +
      '<span class="tm"><span class="m-k">lat</span><span class="m-v" data-live-field="latency_ms">' +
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
    '" data-goto-endpoint="' + esc(e.id) + '" data-topo-endpoint="' + esc(e.id) +
    '" title="Open endpoint ' + esc(e.name || e.id) + '">' +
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
  if (ov && ov.summary) {
    const s = ov.summary;
    subHTML = '<p class="topo-sub">Monitoring hub polling ' + esc(plural(s.nodes.total, "node")) +
      " and " + esc(plural(s.endpoints.total, "endpoint")) + "</p>";
  }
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
  let inner;
  if (!nodes.length && !eps.length) {
    inner = '<div class="topo-empty">' +
      '<div class="events-ring" aria-hidden="true"></div>' +
      '<h3 class="topo-empty-title">No fabric configured yet</h3>' +
      '<p class="muted">Two quick steps and your fleet appears here:</p>' +
      '<ol class="topo-steps">' +
        '<li><span class="topo-cmd"><span class="topo-cmd-k">1</span><code>' +
          esc("python collector.py serve --tailscale --port 8788 --token-env INFRAMGT_NODE_TOKEN") +
          '</code></span><span class="topo-cmd-note">Run on each compute node (or use --bind &lt;ip&gt;).</span></li>' +
        '<li><span class="topo-cmd"><span class="topo-cmd-k">2</span>' +
          '<span class="topo-step-text">Edit <code>config.json</code> (see <code>example.config.json</code>) ' +
          'or run <code>python -m inframgt --init --tailscale</code> on a fresh setup</span>' +
          '</span><span class="topo-cmd-note">Then restart the server.</span></li>' +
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

function disconnectTopologyObserver() {
  if (topoRO) {
    topoRO.disconnect();
    topoRO = null;
  }
  if (topoRafId && typeof cancelAnimationFrame === "function") {
    cancelAnimationFrame(topoRafId);
    topoRafId = 0;
  }
}

function scheduleTopologyLinks() {
  if (topoRafId) return;
  if (typeof requestAnimationFrame !== "function") {
    drawTopologyLinks();
    return;
  }
  topoRafId = requestAnimationFrame(function () {
    topoRafId = 0;
    drawTopologyLinks();
  });
}

function clearTopologyHighlight(stage) {
  if (!stage) return;
  stage.classList.remove("has-highlight");
  stage.querySelectorAll(".is-linked").forEach(function (el) { el.classList.remove("is-linked"); });
}

function applyTopologyHighlight(stage, targetItem) {
  if (!stage || !targetItem || !state.overview) return;
  clearTopologyHighlight(stage);
  const eps = state.overview.endpoints || [];
  const linkedNodes = new Set();
  const linkedEps = new Set();
  if (targetItem.hasAttribute("data-topo-node")) {
    const nid = targetItem.getAttribute("data-topo-node");
    linkedNodes.add(nid);
    eps.forEach(function (e) {
      if ((e.nodes || []).indexOf(nid) !== -1) linkedEps.add(e.id);
    });
  } else if (targetItem.hasAttribute("data-topo-endpoint")) {
    const eid = targetItem.getAttribute("data-topo-endpoint");
    linkedEps.add(eid);
    const ep = eps.find(function (e) { return e.id === eid; });
    if (ep) (ep.nodes || []).forEach(function (nid) { linkedNodes.add(nid); });
  } else {
    return;
  }
  stage.classList.add("has-highlight");
  linkedNodes.forEach(function (nid) {
    const item = stage.querySelector('.topo-node[data-topo-node="' + cssEscape(nid) + '"]');
    if (item) item.classList.add("is-linked");
    const link = stage.querySelector('.topo-link[data-link-node="' + cssEscape(nid) + '"]');
    if (link) link.classList.add("is-linked");
  });
  linkedEps.forEach(function (eid) {
    const item = stage.querySelector('.topo-endpoint[data-topo-endpoint="' + cssEscape(eid) + '"]');
    if (item) item.classList.add("is-linked");
    const link = stage.querySelector('.topo-link[data-link-endpoint="' + cssEscape(eid) + '"]');
    if (link) link.classList.add("is-linked");
  });
}

function wireTopologyStage(stage) {
  if (!stage) return;
  stage.addEventListener("mouseover", function (e) {
    const item = e.target.closest(".topo-item");
    if (item && stage.contains(item)) applyTopologyHighlight(stage, item);
  });
  stage.addEventListener("mouseout", function (e) {
    const item = e.target.closest(".topo-item");
    if (!item) return;
    if (e.relatedTarget && item.contains(e.relatedTarget)) return;
    const nextItem = e.relatedTarget && e.relatedTarget.closest ? e.relatedTarget.closest(".topo-item") : null;
    if (nextItem && stage.contains(nextItem)) applyTopologyHighlight(stage, nextItem);
    else clearTopologyHighlight(stage);
  });
  stage.addEventListener("focusin", function (e) {
    const item = e.target.closest(".topo-item");
    if (item && stage.contains(item)) applyTopologyHighlight(stage, item);
  });
  stage.addEventListener("focusout", function (e) {
    const nextItem = e.relatedTarget && e.relatedTarget.closest ? e.relatedTarget.closest(".topo-item") : null;
    if (nextItem && stage.contains(nextItem)) applyTopologyHighlight(stage, nextItem);
    else clearTopologyHighlight(stage);
  });
  stage.addEventListener("mouseleave", function () { clearTopologyHighlight(stage); });
}

function patchTopologyLiveFields(grid, ov) {
  if (!grid || !ov) return;
  (ov.nodes || []).forEach(function (n) {
    const el = grid.querySelector('.topo-node[data-topo-node="' + cssEscape(n.id) + '"]');
    if (el) patchLiveFields(el, n);
  });
}

function buildTopology(grid) {
  disconnectTopologyObserver();
  grid.innerHTML = topoHTML(state.overview);
  applyBars(grid);
  const stage = grid.querySelector(".topo-stage");
  wireTopologyStage(stage);
  if (stage && typeof ResizeObserver !== "undefined") {
    topoRO = new ResizeObserver(function () { scheduleTopologyLinks(); });
    topoRO.observe(stage);
  }
}

function clearLinks(svg) {
  while (svg.firstChild) svg.removeChild(svg.firstChild);
}

/* Determine single-column collapse from actual viewport breakpoint and computed
   CSS layout (NOT inner stageRect.width < 860, which falsely clears links at
   1181-1289px and 861-945px). */
function isTopologyCollapsed(viewportWidth, svgDisplay, gridTemplateColumns) {
  if (viewportWidth != null && viewportWidth <= TOPO_COLLAPSE_PX) return true;
  if (svgDisplay === "none") return true;
  if (gridTemplateColumns && gridTemplateColumns !== "none") {
    const cols = String(gridTemplateColumns).trim().split(/\s+/).filter(Boolean);
    if (cols.length > 0 && cols.length < 3) return true;
  }
  return false;
}

/* Draw the fabric links: cubic beziers from each node card's right edge to
   the hub's left edge, and from the hub's right edge to each endpoint card's
   left edge. */
function drawTopologyLinks() {
  const grid = $("#grid");
  if (!grid || state.tab !== "topology") return;
  const svg = grid.querySelector(".topo-links");
  const stage = grid.querySelector(".topo-stage");
  if (!svg || !stage) return;
  if (!state.overview) { clearLinks(svg); return; }
  const vpW = typeof window !== "undefined" ? window.innerWidth : 1280;
  let svgDisplay = "";
  let gridCols = "";
  if (typeof getComputedStyle === "function") {
    try {
      svgDisplay = getComputedStyle(svg).display || "";
      gridCols = getComputedStyle(stage).gridTemplateColumns || "";
    } catch (e) { /* ignore */ }
  }
  if (isTopologyCollapsed(vpW, svgDisplay, gridCols)) { clearLinks(svg); return; }
  const stageRect = stage.getBoundingClientRect();
  if (!stageRect || stageRect.width <= 0) { clearLinks(svg); return; }
  const nodes = state.overview.nodes || [], eps = state.overview.endpoints || [];
  if (!nodes.length && !eps.length) { clearLinks(svg); return; }
  const hub = stage.querySelector(".topo-core");
  if (!hub) { clearLinks(svg); return; }
  const hubRect = hub.getBoundingClientRect();
  const hubL = hubRect.left - stageRect.left;
  const hubR = hubRect.right - stageRect.left;
  const hubY = hubRect.top + hubRect.height / 2 - stageRect.top;
  const frag = document.createDocumentFragment();
  const addLink = function (x1, y1, x2, y2, healthy, attrName, attrVal) {
    const dx = Math.max(18, Math.min(140, Math.abs(x2 - x1) / 2));
    const d = "M " + x1.toFixed(1) + " " + y1.toFixed(1) +
      " C " + (x1 + dx).toFixed(1) + " " + y1.toFixed(1) +
      ", " + (x2 - dx).toFixed(1) + " " + y2.toFixed(1) +
      ", " + x2.toFixed(1) + " " + y2.toFixed(1);
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    path.setAttribute("class", "topo-link " + (healthy ? "healthy" : "disrupted"));
    path.setAttribute(attrName, attrVal);
    frag.appendChild(path);
  };
  nodes.forEach(function (n) {
    const el = stage.querySelector('.topo-node[data-topo-node="' + cssEscape(n.id) + '"]');
    if (!el) return;
    const r = el.getBoundingClientRect();
    addLink(r.right - stageRect.left, r.top + r.height / 2 - stageRect.top, hubL, hubY, !!n.online, "data-link-node", n.id);
  });
  eps.forEach(function (e) {
    const el = stage.querySelector('.topo-endpoint[data-topo-endpoint="' + cssEscape(e.id) + '"]');
    if (!el) return;
    const r = el.getBoundingClientRect();
    addLink(hubR, hubY, r.left - stageRect.left, r.top + r.height / 2 - stageRect.top, !!e.reachable, "data-link-endpoint", e.id);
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

function chipsOrNone(chips) {
  return chips.length ? '<div class="chip-wrap">' + chips.join("") + "</div>" : '<span class="muted">-</span>';
}

function endpointQualityMap() {
  const map = new Map();
  (((state.overview || {}).endpoints) || []).forEach(function (e) {
    map.set(e.id, e.quality || {});
  });
  return map;
}

function modelQualityForRow(m, epQuality) {
  const epIds = new Set();
  (m.loaded || []).forEach(function (l) { if (l && l.endpoint_id) epIds.add(l.endpoint_id); });
  (m.available || []).forEach(function (id) { if (id) epIds.add(id); });
  const resolve = function (path) {
    let sawEst = false;
    for (const id of epIds) {
      const q = epQuality.get(id);
      const val = ownGet(q, path, null);
      if (val === "measured") return "measured";
      if (val === "estimated") sawEst = true;
    }
    return sawEst ? "estimated" : "measured";
  };
  return {
    quant: resolve("models.quantization"),
    ctx: resolve("models.context_length"),
  };
}

function updateModelsBody() {
  const body = $("#models-body");
  if (!body) return;
  const epQuality = endpointQualityMap();
  const qSig = Array.from(epQuality.entries()).map(function (entry) {
    const q = entry[1];
    return entry[0] + ":" + ownGet(q, "models.quantization", "") + ":" + ownGet(q, "models.context_length", "");
  }).join(",");
  const sig = JSON.stringify([state.models, state.modelsFilter, state.modelsError, qSig]);
  if (body._modelsSig === sig) return;
  body._modelsSig = sig;

  const models = state.models;
  if (!models) {
    if (state.modelsError) {
      body.innerHTML = '<div class="err-line">' + esc(state.modelsError) + "</div>";
    } else {
      body.innerHTML = '<div class="muted">Loading...</div>';
    }
    return;
  }
  const staleNote = state.modelsError
    ? '<div class="stale-note">' + esc(state.modelsError) + "</div>"
    : "";
  const filtered = models.filter(function (m) {
    return !state.modelsFilter || m.id.toLowerCase().indexOf(state.modelsFilter) !== -1;
  });
  if (!filtered.length) {
    body.innerHTML = staleNote + '<div class="muted">' + (models.length ? "No models match." : "No models reported.") + "</div>";
    return;
  }
  body.innerHTML = staleNote + '<table class="table"><thead><tr>' +
    "<th>Model</th><th>Quant</th><th>Ctx</th><th>Size</th><th>Loaded on</th><th>Available on</th>" +
    "</tr></thead><tbody>" + filtered.map(function (m) {
      const mq = modelQualityForRow(m, epQuality);
      return "<tr>" +
        '<td class="mono" title="' + esc(m.id) + '">' + esc(m.id) + "</td>" +
        "<td>" + modelFieldHTML(m.quantization, m.quantization, mq.quant) + "</td>" +
        '<td class="mono">' + modelFieldHTML(m.context_length, fmtCompact(m.context_length), mq.ctx) + "</td>" +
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

async function fetchModels(force) {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  if (state.modelsBusy) return;
  if (!force && state.models && Date.now() - state.modelsAt < MODELS_STALE_MS) return;
  state.modelsBusy = true;
  try {
    const data = await apiGet(MODELS_URL);
    state.models = data.models || [];
    state.modelsError = null;
    state.modelsAt = Date.now();
  } catch (e) {
    const msg = (e && e.status === 401) ? "Authentication required to load models."
      : (e && e.status === 403) ? "Access denied (403)."
      : state.models ? "Refresh failed; showing cached models." : "Failed to load models.";
    state.modelsError = msg;
  }
  state.modelsBusy = false;
  updateModelsBody();
}

/* ---- Events rail ---- */
function eventsURL(nowSec) {
  const sec = nowSec != null ? nowSec : Math.floor(Date.now() / 1000);
  const since = Math.max(0, sec - EVENTS_WINDOW_S);
  return "/api/v1/events?limit=20&since=" + since;
}

function eventKey(ev) {
  return [ev.ts || 0, ev.kind || "", ev.target_type || "", ev.target_id || "", ev.message || ""].join("|");
}

function mergeAndSortEvents(persistedEvents, overviewEvents, nowSec) {
  const sec = nowSec != null ? nowSec : Math.floor(Date.now() / 1000);
  const cutoff = sec - EVENTS_WINDOW_S;
  const combined = [];
  const seen = new Set();
  const pushList = function (list) {
    (list || []).forEach(function (ev) {
      if (!ev) return;
      if (ev.ts != null && ev.ts < cutoff) return;
      const key = eventKey(ev);
      if (seen.has(key)) return;
      seen.add(key);
      combined.push({ ev: ev, idx: combined.length });
    });
  };
  pushList(persistedEvents);
  pushList(overviewEvents);
  combined.sort(function (a, b) {
    const dt = (b.ev.ts || 0) - (a.ev.ts || 0);
    if (dt !== 0) return dt;
    return b.idx - a.idx;
  });
  return combined.slice(0, 20).map(function (x) { return x.ev; });
}

async function fetchEvents(force) {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  if (state.eventsBusy) return;
  if (!force && state.events && Date.now() - state.eventsAt < EVENTS_STALE_MS) return;
  state.eventsBusy = true;
  try {
    const data = await apiGet(eventsURL());
    state.events = data.events || [];
    state.eventsAt = Date.now();
    renderEvents();
  } catch (e) { /* keep previous events */ }
  state.eventsBusy = false;
}

function renderEvents() {
  const list = $("#events-list");
  if (!list || !state.overview) return;
  const events = mergeAndSortEvents(state.events, state.overview.events);
  if (!events.length) {
    list.innerHTML = '<li class="events-empty"><span class="events-ring" aria-hidden="true"></span>No transitions recorded yet.</li>';
    return;
  }
  const epIds = knownEndpointIdSet();
  const nodeIds = knownNodeIdSet();
  list.innerHTML = events.map(function (e) {
    const ts = e.ts ? e.ts * 1000 : null;
    const sev = severityClass(e.severity);
    const inner = '<span class="dot ' + sev + '"></span>' +
      '<span class="ev-time" data-ts="' + (ts || "") + '">' + esc(relTime(ts) || "-") + "</span>" +
      '<span class="ev-msg" title="' + esc(e.message || "") + '">' + esc(e.message || "") + "</span>";
    const tt = e.target_type, tid = e.target_id;
    if (tt === "endpoint" && tid && epIds.has(tid)) {
      return '<li class="ev-item"><button type="button" class="ev-btn" data-goto-endpoint="' + esc(tid) +
        '" title="Go to endpoint ' + esc(tid) + '">' + inner + "</button></li>";
    }
    if (tt === "node" && tid && nodeIds.has(tid)) {
      return '<li class="ev-item"><button type="button" class="ev-btn" data-goto-node="' + esc(tid) +
        '" title="Go to node ' + esc(tid) + '">' + inner + "</button></li>";
    }
    return '<li class="ev">' + inner + "</li>";
  }).join("");
}

/* ---- Render pipeline ---- */
function renderTab() {
  const grid = $("#grid");
  if (!grid) return;
  if (state.tab !== "topology") {
    disconnectTopologyObserver();
  }
  if (state.tab === "models") {
    renderListToolbar("models", 0, 0);
    if (grid._view !== "models") {
      grid._view = "models";
      buildModelsPanel(grid);
    }
    updateModelsBody();
    if (!state.models || Date.now() - state.modelsAt > MODELS_STALE_MS) fetchModels(false);
    return;
  }
  if (state.tab === "topology") {
    renderListToolbar("topology", 0, 0);
    const sig = topoSig(state.overview);
    if (grid._view !== "topology" || grid._topoSig !== sig) {
      grid._view = "topology";
      grid._topoSig = sig;
      buildTopology(grid);
      scheduleTopologyLinks();
    } else if (state.overview) {
      patchTopologyLiveFields(grid, state.overview);
    }
    return;
  }
  if (grid._view !== state.tab) {
    grid._view = state.tab;
    grid.innerHTML = "";
  }
  if (!state.overview) {
    renderListToolbar(state.tab, 0, 0);
    grid.innerHTML = '<div class="empty">Loading...</div>';
    return;
  }
  const allItems = state.tab === "endpoints" ? (state.overview.endpoints || []) : (state.overview.nodes || []);
  if (!allItems.length) {
    renderListToolbar(state.tab, 0, 0);
    grid.innerHTML = '<div class="empty">' + esc(state.tab === "endpoints" ? EMPTY_ENDPOINTS : EMPTY_NODES) + "</div>";
    return;
  }
  const filtered = filterItems(state.tab, allItems, state.filters[state.tab]);
  renderListToolbar(state.tab, allItems.length, filtered.length);
  if (!filtered.length) {
    grid.innerHTML = '<div class="empty">No ' + esc(state.tab) + ' match the current filter.' +
      '<div class="empty-actions"><button type="button" class="btn btn-sm" data-reset-filter="' +
      esc(state.tab) + '">Reset filters</button></div></div>';
    return;
  }
  syncCards(grid, filtered, state.tab);
}

function setTab(tab, opts) {
  opts = opts || {};
  if (VALID_TABS.indexOf(tab) === -1) tab = "topology";
  state.tab = tab;
  document.querySelectorAll(".tab").forEach(function (b) {
    const active = b.getAttribute("data-tab") === tab;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
    b.setAttribute("tabindex", active ? "0" : "-1");
  });
  const panel = $("#tabpanel");
  if (panel) panel.setAttribute("aria-labelledby", "tab-" + tab);
  if (!opts.skipHash) syncHashFromState(opts.openKey || null);
  renderTab();
  refreshExpandedData(false);
}

function focusCardByKey(key) {
  const grid = $("#grid");
  if (!grid) return;
  const card = grid.querySelector('.card[data-key="' + cssEscape(key) + '"]');
  if (!card) return;
  if (card.scrollIntoView) card.scrollIntoView({ block: "nearest" });
  const toggle = card.querySelector(".card-toggle");
  if (toggle && toggle.focus) {
    try { toggle.focus({ preventScroll: true }); } catch (e) { toggle.focus(); }
  }
}

function gotoEndpoint(id) {
  if (!id || !knownEndpointIdSet().has(id)) return;
  state.filters.endpoints = { query: "", status: "all" };
  const key = cardKey("endpoints", id);
  state.expanded.add(key);
  setTab("endpoints", { openKey: key });
  focusCardByKey(key);
}

function gotoNode(id) {
  if (!id || !knownNodeIdSet().has(id)) return;
  state.filters.nodes = { query: "", status: "all" };
  const key = cardKey("nodes", id);
  state.expanded.add(key);
  setTab("nodes", { openKey: key });
  focusCardByKey(key);
}

function applyOverview(ov) {
  state.overview = ov;
  state.lastUpdated = Date.now();
  state.generatedAtIso = (ov && ov.generated_at) ? String(ov.generated_at) : "";
  const parsedGen = state.generatedAtIso ? Date.parse(state.generatedAtIso) : NaN;
  state.generatedAtMs = !isNaN(parsedGen) ? parsedGen : 0;
  state.blockedStatus = null;
  if (state.conn === "unauthorized" || state.conn === "forbidden") {
    const openState = (typeof EventSource !== "undefined" && typeof EventSource.OPEN === "number")
      ? EventSource.OPEN : 1;
    state.conn = (eventSource && eventSource.readyState === openState) ? "live" : "connecting";
    renderConn();
  }

  let hasNewTransition = false;
  ((ov && ov.events) || []).forEach(function (ev) {
    const k = eventKey(ev);
    if (!state.seenOverviewEvents.has(k)) {
      state.seenOverviewEvents.add(k);
      hasNewTransition = true;
    }
  });
  if (state.seenOverviewEvents.size > 400) {
    state.seenOverviewEvents.clear();
    ((ov && ov.events) || []).forEach(function (ev) { state.seenOverviewEvents.add(eventKey(ev)); });
  }

  hideBanner();
  renderHeader();
  renderHero();
  renderTabs();
  renderKPIs();
  renderTab();
  renderEvents();
  tickClock();

  if (!state.health) fetchHealth();
  if (!state.configLoaded) fetchConfig(false);
  if (state.historyEnabled && !state.eventsBusy &&
      (hasNewTransition || Date.now() - state.eventsAt > EVENTS_STALE_MS)) {
    fetchEvents(hasNewTransition);
  }
  refreshExpandedData(false);
}

/* ---- Data refresh for expanded cards ---- */
async function fetchEndpointDetail(id) {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  if (state.endpointBusy.has(id)) return;
  state.endpointBusy.add(id);
  try {
    const data = await apiGet("/api/v1/endpoints/" + encodeURIComponent(id));
    state.endpointDetails.set(id, data.endpoint || null);
    state.endpointDetailStale.delete(id);
  } catch (e) {
    const prev = state.endpointDetails.get(id);
    if (prev) {
      state.endpointDetailStale.add(id);
    } else {
      state.endpointDetails.set(id, null);
    }
  }
  state.endpointDetailAt.set(id, Date.now());
  state.endpointBusy.delete(id);
  renderTab();
}

function refreshExpandedData(force) {
  if (!state.overview) return;
  const epMap = new Map();
  (state.overview.endpoints || []).forEach(function (e) { epMap.set(e.id, e); });
  const nodeMap = new Map();
  (state.overview.nodes || []).forEach(function (n) { nodeMap.set(n.id, n); });
  state.expanded.forEach(function (key) {
    const i = key.indexOf(":");
    const kind = key.slice(0, i), id = key.slice(i + 1);
    if (kind === "endpoint" && epMap.has(id)) {
      const ep = epMap.get(id);
      const at = state.endpointDetailAt.get(id) || 0;
      if (force || Date.now() - at > DETAIL_STALE_MS) fetchEndpointDetail(id);
      const specs = historySpecsFor("endpoint", ep);
      specs.forEach(function (spec) {
        ensureHistory("endpoint:" + id, spec[0], force);
      });
    } else if (kind === "node" && nodeMap.has(id)) {
      const node = nodeMap.get(id);
      const gpuIdx = getNodeGpuIndex(node);
      const specs = historySpecsFor("node", node, gpuIdx);
      specs.forEach(function (spec) {
        ensureHistory("node:" + id, spec[0], force);
      });
    }
  });
}

async function fetchOverview(opts) {
  opts = opts || {};
  const startedAt = Date.now();
  try {
    const ov = await apiGet(OVERVIEW_URL);
    applyOverview(ov);
    return { ok: true };
  } catch (e) {
    if (e && (e.status === 401 || e.status === 403)) {
      return { ok: false, status: e.status };
    }
    // Avoid clobbering a live SSE stream that already opened or delivered fresher data.
    if (!opts.force && (state.lastUpdated > startedAt ||
        (state.conn === "live" && eventSource && eventSource.readyState === 1))) {
      return { ok: false, status: (e && e.status) || 0, ignored: true };
    }
    const health = await fetchHealth();
    if (state.blockedStatus === 403 || state.blockedStatus === 401) {
      return { ok: false, status: state.blockedStatus };
    }
    if (!health.ok) {
      showBanner("Server unreachable. Retrying.", { showAuth: false, crit: false });
    } else {
      showBanner("Connection lost. Retrying.", { showAuth: false, crit: false });
    }
    return { ok: false, status: (e && e.status) || 0 };
  }
}

/* ---- SSE stream with CLOSED detection and exponential backoff ---- */
function streamURL() {
  const token = authToken();
  return token ? STREAM_URL + "?token=" + encodeURIComponent(token) : STREAM_URL;
}

function closeStream() {
  if (sseReconnectTimer) {
    clearTimeout(sseReconnectTimer);
    sseReconnectTimer = null;
  }
  if (eventSource) {
    try { eventSource.close(); } catch (e) { /* ignore */ }
    eventSource = null;
  }
}

function scheduleStreamReconnect() {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  if (sseReconnectTimer) return;
  const delay = sseRetryDelay;
  sseRetryDelay = Math.min(SSE_RETRY_MAX_MS, sseRetryDelay * 2);
  sseReconnectTimer = setTimeout(function () {
    sseReconnectTimer = null;
    if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
    connectStream();
  }, delay);
}

function connectStream() {
  if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
  closeStream();
  if (typeof EventSource === "undefined") {
    state.conn = "reconnecting";
    renderConn();
    return;
  }
  let es;
  try {
    es = new EventSource(streamURL());
  } catch (e) {
    state.conn = "reconnecting";
    renderConn();
    scheduleStreamReconnect();
    return;
  }
  if (state.conn === "unauthorized" || state.conn === "forbidden") {
    state.conn = "connecting";
    renderConn();
  }
  eventSource = es;
  es.addEventListener("state", function (ev) {
    if (es !== eventSource) return;
    sseRetryDelay = SSE_RETRY_MIN_MS;
    state.conn = "live";
    state.blockedStatus = null;
    try {
      applyOverview(JSON.parse(ev.data));
    } catch (err) { /* malformed frame: keep last state */ }
    renderConn();
  });
  es.onopen = function () {
    if (es !== eventSource) return;
    sseRetryDelay = SSE_RETRY_MIN_MS;
    state.conn = "live";
    state.blockedStatus = null;
    hideBanner();
    renderConn();
  };
  es.onerror = function () {
    if (es !== eventSource) return;
    const closedState = typeof EventSource.CLOSED === "number" ? EventSource.CLOSED : 2;
    if (es.readyState === closedState) {
      try { es.close(); } catch (e) { /* ignore */ }
      eventSource = null;
      state.conn = "reconnecting";
      renderConn();
      // Probe via fetchOverview so 401/403 pauses backoff and shows the right banner.
      // Always back off via scheduleStreamReconnect() (never 0ms immediate retry even
      // when /overview returns 200, e.g. SSE 503 MAX_SSE_SUBSCRIBERS or proxy drop).
      // sseRetryDelay resets only when the stream actually opens or delivers data.
      fetchOverview({ force: true }).then(function () {
        if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
        scheduleStreamReconnect();
      });
    } else {
      state.conn = "reconnecting";
      renderConn();
    }
  };
}

function manualRefresh() {
  state.blockedStatus = null;
  if (state.conn === "unauthorized" || state.conn === "forbidden") {
    state.conn = "connecting";
    renderConn();
  }
  sseRetryDelay = SSE_RETRY_MIN_MS;
  state.eventsAt = 0;
  state.modelsAt = 0;
  state.endpointDetailAt.clear();
  fetchHealth();
  fetchOverview({ force: true }).then(function (res) {
    if (state.blockedStatus === 401 || state.blockedStatus === 403) return;
    const closedState = (typeof EventSource !== "undefined" && typeof EventSource.CLOSED === "number")
      ? EventSource.CLOSED : 2;
    if (!eventSource || eventSource.readyState === closedState) {
      connectStream();
    }
    if (res && res.ok) {
      fetchConfig(true);
      if (!state.configLoaded || state.historyEnabled) fetchEvents(true);
      if (state.tab === "models") fetchModels(true);
      refreshExpandedData(true);
    }
  });
}

/* ---- Interaction handlers ---- */
function onGridClick(e) {
  const resetBtn = e.target.closest("[data-reset-filter]");
  if (resetBtn) {
    const kind = resetBtn.getAttribute("data-reset-filter");
    if (kind === "endpoints" || kind === "nodes") {
      state.filters[kind] = { query: "", status: "all" };
      renderTab();
    }
    return;
  }
  const winBtn = e.target.closest("[data-history-window]");
  if (winBtn) {
    const w = Number(winBtn.getAttribute("data-history-window"));
    if (HISTORY_WINDOWS.some(function (x) { return x.seconds === w; })) {
      state.historyWindowS = w;
      renderTab();
      refreshExpandedData(false);
    }
    return;
  }
  const gotoEp = e.target.closest("[data-goto-endpoint]");
  if (gotoEp) { gotoEndpoint(gotoEp.getAttribute("data-goto-endpoint")); return; }
  const gotoNode_ = e.target.closest("[data-goto-node]");
  if (gotoNode_) { gotoNode(gotoNode_.getAttribute("data-goto-node")); return; }
  const toggle = e.target.closest(".card-toggle");
  if (toggle) toggleCard(toggle);
}

function onGridChange(e) {
  const gpuSel = e.target.closest("[data-node-gpu-select]");
  if (gpuSel) {
    const nid = gpuSel.getAttribute("data-node-gpu-select");
    const idx = Number(gpuSel.value);
    if (!isNaN(idx) && idx >= 0) {
      state.nodeGpuIndex.set(nid, idx);
      renderTab();
      refreshExpandedData(false);
    }
  }
}

function toggleCard(toggle) {
  const card = toggle.closest(".card");
  if (!card) return;
  const key = card.getAttribute("data-key");
  if (state.expanded.has(key)) {
    state.expanded.delete(key);
    syncHashFromState(null);
  } else {
    state.expanded.add(key);
    syncHashFromState(key);
  }
  renderTab();
  refreshExpandedData(false);
}

function onTabsKeydown(e) {
  const current = e.target.closest(".tab");
  if (!current) return;
  const tabs = Array.from(document.querySelectorAll(".tabs .tab"));
  const idx = tabs.indexOf(current);
  if (idx === -1) return;
  let nextIdx = -1;
  if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
  else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
  else if (e.key === "Home") nextIdx = 0;
  else if (e.key === "End") nextIdx = tabs.length - 1;
  else return;
  e.preventDefault();
  const nextTab = tabs[nextIdx];
  setTab(nextTab.getAttribute("data-tab"));
  nextTab.focus();
}

function onEventsActivate(e) {
  const el = e.target.closest("[data-goto-endpoint],[data-goto-node]");
  if (!el) return;
  if (el.hasAttribute("data-goto-endpoint")) gotoEndpoint(el.getAttribute("data-goto-endpoint"));
  else gotoNode(el.getAttribute("data-goto-node"));
}

function normalizeOpenKey(tab, openVal) {
  if (!openVal) return null;
  if (openVal.indexOf("endpoint:") === 0 || openVal.indexOf("node:") === 0) return openVal;
  if (tab === "endpoints") return "endpoint:" + openVal;
  if (tab === "nodes") return "node:" + openVal;
  return openVal;
}

function applyHashState() {
  if (typeof location === "undefined") return;
  const parsed = parseHash(location.hash);
  const openKey = normalizeOpenKey(parsed.tab || state.tab, parsed.open);
  if (openKey) state.expanded.add(openKey);
  if (parsed.tab) setTab(parsed.tab, { skipHash: true });
}

/* ---- Boot ---- */
function boot() {
  initToken();
  updateSignoutBtn();

  const refreshBtn = $("#refresh-btn");
  if (refreshBtn) refreshBtn.addEventListener("click", manualRefresh);

  const signoutBtn = $("#signout-btn");
  if (signoutBtn) {
    signoutBtn.addEventListener("click", function () {
      clearStoredToken();
      closeStream();
      manualRefresh();
    });
  }

  const authForm = $("#auth-form");
  if (authForm) {
    authForm.addEventListener("submit", function (e) {
      e.preventDefault();
      const input = $("#token-input");
      const val = input ? input.value.trim() : "";
      if (!val) return;
      setStoredToken(val);
      if (input) input.value = "";
      closeStream();
      manualRefresh();
    });
  }

  const tokenClearBtn = $("#token-clear-btn");
  if (tokenClearBtn) {
    tokenClearBtn.addEventListener("click", function () {
      clearStoredToken();
      closeStream();
      manualRefresh();
    });
  }

  const tabsEl = document.querySelector(".tabs");
  if (tabsEl) {
    tabsEl.addEventListener("click", function (e) {
      const tab = e.target.closest(".tab");
      if (tab) setTab(tab.getAttribute("data-tab"));
    });
    tabsEl.addEventListener("keydown", onTabsKeydown);
  }

  const listSearch = $("#list-search");
  if (listSearch) {
    listSearch.addEventListener("input", function (e) {
      if (state.tab === "endpoints" || state.tab === "nodes") {
        state.filters[state.tab].query = e.target.value;
        renderTab();
      }
    });
  }

  const listStatusFilters = $("#list-status-filters");
  if (listStatusFilters) {
    listStatusFilters.addEventListener("click", function (e) {
      const btn = e.target.closest("[data-filter-status]");
      if (!btn) return;
      if (state.tab === "endpoints" || state.tab === "nodes") {
        state.filters[state.tab].status = btn.getAttribute("data-filter-status") || "all";
        renderTab();
      }
    });
  }

  const grid = $("#grid");
  if (grid) {
    grid.addEventListener("click", onGridClick);
    grid.addEventListener("change", onGridChange);
  }

  const evList = $("#events-list");
  if (evList) {
    evList.addEventListener("click", onEventsActivate);
  }

  document.addEventListener("visibilitychange", function () {
    renderConn();
    if (!document.hidden && state.blockedStatus !== 401 && state.blockedStatus !== 403) {
      const closedState = (typeof EventSource !== "undefined" && typeof EventSource.CLOSED === "number")
        ? EventSource.CLOSED : 2;
      if (!eventSource || eventSource.readyState === closedState) {
        sseRetryDelay = SSE_RETRY_MIN_MS;
        connectStream();
      }
      if (!state.overview || Date.now() - state.lastUpdated > 15000) {
        fetchOverview();
      }
    }
  });

  window.addEventListener("resize", scheduleTopologyLinks);
  window.addEventListener("hashchange", applyHashState);
  if (document.fonts && document.fonts.ready && document.fonts.ready.then) {
    document.fonts.ready.then(scheduleTopologyLinks);
  }

  const initialHash = parseHash(typeof location !== "undefined" ? location.hash : "");
  const initialOpen = normalizeOpenKey(initialHash.tab || state.tab, initialHash.open);
  if (initialOpen) state.expanded.add(initialOpen);
  if (initialHash.tab) setTab(initialHash.tab, { skipHash: true });
  else renderTab();

  renderConn();
  renderHero();
  fetchHealth();
  fetchConfig(false);
  fetchOverview();
  connectStream();
  setInterval(tickClock, 1000);
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    HISTORY_WINDOWS,
    SEVERITY_CLS,
    STATUS_META,
    TOKEN_STORAGE_KEY,
    VOLATILE_KEYS,
    state,
    hasOwn,
    ownGet,
    esc,
    safeDomId,
    scrubUrl,
    severityClass,
    vendorBadge,
    fmtBytes,
    fmtPct,
    fmtCompact,
    fmtRate,
    fmtInt,
    fmtDuration,
    fmtWatt,
    fmtTemp,
    relTime,
    fmtTimestampHTML,
    provFor,
    provHTML,
    provCell,
    modelFieldHTML,
    extractTokenFromSearch,
    computeHistoryEnabled,
    parseHash,
    buildHash,
    normalizeOpenKey,
    connDisplayState,
    isPollerStale,
    metricFmt,
    historyKey,
    historySpecsFor,
    historySig,
    sparkSVG,
    chartBlock,
    chartsSectionHTML,
    barHTML,
    miniBar,
    gpuSummaryLine,
    gpuTableHTML,
    loadedModelsTable,
    availableModelsHTML,
    epBindingsHTML,
    epSummaryHTML,
    epDetailHTML,
    nodeSummaryHTML,
    nodeDetailHTML,
    topoHTML,
    topoSig,
    stripVolatile,
    isTopologyCollapsed,
    filterItems,
    eventsURL,
    mergeAndSortEvents,
    modelQualityForRow,
  };
}
