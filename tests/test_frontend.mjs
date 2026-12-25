import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");
const WEB_DIR = path.join(REPO_ROOT, "web");
const require = createRequire(import.meta.url);

const app = require(path.join(WEB_DIR, "app.js"));

/* ---- Contrast ratio helper for WCAG AA CSS verification ---- */
function hexToLuminance(hex) {
  const clean = hex.replace("#", "").trim();
  const rgb = [0, 2, 4].map((i) => parseInt(clean.slice(i, i + 2), 16) / 255);
  const lin = rgb.map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2];
}

function contrastRatio(hexA, hexB) {
  const l1 = hexToLuminance(hexA);
  const l2 = hexToLuminance(hexB);
  const hi = Math.max(l1, l2);
  const lo = Math.min(l1, l2);
  return (hi + 0.05) / (lo + 0.05);
}

/* ---- 1. XSS escaping & prototype-pollution safety ---- */
test("esc() escapes all HTML metacharacters and handles nullish inputs", () => {
  assert.equal(app.esc('<script>alert("xss")</script>'), "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;");
  assert.equal(app.esc("a & b 'c'"), "a &amp; b &#39;c&#39;");
  assert.equal(app.esc('" onmouseover="alert(1)'), "&quot; onmouseover=&quot;alert(1)");
  assert.equal(app.esc(null), "");
  assert.equal(app.esc(undefined), "");
  assert.equal(app.esc(42), "42");
});

test("SEVERITY_CLS and helper lookups are prototype-pollution safe", () => {
  assert.equal(app.severityClass("constructor"), "dot-idle");
  assert.equal(app.severityClass("__proto__"), "dot-idle");
  assert.equal(app.severityClass("toString"), "dot-idle");
  assert.equal(app.severityClass("valueOf"), "dot-idle");
  assert.equal(app.severityClass("hasOwnProperty"), "dot-idle");
  assert.equal(app.severityClass("error"), "dot-crit");
  assert.equal(app.severityClass("warning"), "dot-warn");
  assert.equal(app.severityClass("ok"), "dot-ok");
  assert.equal(app.severityClass("info"), "dot-idle");

  assert.equal(app.ownGet({ a: 1 }, "constructor", "fallback"), "fallback");
  assert.equal(app.ownGet({ a: 1 }, "a", "fallback"), 1);
  assert.equal(app.provFor({ "cpu.usage_pct": "estimated" }, "constructor", 1), "measured");

  // vendorBadge must not collide with Object.prototype keys and must escape unknown vendors.
  const protoBadge = app.vendorBadge("constructor");
  assert.match(protoBadge, />constructor<\/span>/);
  assert.doesNotMatch(protoBadge, /function Object/);
  const xssBadge = app.vendorBadge('<img src=x onerror=alert(1)>');
  assert.doesNotMatch(xssBadge, /<img/);
  assert.match(xssBadge, /&lt;img/);
  assert.match(app.vendorBadge("nvidia"), /NVIDIA/);
  assert.match(app.vendorBadge("apple"), /Apple/);
  assert.match(app.vendorBadge("amd"), /AMD/);
});

/* ---- 2. metricFmt() units & formatters ---- */
test("metricFmt() formats %, °C, W, bytes, rates, durations, and compact numbers", () => {
  assert.equal(app.metricFmt("metrics.kv_cache_usage", 42.6), "43%");
  assert.equal(app.metricFmt("metrics.kv_cache_usage", 4.25), "4.3%");
  assert.equal(app.metricFmt("gpus.0.temperature_c", 67.4), "67\u00B0C");
  assert.equal(app.metricFmt("gpus.1.power_w", 248.7), "249 W");
  assert.equal(app.metricFmt("gpus.0.memory_used_bytes", 1024 ** 3 * 8), "8.0 GB");
  assert.equal(app.metricFmt("cpu.usage_pct", 12.2), "12%");
  assert.equal(app.metricFmt("tokens.generation_per_sec", 125.4), "125.4 tok/s");
  assert.equal(app.metricFmt("requests.active", 3), "3");
  assert.equal(app.metricFmt("uptime_s", 7260), "2h 1m");
  assert.equal(app.metricFmt("metrics.kv_cache_usage", null), null);
  assert.equal(app.metricFmt("gpus.0.temperature_c", Number.NaN), null);
});

/* ---- 3. stripVolatile() & topoSig() ---- */
test("stripVolatile() removes uptime_s, latency_ms, last_seen, and collected_at", () => {
  const base = {
    id: "node-1",
    online: true,
    uptime_s: 100,
    latency_ms: 12.4,
    last_seen: "2026-12-25T10:00:00Z",
    collected_at: "2026-12-25T10:00:00Z",
    cpu: { usage_pct: 25 },
  };
  const ticked = {
    ...base,
    uptime_s: 110,
    latency_ms: 19.8,
    last_seen: "2026-12-25T10:00:10Z",
    collected_at: "2026-12-25T10:00:10Z",
  };
  assert.equal(app.stripVolatile(base), app.stripVolatile(ticked));
  assert.notEqual(app.stripVolatile(base), app.stripVolatile({ ...base, cpu: { usage_pct: 40 } }));

  const ov1 = { status: "nominal", summary: { nodes: { total: 1, online: 1 }, endpoints: { total: 0, healthy: 0 } }, nodes: [base], endpoints: [] };
  const ov2 = { status: "nominal", summary: { nodes: { total: 1, online: 1 }, endpoints: { total: 0, healthy: 0 } }, nodes: [ticked], endpoints: [] };
  assert.equal(app.topoSig(ov1), app.topoSig(ov2));
});

/* ---- 4. historySig() ---- */
test("historySig() changes when steady-length window updates fetchedAt or last point", () => {
  const map = new Map();
  const target = "node:n1";
  const metric = "cpu.usage_pct";
  const key = app.historyKey(target, metric, 3600);

  map.set(key, {
    points: [
      { ts: 1000, v: 10, q: "measured" },
      { ts: 1015, v: 20, q: "measured" },
    ],
    fetchedAt: 50000,
    error: false,
    stale: false,
  });
  const sig1 = app.historySig(target, [metric], map, 3600);

  // Same point count (2), shifted timestamps & value, new fetchedAt
  map.set(key, {
    points: [
      { ts: 1015, v: 20, q: "measured" },
      { ts: 1030, v: 35, q: "measured" },
    ],
    fetchedAt: 110000,
    error: false,
    stale: false,
  });
  const sig2 = app.historySig(target, [metric], map, 3600);
  assert.notEqual(sig1, sig2);

  // Stale flag also changes signature
  map.set(key, { ...map.get(key), stale: true });
  const sig3 = app.historySig(target, [metric], map, 3600);
  assert.notEqual(sig2, sig3);
});

/* ---- 5. sparkSVG() ---- */
test("sparkSVG() handles normal data, t0 === t1 without degeneracy, flat lines, and aria-label", () => {
  const normal = app.sparkSVG(
    [{ ts: 100, v: 10 }, { ts: 200, v: 50 }, { ts: 300, v: 30 }],
    'CPU "usage" <history>'
  );
  assert.match(normal, /^<svg class="spark"/);
  assert.match(normal, /aria-label="CPU &quot;usage&quot; &lt;history&gt;"/);
  assert.doesNotMatch(normal, /NaN/);

  // Equal timestamps t0 === t1: points must spread from x=3.0 to x=237.0 (no degenerate triangle)
  const sameTs = app.sparkSVG(
    [{ ts: 500, v: 10 }, { ts: 500, v: 20 }, { ts: 500, v: 30 }],
    "Same second"
  );
  assert.match(sameTs, /points="3\.0,45\.0 120\.0,24\.0 237\.0,3\.0"/);
  assert.doesNotMatch(sameTs, /NaN/);

  // Flat line (min === max)
  const flat = app.sparkSVG([{ ts: 100, v: 42 }, { ts: 200, v: 42 }], "Flat");
  assert.match(flat, /24\.0/);
  assert.doesNotMatch(flat, /NaN/);

  // Fewer than 2 valid points
  assert.equal(app.sparkSVG([{ ts: 100, v: 42 }]), "");
  assert.equal(app.sparkSVG([]), "");
});

/* ---- 6. historySpecsFor() cross-platform & engine gating ---- */
test("historySpecsFor() gates charts for Apple Silicon, NVIDIA, multi-GPU, Ollama, and vLLM", () => {
  const appleNode = {
    id: "mac-studio",
    online: true,
    gpus: [{
      index: 0,
      name: "Apple M2 Ultra",
      vendor: "apple",
      temperature_c: null,
      utilization_pct: 38,
      memory_used_bytes: 16e9,
      memory_total_bytes: 64e9,
    }],
  };
  const appleMetrics = app.historySpecsFor("node", appleNode).map((s) => s[0]);
  assert.deepEqual(appleMetrics, [
    "cpu.usage_pct",
    "memory.usage_pct",
    "gpus.0.utilization_pct",
    "gpus.0.memory_used_bytes",
  ]);
  assert.ok(!appleMetrics.includes("gpus.0.temperature_c"));

  // Apple Silicon with null GPU telemetry still never requests temperature_c
  const appleNull = {
    id: "mac-mini",
    online: true,
    gpus: [{ index: 0, name: "Apple M2", vendor: "apple", temperature_c: null, utilization_pct: null, memory_used_bytes: null }],
  };
  const appleNullMetrics = app.historySpecsFor("node", appleNull).map((s) => s[0]);
  assert.ok(!appleNullMetrics.includes("gpus.0.temperature_c"));
  assert.ok(appleNullMetrics.includes("gpus.0.utilization_pct"));
  assert.ok(appleNullMetrics.includes("gpus.0.memory_used_bytes"));

  // NVIDIA single GPU
  const nvNode = {
    id: "gpu-box",
    online: true,
    gpus: [{ index: 0, name: "RTX 4090", vendor: "nvidia", temperature_c: 64, utilization_pct: 82, memory_used_bytes: 12e9 }],
  };
  assert.deepEqual(app.historySpecsFor("node", nvNode).map((s) => s[0]), [
    "cpu.usage_pct",
    "memory.usage_pct",
    "gpus.0.utilization_pct",
    "gpus.0.temperature_c",
  ]);

  // Multi-GPU selection charts GPU 1
  const multiNode = {
    id: "hybrid",
    online: true,
    gpus: [
      { index: 0, name: "RTX 4090", vendor: "nvidia", temperature_c: 64, utilization_pct: 82 },
      { index: 1, name: "RX 7900 XTX", vendor: "amd", temperature_c: 58, utilization_pct: 40 },
    ],
  };
  assert.deepEqual(app.historySpecsFor("node", multiNode, 1).map((s) => s[0]), [
    "cpu.usage_pct",
    "memory.usage_pct",
    "gpus.1.utilization_pct",
    "gpus.1.temperature_c",
  ]);

  // Ollama: no requests/tokens/kv metrics -> zero dead history polls
  const ollamaEp = {
    id: "ollama",
    engine: "ollama",
    capabilities: ["models.available", "models.loaded"],
    requests: { active: null, queued: null },
    tokens: { generation_per_sec: null, total_generation: null },
    metrics: { kv_cache_usage: null, gpu_memory_used_bytes: null },
  };
  assert.deepEqual(app.historySpecsFor("endpoint", ollamaEp), []);

  // vLLM: requests + tokens + kv_cache
  const vllmEp = {
    id: "vllm",
    engine: "vllm",
    capabilities: ["models.loaded", "models.available", "requests", "tokens", "metrics.kv_cache"],
    requests: { active: 2, queued: 1 },
    tokens: { generation_per_sec: 48.2, total_generation: 1000 },
    metrics: { kv_cache_usage: 42.0, gpu_memory_used_bytes: null },
  };
  assert.deepEqual(app.historySpecsFor("endpoint", vllmEp).map((s) => s[0]), [
    "requests.active",
    "tokens.generation_per_sec",
    "metrics.kv_cache_usage",
  ]);
});

/* ---- 7. URL scrubbing ---- */
test("scrubUrl() masks embedded user:pass@ credentials without harming normal URLs", () => {
  assert.equal(app.scrubUrl("http://admin:s3cr3t@10.0.0.5:8000/v1"), "http://***@10.0.0.5:8000/v1");
  assert.equal(app.scrubUrl("https://my-token@api.internal:8788"), "https://***@api.internal:8788");
  assert.equal(app.scrubUrl("http://127.0.0.1:8788"), "http://127.0.0.1:8788");
  assert.equal(app.scrubUrl(""), "");
  assert.equal(app.scrubUrl(null), "");
});

/* ---- 8. Token extraction & clearing ---- */
test("extractTokenFromSearch() extracts token, clears on ?token=, and reads stored token", () => {
  const store = new Map();
  const mockStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  // Set token from URL
  const r1 = app.extractTokenFromSearch("?token=supersecret", mockStorage);
  assert.deepEqual(r1, { token: "supersecret", hadParam: true, cleared: false });
  assert.equal(store.get(app.TOKEN_STORAGE_KEY), "supersecret");

  // Reload without param reads from storage
  const r2 = app.extractTokenFromSearch("", mockStorage);
  assert.deepEqual(r2, { token: "supersecret", hadParam: false, cleared: false });

  // Empty ?token= explicitly clears stored token
  const r3 = app.extractTokenFromSearch("?token=", mockStorage);
  assert.deepEqual(r3, { token: "", hadParam: true, cleared: true });
  assert.equal(store.has(app.TOKEN_STORAGE_KEY), false);
});

/* ---- 9. Rendering correctness: GPU index i, provenance ~, table-wrap, memBar, vendor, chip-static ---- */
test("gpuTableHTML uses array index i for quality, wraps in .table-wrap, and shows vendor badges", () => {
  const node = {
    id: "n1",
    gpus: [{
      index: 2, // non-contiguous hardware index
      name: "RTX 4090",
      vendor: "nvidia",
      memory_used_bytes: 8e9,
      memory_total_bytes: 24e9,
      utilization_pct: 55,
      temperature_c: 68,
      power_w: 220,
      power_limit_w: 450,
      fan_pct: 50,
    }],
    quality: {
      "gpus.0.temperature_c": "estimated", // backend keys by array index 0
      "gpus.2.temperature_c": "measured",
    },
  };
  const html = app.gpuTableHTML(node);
  assert.match(html, /^<div class="table-wrap"><table/);
  assert.match(html, /tag-vendor-nvidia">NVIDIA<\/span>/);
  assert.match(html, /title="estimated">~68\u00B0C<\/span>/);
});

test("nodeDetailHTML applies warn/crit thresholds to memBar, scrubs node.url, and adds tooltips", () => {
  app.state.historyEnabled = true;
  app.state.overview = { nodes: [], endpoints: [] };
  const node = {
    id: "mac-1",
    name: "Mac Studio",
    url: "http://ops:secret@100.64.0.10:8788",
    online: true,
    latency_ms: 14,
    uptime_s: 3600,
    last_seen: "2026-12-25T14:59:50Z",
    collected_at: "2026-12-25T14:59:50Z",
    cpu: { model: "Apple M2 Max (12-core)", cores: 12, usage_pct: 22, load_1m: 1.5 },
    memory: { total_bytes: 64e9, used_bytes: 60e9, available_bytes: 4e9, usage_pct: 93.8 },
    gpus: [{ index: 0, name: "Apple M2 Max", vendor: "apple", utilization_pct: 35, temperature_c: null, memory_used_bytes: 12e9, memory_total_bytes: 48e9 }],
    disks: [],
    quality: { "memory.usage_pct": "estimated" },
    notes: [],
  };
  const html = app.nodeDetailHTML(node);
  assert.match(html, /class="bar bar-lg bar-crit"/);
  assert.match(html, /http:\/\/\*\*\*@100\.64\.0\.10:8788/);
  assert.doesNotMatch(html, /ops:secret/);
  assert.match(html, /title="Apple M2 Max \(12-core\)"/);
  assert.match(html, /data-live-field="last_seen" data-iso="2026-12-25T14:59:50Z" title="2026-12-25T14:59:50Z"/);
  assert.match(html, /data-live-field="uptime_s"/);
  assert.match(html, /data-history-window="900"/);
  assert.match(html, /data-history-window="604800"/);

  // Summary shows Apple GPU name & utilization (not bare "1 GPU") and uses ~ provenance
  const sum = app.nodeSummaryHTML(node);
  assert.match(sum, /Apple M2 Max \u00B7 35% util/);
  assert.match(sum, /title="estimated">~94%<\/span>/);
  assert.doesNotMatch(sum, /\u2248/);
});

test("epSummaryHTML has no nested interactive buttons; epBindingsHTML guards unknown nodes", () => {
  const ep = {
    id: "vllm-1",
    name: "vLLM",
    engine: "auto",
    detected_engine: "vllm",
    base_url: "http://user:pw@10.0.0.2:8000",
    nodes: ["known-node", "ghost-node"],
    reachable: true,
    models_loaded: [{ id: "llama3-Q4_K_M", quantization: "Q4_K_M", context_length: 8192, size_bytes: 4e9, state: "loaded" }],
    models_available_count: 2,
    requests: { active: 1, queued: 0 },
    tokens: { generation_per_sec: 42 },
    metrics: { kv_cache_usage: 50, gpu_memory_used_bytes: 8e9 },
    capabilities: ["requests", "tokens", "metrics.kv_cache"],
    quality: { "models.quantization": "estimated", "models.context_length": "measured" },
    notes: [],
  };
  const sum = app.epSummaryHTML(ep);
  assert.doesNotMatch(sum, /<button/);
  assert.match(sum, /card-chevron/);

  const bindings = app.epBindingsHTML(ep, new Set(["known-node"]));
  assert.match(bindings, /<button type="button" class="chip" data-goto-node="known-node"/);
  assert.match(bindings, /<span class="chip chip-static chip-unknown"[^>]*>ghost-node<\/span>/);

  // loadedModelsTable wrapped in .table-wrap and marks estimated quantization with ~
  const tbl = app.loadedModelsTable(ep);
  assert.match(tbl, /^<div class="table-wrap"><table/);
  assert.match(tbl, /title="estimated from model name">~Q4_K_M<\/span>/);

  // availableModelsHTML uses chip-static and surfaces stale note
  app.state.endpointDetails.set("vllm-1", { models_available: [{ id: "m1" }], quality: {} });
  app.state.endpointDetailStale.add("vllm-1");
  const availHtml = app.availableModelsHTML(ep);
  assert.match(availHtml, /chip chip-static/);
  assert.match(availHtml, /Showing cached model list/);
  app.state.endpointDetailStale.delete("vllm-1");

  // epDetailHTML scrubs base_url
  const detHtml = app.epDetailHTML(ep);
  assert.match(detHtml, /http:\/\/\*\*\*@10\.0\.0\.2:8000/);
  assert.doesNotMatch(detHtml, /user:pw/);
});

test("chartsSectionHTML respects historyEnabled=false and chartBlock shows estimated/stale markers", () => {
  app.state.historyEnabled = false;
  const disabledHtml = app.chartsSectionHTML("node:n1", [["cpu.usage_pct", "CPU usage"]], null);
  assert.match(disabledHtml, /History disabled/);

  app.state.historyEnabled = true;
  app.state.historyWindowS = 3600;
  const key = app.historyKey("endpoint:e1", "tokens.generation_per_sec", 3600);
  app.state.histories.set(key, {
    points: [
      { ts: 1000, v: 20, q: "estimated" },
      { ts: 1060, v: 30, q: "estimated" },
    ],
    fetchedAt: Date.now(),
    error: false,
    stale: true,
  });
  const blk = app.chartBlock("endpoint:e1", "tokens.generation_per_sec", "Generation tok/s");
  assert.match(blk, /~est/);
  assert.match(blk, /class="spark-stale"[^>]*>stale<\/span>/);
  assert.match(blk, /now ~30 tok\/s/);
});

/* ---- 10. Topology, Events, Filter, Hash, Connection parity ---- */
test("isTopologyCollapsed() preserves links at 1280px and 900px and collapses at <= 860px", () => {
  assert.equal(app.isTopologyCollapsed(1280, "block", "310px 178px 310px"), false);
  assert.equal(app.isTopologyCollapsed(1181, "block", "290px 178px 290px"), false);
  assert.equal(app.isTopologyCollapsed(900, "block", "270px 178px 270px"), false);
  assert.equal(app.isTopologyCollapsed(860, "none", "800px"), true);
  assert.equal(app.isTopologyCollapsed(1280, "none", "310px 178px 310px"), true);
  assert.equal(app.isTopologyCollapsed(1280, "block", "800px"), true);
});

test("topoHTML() shows polling counts in header and accurate onboarding copy", () => {
  const ov = {
    status: "nominal",
    summary: { nodes: { total: 2, online: 2 }, endpoints: { total: 3, healthy: 3 } },
    nodes: [],
    endpoints: [],
  };
  const html = app.topoHTML(ov);
  assert.match(html, /Monitoring hub polling 2 nodes and 3 endpoints/);
  assert.match(html, /--tailscale/);
  assert.match(html, /--token-env INFRAMGT_NODE_TOKEN/);
  assert.doesNotMatch(html, /<code>copy example\.config\.json/);
});

test("eventsURL() includes 24h since and mergeAndSortEvents() sorts equal-second newest-first", () => {
  const nowSec = 1_700_000_000;
  assert.equal(app.eventsURL(nowSec), `/api/v1/events?limit=20&since=${nowSec - 86400}`);

  const persisted = [
    { ts: nowSec - 90000, kind: "old", severity: "info", message: "too old" },
    { ts: nowSec - 100, kind: "node.offline", severity: "error", message: "first at t" },
    { ts: nowSec - 100, kind: "node.online", severity: "info", message: "second at t" },
  ];
  const liveOverview = [
    { ts: nowSec - 100, kind: "node.online", severity: "info", message: "second at t" }, // dup
    { ts: nowSec - 100, kind: "endpoint.online", severity: "info", message: "third at t (live)" },
  ];
  const merged = app.mergeAndSortEvents(persisted, liveOverview, nowSec);
  assert.equal(merged.length, 3);
  assert.deepEqual(
    merged.map((e) => e.message),
    ["third at t (live)", "second at t", "first at t"]
  );
});

test("connDisplayState(), isPollerStale(), parseHash/buildHash(), and filterItems()", () => {
  const paused = app.connDisplayState("live", true);
  assert.equal(paused.label, "Paused");
  assert.equal(paused.hubLabel, "Paused");

  assert.equal(app.connDisplayState("unauthorized", false).label, "Auth required");
  assert.equal(app.connDisplayState("forbidden", false).label, "Access denied");

  assert.equal(app.isPollerStale(100_000, 10, 140_000), true);
  assert.equal(app.isPollerStale(100_000, 10, 120_000), false);

  assert.deepEqual(app.parseHash("#tab=endpoints&open=vllm-1"), { tab: "endpoints", open: "vllm-1" });
  assert.deepEqual(app.parseHash("#nodes"), { tab: "nodes", open: null });
  assert.equal(app.normalizeOpenKey("endpoints", "vllm-1"), "endpoint:vllm-1");
  assert.equal(app.buildHash("nodes", "node:gpu-1"), "#tab=nodes&open=node%3Agpu-1");

  const eps = [
    { id: "e1", name: "vLLM Prod", engine: "vllm", reachable: true, nodes: ["n1"] },
    { id: "e2", name: "Ollama Local", engine: "ollama", reachable: false, nodes: ["n2"] },
  ];
  assert.equal(app.filterItems("endpoints", eps, { query: "vllm", status: "all" }).length, 1);
  assert.equal(app.filterItems("endpoints", eps, { query: "", status: "crit" })[0].id, "e2");
});

/* ---- 11. VM behavioral tests: SSE backoff, 401/403 pause, boot race, topoRO cleanup ---- */
function createMockBrowser({ fetchImpl, initialSearch = "", initialHash = "", initialToken = "" }) {
  const storageMap = new Map();
  if (initialToken) storageMap.set("inframgt_token", initialToken);

  const elements = new Map();
  const makeEl = (id, tag = "div", extra = {}) => {
    const classes = new Set();
    const attrs = new Map();
    const listeners = new Map();
    const el = {
      id,
      tagName: tag.toUpperCase(),
      hidden: false,
      textContent: "",
      innerHTML: "",
      value: "",
      title: "",
      placeholder: "",
      children: [],
      firstChild: null,
      style: { setProperty() {} },
      classList: {
        add: (...cs) => cs.forEach((c) => classes.add(c)),
        remove: (...cs) => cs.forEach((c) => classes.delete(c)),
        toggle: (c, force) => (force === undefined ? (classes.has(c) ? (classes.delete(c), false) : (classes.add(c), true)) : (force ? (classes.add(c), true) : (classes.delete(c), false))),
        contains: (c) => classes.has(c),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
      hasAttribute: (k) => attrs.has(k),
      removeAttribute: (k) => attrs.delete(k),
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatch: (ev, payload = {}) => {
        for (const fn of listeners.get(ev) || []) fn(payload);
      },
      querySelector: () => null,
      querySelectorAll: () => [],
      removeChild: () => {},
      appendChild: () => {},
      focus: () => {},
      ...extra,
    };
    if (id) elements.set("#" + id, el);
    return el;
  };

  makeEl("banner", "div", { hidden: true });
  makeEl("banner-text", "span");
  makeEl("auth-form", "form", { hidden: true });
  makeEl("token-input", "input");
  makeEl("token-clear-btn", "button");
  makeEl("signout-btn", "button", { hidden: true });
  makeEl("refresh-btn", "button");
  makeEl("status-pill", "span");
  makeEl("live-indicator", "span");
  makeEl("updated-clock", "span");
  makeEl("hero-title", "h1");
  makeEl("hero-sub", "p");
  makeEl("kpis", "section");
  makeEl("tabpanel", "div");
  makeEl("list-toolbar", "div", { hidden: true });
  makeEl("list-search", "input");
  makeEl("list-status-filters", "div");
  makeEl("list-filter-count", "span");
  makeEl("grid", "section");
  makeEl("events-list", "ul");
  makeEl("server-version", "span", { hidden: true });

  const tabsEl = makeEl("tabs-container", "div");
  const docListeners = new Map();
  const winListeners = new Map();
  const timers = [];
  let nextTimerId = 1;

  const eventSources = [];
  class MockEventSource {
    static CONNECTING = 0;
    static OPEN = 1;
    static CLOSED = 2;
    constructor(url) {
      this.url = url;
      this.readyState = MockEventSource.CONNECTING;
      this.closed = false;
      this._listeners = new Map();
      eventSources.push(this);
    }
    addEventListener(type, fn) {
      if (!this._listeners.has(type)) this._listeners.set(type, []);
      this._listeners.get(type).push(fn);
    }
    close() {
      this.closed = true;
      this.readyState = MockEventSource.CLOSED;
    }
    emitOpen() {
      this.readyState = MockEventSource.OPEN;
      if (this.onopen) this.onopen({});
    }
    emitError(closed = false) {
      if (closed) this.readyState = MockEventSource.CLOSED;
      if (this.onerror) this.onerror({});
    }
  }

  let roDisconnected = 0;
  class MockResizeObserver {
    constructor(cb) { this.cb = cb; }
    observe() {}
    disconnect() { roDisconnected += 1; }
  }

  const documentObj = {
    readyState: "complete",
    hidden: false,
    querySelector: (sel) => {
      if (sel === ".tabs") return tabsEl;
      return elements.get(sel) || null;
    },
    querySelectorAll: () => [],
    addEventListener: (ev, fn) => {
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    },
    dispatch: (ev, payload = {}) => {
      for (const fn of docListeners.get(ev) || []) fn(payload);
    },
    createElement: (tag) => {
      const el = makeEl("", tag);
      if (tag === "article") {
        const sub = {
          ".card-toggle": makeEl("", "button"),
          ".card-summary": makeEl("", "span"),
          ".card-bindings": makeEl("", "div"),
          ".card-body": makeEl("", "div"),
        };
        el.querySelector = (sel) => sub[sel] || null;
      }
      return el;
    },
    createDocumentFragment: () => ({ appendChild() {} }),
  };

  const sandbox = {
    URL,
    URLSearchParams,
    console,
    Date,
    Math,
    JSON,
    Number,
    String,
    Array,
    Object,
    Set,
    Map,
    Error,
    RegExp,
    isNaN,
    encodeURIComponent,
    EventSource: MockEventSource,
    ResizeObserver: MockResizeObserver,
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    setTimeout: (fn, ms) => {
      const id = nextTimerId++;
      timers.push({ id, fn, ms, cleared: false });
      return id;
    },
    clearTimeout: (id) => {
      const t = timers.find((x) => x.id === id);
      if (t) t.cleared = true;
    },
    setInterval: () => 1,
    clearInterval: () => {},
    sessionStorage: {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => storageMap.set(k, String(v)),
      removeItem: (k) => storageMap.delete(k),
    },
    location: {
      href: "http://127.0.0.1:8787/" + initialSearch,
      search: initialSearch,
      hash: initialHash,
    },
    history: {
      replaceState: (_s, _t, nextUrl) => {
        if (String(nextUrl).startsWith("#")) sandbox.location.hash = nextUrl;
        else sandbox.location.href = nextUrl;
      },
    },
    fetch: fetchImpl,
    document: documentObj,
    window: null,
  };
  sandbox.window = {
    innerWidth: 1280,
    addEventListener: (ev, fn) => {
      if (!winListeners.has(ev)) winListeners.set(ev, []);
      winListeners.get(ev).push(fn);
    },
  };

  const code = fs.readFileSync(path.join(WEB_DIR, "app.js"), "utf8");
  vm.runInNewContext(code, sandbox, { filename: "web/app.js" });

  return {
    sandbox,
    elements,
    eventSources,
    timers,
    storageMap,
    getRoDisconnected: () => roDisconnected,
    flushMicrotasks: () => new Promise((r) => setImmediate(r)),
  };
}

test("VM: 401 pauses SSE backoff, displays auth form with health version, and 403 displays distinct CIDR banner", async () => {
  // 401 scenario: /health returns 200 (exempt), /overview returns 401
  const env401 = createMockBrowser({
    fetchImpl: async (url) => {
      if (url === "/api/v1/health") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0" }) };
      }
      return { ok: false, status: 401, json: async () => ({ error: "unauthorized" }) };
    },
  });
  await env401.flushMicrotasks();
  await env401.flushMicrotasks();

  assert.equal(env401.elements.get("#banner").hidden, false);
  assert.equal(env401.elements.get("#auth-form").hidden, false);
  assert.match(env401.elements.get("#banner-text").textContent, /401/);
  assert.match(env401.elements.get("#banner-text").textContent, /v0\.2\.0/);
  assert.equal(env401.elements.get("#server-version").textContent, "v0.2.0 ");
  // SSE must be closed and no reconnect timer scheduled
  assert.equal(env401.eventSources[0].closed, true);
  assert.equal(env401.timers.filter((t) => !t.cleared).length, 0);

  // 403 scenario: CIDR rejected
  const env403 = createMockBrowser({
    fetchImpl: async () => ({ ok: false, status: 403, json: async () => ({ error: "forbidden" }) }),
  });
  await env403.flushMicrotasks();
  await env403.flushMicrotasks();

  assert.equal(env403.elements.get("#banner").hidden, false);
  assert.equal(env403.elements.get("#auth-form").hidden, true);
  assert.equal(env403.elements.get("#banner").classList.contains("banner-crit"), true);
  assert.match(env403.elements.get("#banner-text").textContent, /Access denied \(403\).*allowed_cidrs/);
  assert.equal(env403.timers.filter((t) => !t.cleared).length, 0);
});

test("VM: SSE CLOSED triggers exponential-backoff reconnect and boot race does not clobber live SSE", async () => {
  let rejectOverview;
  const envRace = createMockBrowser({
    fetchImpl: async (url) => {
      if (url === "/api/v1/health") {
        return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0" }) };
      }
      if (url === "/api/v1/overview") {
        return await new Promise((_, rej) => { rejectOverview = rej; });
      }
      return { ok: true, status: 200, json: async () => ({ config: { history: { enabled: true } } }) };
    },
  });
  // SSE opens before initial fetchOverview finishes
  envRace.eventSources[0].emitOpen();
  rejectOverview(new Error("transient network error"));
  await envRace.flushMicrotasks();
  await envRace.flushMicrotasks();
  // Banner must remain hidden because SSE is already live
  assert.equal(envRace.elements.get("#banner").hidden, true);

  // Now simulate proxy 502 closing the EventSource -> schedules exponential backoff
  const envBackoff = createMockBrowser({
    fetchImpl: async () => ({ ok: false, status: 502, json: async () => ({ error: "bad gateway" }) }),
  });
  await envBackoff.flushMicrotasks();
  envBackoff.eventSources[0].emitError(true);
  await envBackoff.flushMicrotasks();
  await envBackoff.flushMicrotasks();

  const activeTimers1 = envBackoff.timers.filter((t) => !t.cleared);
  assert.equal(activeTimers1.length, 1);
  assert.equal(activeTimers1[0].ms, 1000);

  // Fire timer -> second EventSource opens and closes -> delay doubles to 2000ms
  activeTimers1[0].fn();
  assert.equal(envBackoff.eventSources.length, 2);
  envBackoff.eventSources[1].emitError(true);
  await envBackoff.flushMicrotasks();
  await envBackoff.flushMicrotasks();
  const lastTimer = envBackoff.timers[envBackoff.timers.length - 1];
  assert.equal(lastTimer.ms, 2000);

  // SSE-only 503 (e.g. MAX_SSE_SUBSCRIBERS) while /api/v1/overview returns 200 must still back off (1s -> 2s), never 0ms loop
  const okOverview = {
    generated_at: new Date().toISOString(),
    status: "nominal",
    summary: {
      nodes: { total: 0, online: 0 },
      endpoints: { total: 0, healthy: 0 },
      models: { loaded: 0, available: 0 },
      requests: { active: null, queued: null },
      tokens: { generation_per_sec: null, prompt_per_sec: null },
      events_24h: 0,
    },
    nodes: [],
    endpoints: [],
    events: [],
  };
  const envSse503 = createMockBrowser({
    fetchImpl: async (url) => {
      if (url === "/api/v1/health") return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0", history_enabled: true }) };
      if (url === "/api/v1/config") return { ok: true, status: 200, json: async () => ({ config: { history: { enabled: true } } }) };
      if (url === "/api/v1/overview") return { ok: true, status: 200, json: async () => okOverview };
      return { ok: true, status: 200, json: async () => ({ events: [] }) };
    },
  });
  await envSse503.flushMicrotasks();
  await envSse503.flushMicrotasks();
  assert.equal(envSse503.eventSources.length, 1);

  // First SSE CLOSED while /overview succeeds -> must schedule 1000ms timer (NOT immediate connectStream)
  envSse503.eventSources[0].emitError(true);
  await envSse503.flushMicrotasks();
  await envSse503.flushMicrotasks();
  assert.equal(envSse503.eventSources.length, 1, "Must not reconnect synchronously with 0ms delay");
  const t1 = envSse503.timers.filter((t) => !t.cleared);
  assert.equal(t1.length, 1);
  assert.equal(t1[0].ms, 1000);

  // Fire timer -> 2nd SSE also closes while /overview still returns 200 -> delay doubles to 2000ms
  t1[0].fn();
  assert.equal(envSse503.eventSources.length, 2);
  envSse503.eventSources[1].emitError(true);
  await envSse503.flushMicrotasks();
  await envSse503.flushMicrotasks();
  assert.equal(envSse503.eventSources.length, 2, "Must wait for backoff timer");
  const t2 = envSse503.timers[envSse503.timers.length - 1];
  assert.equal(t2.ms, 2000);
});

test("computeHistoryEnabled() and VM: --no-history (health.history_enabled=false) disables history polling and recovery populates health", async () => {
  assert.equal(app.computeHistoryEnabled({ history_enabled: false }, { history: { enabled: true } }), false);
  assert.equal(app.computeHistoryEnabled({ history_enabled: true }, { history: { enabled: false } }), false);
  assert.equal(app.computeHistoryEnabled({ history_enabled: true }, { history: { enabled: true } }), true);
  assert.equal(app.computeHistoryEnabled(null, { history: { enabled: true } }), true);
  assert.equal(app.computeHistoryEnabled({ history_enabled: false }, null), false);

  let healthCalls = 0;
  const fetchedUrls = [];
  const sampleOverview = {
    generated_at: new Date().toISOString(),
    status: "nominal",
    summary: {
      nodes: { total: 1, online: 1 },
      endpoints: { total: 0, healthy: 0 },
      models: { loaded: 0, available: 0 },
      requests: { active: null, queued: null },
      tokens: { generation_per_sec: null, prompt_per_sec: null },
      events_24h: 0,
    },
    nodes: [{ id: "n1", name: "Node 1", online: true, cpu: { usage_pct: 10 }, memory: { usage_pct: 20 }, gpus: [], disks: [], quality: {}, notes: [] }],
    endpoints: [],
    events: [],
  };

  // Boot with initial health failing (both boot fetchHealth and fetchOverview catch),
  // then SSE delivers overview -> applyOverview refetches health, learns history_enabled=false,
  // and even with expanded node card n1 never polls /api/v1/history
  const envNoHist = createMockBrowser({
    initialHash: "#tab=nodes&open=n1",
    fetchImpl: async (url) => {
      fetchedUrls.push(url);
      if (url === "/api/v1/health") {
        healthCalls += 1;
        if (healthCalls <= 2) throw new Error("boot unreachable");
        return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.3.0", history_enabled: false }) };
      }
      if (url === "/api/v1/config") {
        return { ok: true, status: 200, json: async () => ({ config: { history: { enabled: true } } }) };
      }
      if (url === "/api/v1/overview") {
        if (healthCalls <= 2) throw new Error("boot overview failed");
        return { ok: true, status: 200, json: async () => sampleOverview };
      }
      return { ok: true, status: 200, json: async () => ({ events: [], points: [] }) };
    },
  });
  await envNoHist.flushMicrotasks();
  await envNoHist.flushMicrotasks();
  assert.equal(envNoHist.elements.get("#server-version").hidden, true);

  // SSE connects and pushes state -> applyOverview() detects !state.health and fetches /api/v1/health
  const stateListeners = envNoHist.eventSources[0]._listeners.get("state") || [];
  assert.equal(stateListeners.length, 1);
  stateListeners[0]({ data: JSON.stringify(sampleOverview) });
  await envNoHist.flushMicrotasks();
  await envNoHist.flushMicrotasks();

  assert.equal(envNoHist.elements.get("#server-version").hidden, false);
  assert.equal(envNoHist.elements.get("#server-version").textContent, "v0.3.0 ");
  // Once health.history_enabled=false has settled, clicking Refresh must NOT poll /api/v1/history
  const histCountAfterHealth = fetchedUrls.filter((u) => u.startsWith("/api/v1/history")).length;
  envNoHist.elements.get("#refresh-btn").dispatch("click");
  await envNoHist.flushMicrotasks();
  await envNoHist.flushMicrotasks();
  assert.equal(fetchedUrls.filter((u) => u.startsWith("/api/v1/history")).length, histCountAfterHealth);
});

test("VM: ?token= clears stored token, auth-form saves token, refresh-btn & visibilitychange reconnect closed SSE", async () => {
  // 1. ?token= clears previously stored token and strips param from URL
  const envClear = createMockBrowser({
    initialSearch: "?token=",
    initialToken: "old-stale-token",
    fetchImpl: async (url) => {
      if (url === "/api/v1/health") return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0" }) };
      return { ok: false, status: 401, json: async () => ({ error: "unauthorized" }) };
    },
  });
  await envClear.flushMicrotasks();
  assert.equal(envClear.storageMap.has("inframgt_token"), false);
  assert.doesNotMatch(envClear.sandbox.location.href, /token=/);

  // 2. Submitting #auth-form stores token and authenticates subsequent requests
  const seenAuth = [];
  const sampleOverview = {
    generated_at: new Date().toISOString(),
    status: "nominal",
    summary: {
      nodes: { total: 1, online: 1 },
      endpoints: { total: 0, healthy: 0 },
      models: { loaded: 0, available: 0 },
      requests: { active: null, queued: null },
      tokens: { generation_per_sec: null, prompt_per_sec: null },
      events_24h: 0,
    },
    nodes: [{ id: "n1", name: "Node 1", online: true, cpu: { usage_pct: 10 }, memory: { usage_pct: 20 }, gpus: [], disks: [], quality: {}, notes: [] }],
    endpoints: [],
    events: [],
  };
  const envAuth = createMockBrowser({
    fetchImpl: async (url, init = {}) => {
      if (url === "/api/v1/health") return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0" }) };
      const auth = (init.headers && init.headers.Authorization) || "";
      seenAuth.push({ url, auth });
      if (auth !== "Bearer good-secret") {
        return { ok: false, status: 401, json: async () => ({ error: "unauthorized" }) };
      }
      if (url === "/api/v1/config") return { ok: true, status: 200, json: async () => ({ config: { history: { enabled: false } } }) };
      if (url === "/api/v1/overview") return { ok: true, status: 200, json: async () => sampleOverview };
      return { ok: true, status: 200, json: async () => ({ events: [], models: [] }) };
    },
  });
  await envAuth.flushMicrotasks();
  await envAuth.flushMicrotasks();
  assert.equal(envAuth.elements.get("#auth-form").hidden, false);

  envAuth.elements.get("#token-input").value = "good-secret";
  let prevented = false;
  envAuth.elements.get("#auth-form").dispatch("submit", { preventDefault: () => { prevented = true; } });
  assert.equal(prevented, true);
  assert.equal(envAuth.storageMap.get("inframgt_token"), "good-secret");
  await envAuth.flushMicrotasks();
  await envAuth.flushMicrotasks();
  assert.equal(envAuth.elements.get("#banner").hidden, true);
  assert.equal(envAuth.elements.get("#signout-btn").hidden, false);
  assert.ok(envAuth.eventSources.some((es) => es.url === "/api/v1/stream?token=good-secret"));

  // 3. visibilitychange (hidden -> Paused, then visible with closed SSE -> reconnects)
  const latestEs = envAuth.eventSources[envAuth.eventSources.length - 1];
  latestEs.close();
  const countBefore = envAuth.eventSources.length;
  envAuth.sandbox.document.hidden = true;
  envAuth.sandbox.document.dispatch("visibilitychange");
  assert.match(envAuth.elements.get("#live-indicator").innerHTML, /Paused/);

  envAuth.sandbox.document.hidden = false;
  envAuth.sandbox.document.dispatch("visibilitychange");
  assert.equal(envAuth.eventSources.length, countBefore + 1);

  // 4. #refresh-btn reconnects closed SSE and refetches overview
  envAuth.eventSources[envAuth.eventSources.length - 1].close();
  const esCountBeforeRefresh = envAuth.eventSources.length;
  const overviewFetchesBefore = seenAuth.filter((x) => x.url === "/api/v1/overview").length;
  envAuth.elements.get("#refresh-btn").dispatch("click");
  await envAuth.flushMicrotasks();
  await envAuth.flushMicrotasks();
  assert.equal(envAuth.eventSources.length, esCountBeforeRefresh + 1);
  assert.equal(seenAuth.filter((x) => x.url === "/api/v1/overview").length, overviewFetchesBefore + 1);
});

test("VM: fetchModels initial failure renders error (never hangs Loading...); topoRO disconnects on tab switch", async () => {
  let modelsBodyEl = null;
  let topoStageEl = null;
  const env = createMockBrowser({
    fetchImpl: async (url) => {
      if (url === "/api/v1/health") return { ok: true, status: 200, json: async () => ({ status: "ok", version: "0.2.0" }) };
      if (url === "/api/v1/config") return { ok: true, status: 200, json: async () => ({ config: { history: { enabled: true } } }) };
      if (url === "/api/v1/models") return { ok: false, status: 500, json: async () => ({ error: "boom" }) };
      if (url === "/api/v1/overview") {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            generated_at: new Date().toISOString(),
            status: "nominal",
            summary: {
              nodes: { total: 1, online: 1 },
              endpoints: { total: 0, healthy: 0 },
              models: { loaded: 0, available: 0 },
              requests: { active: null, queued: null },
              tokens: { generation_per_sec: null, prompt_per_sec: null },
              events_24h: 0,
            },
            nodes: [{ id: "n1", name: "Node 1", online: true, cpu: { usage_pct: 10 }, memory: { usage_pct: 20 }, gpus: [], disks: [], quality: {}, notes: [] }],
            endpoints: [],
            events: [],
          }),
        };
      }
      return { ok: true, status: 200, json: async () => ({ events: [] }) };
    },
  });

  // Wire mock grid.querySelector so ResizeObserver attaches on topology and models-body works on models tab
  topoStageEl = { addEventListener() {}, classList: { remove() {}, add() {} }, querySelectorAll: () => [], getBoundingClientRect: () => ({ width: 900, left: 0, top: 0 }) };
  modelsBodyEl = { innerHTML: "" };
  const modelsInputEl = { value: "", addEventListener() {} };
  const origDocQs = env.sandbox.document.querySelector;
  env.sandbox.document.querySelector = (sel) => {
    if (sel === "#models-body") return modelsBodyEl;
    if (sel === "#models-filter") return modelsInputEl;
    return origDocQs(sel);
  };
  env.elements.get("#grid").querySelector = (sel) => (sel === ".topo-stage" ? topoStageEl : null);

  await env.flushMicrotasks();
  await env.flushMicrotasks();

  // Trigger topology rebuild with overview so ResizeObserver attaches, then switch to Models tab
  const tabsEl = env.sandbox.document.querySelector(".tabs");
  const roBefore = env.getRoDisconnected();
  tabsEl.dispatch("click", { target: { closest: () => ({ getAttribute: () => "models" }) } });
  await env.flushMicrotasks();
  await env.flushMicrotasks();

  assert.ok(env.getRoDisconnected() > roBefore, "topoRO must disconnect when switching away from Topology");
  assert.match(modelsBodyEl.innerHTML, /Failed to load models/);
  assert.doesNotMatch(modelsBodyEl.innerHTML, /Loading\.\.\./);
});

/* ---- 12. Static HTML / CSS / JS CSP, accessibility, contrast & LF checks ---- */
test("HTML/CSS/JS maintain strict CSP, WCAG AA contrast, ARIA compliance, and LF line endings", () => {
  const html = fs.readFileSync(path.join(WEB_DIR, "index.html"), "utf8");
  const css = fs.readFileSync(path.join(WEB_DIR, "styles.css"), "utf8");
  const js = fs.readFileSync(path.join(WEB_DIR, "app.js"), "utf8");

  // LF line endings only
  const testFile = fs.readFileSync(path.join(REPO_ROOT, "tests", "test_frontend.mjs"), "utf8");
  assert.ok(!html.includes("\r"), "web/index.html must use LF line endings");
  assert.ok(!css.includes("\r"), "web/styles.css must use LF line endings");
  assert.ok(!js.includes("\r"), "web/app.js must use LF line endings");
  assert.ok(!testFile.includes("\r"), "tests/test_frontend.mjs must use LF line endings");

  // CSP compliance: no inline styles, no inline event handlers, no inline script bodies, no external CDN refs
  assert.doesNotMatch(html, /\sstyle\s*=/i, "No inline style= in index.html");
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i, "No inline on*= handlers in index.html");
  assert.doesNotMatch(html, /<script(?![^>]*\bsrc=)[^>]*>/i, "No inline <script> in index.html");
  assert.doesNotMatch(html, /https?:\/\//i, "No external URLs in index.html");
  assert.doesNotMatch(js, /\sstyle\s*=\s*["']/, "No inline style= emitted in app.js");
  assert.doesNotMatch(js, /\son(?:click|change|input|keydown|load|error)\s*=/i, "No inline on*= emitted in app.js");
  assert.doesNotMatch(js, /\u2248/, "Provenance marker unified to ~ (no ≈)");

  // ARIA requirements in index.html
  assert.match(html, /id="banner"[^>]*role="alert"/);
  assert.doesNotMatch(html, /id="grid"[^>]*aria-live=/);
  assert.match(html, /role="tablist"/);
  assert.match(html, /id="tabpanel"[^>]*role="tabpanel"[^>]*aria-labelledby="tab-topology"/);
  assert.match(html, /data-tab="topology"[^>]*aria-controls="tabpanel"[^>]*tabindex="0"/);
  assert.match(html, /data-tab="endpoints"[^>]*aria-controls="tabpanel"[^>]*tabindex="-1"/);

  // CSS quality checks
  assert.doesNotMatch(css, /--indigo\s*:/, "Dead --indigo CSS var removed");
  assert.doesNotMatch(css, /\.input:focus\s*\{[^}]*outline\s*:\s*(none|0)/i, "Focus ring preserved on .input");
  assert.match(css, /\.table-wrap\s*\{[^}]*overflow-x\s*:\s*auto/);

  // WCAG AA contrast >= 4.5:1 for --faint on both --panel and --panel-2
  const getVar = (name) => {
    const m = css.match(new RegExp(`--${name}:\\s*(#[0-9a-fA-F]{6})`));
    assert.ok(m, `CSS variable --${name} must exist`);
    return m[1];
  };
  const faint = getVar("faint");
  const panel = getVar("panel");
  const panel2 = getVar("panel-2");
  const ratioPanel = contrastRatio(faint, panel);
  const ratioPanel2 = contrastRatio(faint, panel2);
  assert.ok(ratioPanel >= 4.5, `--faint (${faint}) vs --panel (${panel}) contrast ${ratioPanel.toFixed(2)} < 4.5`);
  assert.ok(ratioPanel2 >= 4.5, `--faint (${faint}) vs --panel-2 (${panel2}) contrast ${ratioPanel2.toFixed(2)} < 4.5`);
});
