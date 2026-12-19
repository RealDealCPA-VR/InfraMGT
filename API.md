# InfraMGT Telemetry API

Reference for consumers of the InfraMGT server API, written against `inframgt/server.py`. Intended consumers are Iron-Proxy (endpoint selection) and Iron-Jarvis (model routing and live state), plus any other read-only tooling.

## Conventions

1. Base URL: `http://<server-host>:8787`, where 8787 is the default `server.port`.
2. Versioning: all routes live under `/api/v1/`. There is one version; breaking changes would move it.
3. Read-only: only GET and HEAD are served. Any other method returns `405` with `{"error": "read-only"}`.
4. Errors: every non-200 response is JSON with a single `"error"` string key.
5. Caching: every API response carries `Cache-Control: no-store`.
6. Timestamps: `generated_at` and `last_seen` are UTC ISO-8601 strings (for example `2026-12-16T12:00:10.512345+00:00`). Event `ts` and history point `ts` are integer Unix seconds. The collector uses a compact UTC form (`2026-12-16T12:00:10Z`).
7. Authentication: access control is network-level by default: put the server on Tailscale and optionally set `server.allowed_cidrs`. A client outside every allowed CIDR gets `403 {"error": "forbidden"}`. An empty `allowed_cidrs` list allows all clients, so bind to the Tailscale interface or firewall the port. An optional application-layer bearer token is enabled by `server.auth_token_env` (the NAME of an environment variable holding the token): when set and the variable is non-empty, all `/api/*` routes except `/api/v1/health` require `Authorization: Bearer <token>` or `?token=<token>`; a missing or wrong token returns `401 {"error": "unauthorized"}`. The comparison is constant time (`hmac.compare_digest`). Static files (`/`, `/app.js`, `/styles.css`) and `/api/v1/health` stay open. For the dashboard, open it once with `?token=YOUR_TOKEN` in the URL: the JavaScript reads the token, stores it in `sessionStorage`, strips it from the URL, and afterwards sends the Authorization header on API fetches and `?token=` on the SSE stream; on a 401 it shows a banner explaining to reopen the dashboard with the token. API consumers should send the same header (see Integration guidance).
8. Security headers: all responses carry `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and a strict `Content-Security-Policy`.
9. Static files: `/` serves the dashboard (`index.html`), plus `/app.js` and `/styles.css`. `/favicon.ico` returns `204`. The dashboard is browser-facing; API clients should use `/api/v1/`.

## Common objects

### Quality map

Snapshots carry a `quality` object mapping dotted metric paths to one of `measured`, `estimated`, `unavailable`. Rules, implemented in `inframgt/models.py`:

1. A null, missing, or non-finite value is always `unavailable`.
2. A present value with an explicit `estimated` source entry is `estimated`. The server never fabricates this: token rates from counter deltas, macOS CPU usage when the `top -l 1 -n 0` sample is unavailable (load-average fallback), derived memory percentages, and name-inferred model metadata are the usual sources.
3. A present value with no source entry is `measured`.
4. Model metadata paths `models.quantization` and `models.context_length` are `estimated` when the value was inferred (for example from the model filename) and `measured` when the engine reported it.

The UI renders `estimated` with a `~` or `≈` prefix and a quality chip; API consumers should treat `estimated` values as directional, not exact.

### Endpoint snapshot

Full form, as returned by `GET /api/v1/endpoints/{id}` and as elements of the `endpoints` array of `GET /api/v1/endpoints`:

| Field | Type | Notes |
|---|---|---|
| `id` | string | Config id |
| `name` | string | Config name, defaults to id |
| `engine` | string | Configured engine: `auto`, `omlx`, `mlx`, `tensorfold`, `vllm`, `ollama`, `llamacpp`, `openai` |
| `detected_engine` | string or null | Engine actually detected when `engine` is `auto`; cached across polls |
| `base_url` | string | Configured base URL |
| `nodes` | string[] | Node ids this endpoint runs on (from `node` or `nodes` in config) |
| `reachable` | boolean | Last poll succeeded |
| `error` | string or null | Last poll error, classified (`timed out`, `connection refused`, `HTTP 404`, `invalid JSON`, ...) |
| `latency_ms` | number or null | Last successful poll latency |
| `last_seen` | string or null | UTC timestamp of last successful poll |
| `capabilities` | string[] | Capability strings emitted by the adapters: some of `models.loaded`, `models.available`, `requests`, `tokens`, `metrics`, `metrics.kv_cache` |
| `models_loaded` | object[] | Model objects with `state` (see below) |
| `models_available` | object[] | Model objects without `state` |
| `requests` | object | `active`, `queued`, `max_concurrency`, `total_completed`, `failed`; each number or null |
| `tokens` | object | `prompt_per_sec`, `generation_per_sec`, `total_prompt`, `total_generation`; each number or null |
| `metrics` | object | `gpu_memory_used_bytes`, `gpu_utilization_pct`, `memory_used_bytes`, `kv_cache_usage`; each number or null. `kv_cache_usage` is 0..100 |
| `quality` | object | Quality map over the paths above plus `models.quantization`, `models.context_length` |
| `notes` | string[] | Free-text probe notes |

Summary form: `GET /api/v1/overview` and `GET /api/v1/nodes/{id}` return endpoint summaries where `models_available` is replaced by `models_available_count` (an integer). This keeps the overview payload small.

An unreachable endpoint reports nothing: `requests`, `tokens`, and `metrics` are all-null objects, `models_loaded` and `models_available` are empty, and `error` carries the reason.

### Model objects

Inside a snapshot, a loaded model:

```json
{
  "id": "qwen2.5-32b-instruct-q4_k_m",
  "quantization": "Q4_K_M",
  "context_length": 32768,
  "size_bytes": 19856632320,
  "state": "loaded"
}
```

`quantization`, `context_length`, and `size_bytes` may be null; `state` is emitted by adapters as `"loaded"` (the UI and API use `loaded`; treat the value as opaque) and is present only in `models_loaded`. Available models have the same shape minus `state`.

`GET /api/v1/models` returns the cross-endpoint aggregate:

```json
{
  "id": "qwen2.5-32b-instruct-q4_k_m",
  "quantization": "Q4_K_M",
  "context_length": 32768,
  "size_bytes": 19856632320,
  "loaded": [{"endpoint_id": "vllm-workstation", "state": "loaded"}],
  "available": ["ollama-workstation"]
}
```

Aggregate fields take the first non-null value across endpoints; the list is sorted by id and includes only reachable endpoints.

### Node snapshot

As returned inside `nodes` arrays:

| Field | Type | Notes |
|---|---|---|
| `id` | string | Config id |
| `name` | string | Config name, defaults to id |
| `role` | string | Config role, for example `primary` or `worker` |
| `url` | string | Collector base URL |
| `online` | boolean | Last poll succeeded |
| `error` | string or null | Last poll error |
| `latency_ms` | number or null | Last successful poll latency |
| `last_seen` | string or null | UTC timestamp of last successful poll |
| `collected_at` | string or null | Collector-side timestamp from the snapshot payload |
| `hostname` | string or null | Collector hostname |
| `os` | object | `{name, version}`, each string or null |
| `uptime_s` | number or null | Host uptime in seconds |
| `cpu` | object | `{model, cores, usage_pct, load_1m}` |
| `memory` | object | `{total_bytes, used_bytes, available_bytes, usage_pct}`, each number or null |
| `gpus` | object[] | `{index, name, vendor, memory_total_bytes, memory_used_bytes, utilization_pct, temperature_c, power_w, power_limit_w, fan_pct}` |
| `disks` | object[] | `{mount, total_bytes, used_bytes}` |
| `quality` | object | Quality map: `cpu.usage_pct`, `cpu.load_1m`, `memory.*`, `uptime_s`, `gpus.<i>.<field>`, `disks.<i>.<field>` |
| `notes` | string[] | Collector notes, for example `nvidia-smi not available` |
| `endpoints` | string[] | Ids of endpoints bound to this node by config |

An offline node keeps identity fields (`id`, `name`, `role`, `url`, `last_seen`) and reports `online: false`, its classified `error`, and nulls or empty arrays for all telemetry.

### Event object

```json
{
  "ts": 1765881610,
  "kind": "endpoint.unreachable",
  "severity": "error",
  "target_type": "endpoint",
  "target_id": "vllm-workstation",
  "message": "Endpoint vLLM on workstation unreachable: connection refused"
}
```

`kind` is one of `node.online`, `node.offline`, `endpoint.online`, `endpoint.unreachable`. `severity` is `info` or `error`. Events are transitions only: a healthy first poll produces none, and no event repeats while a target stays in the same state.

### Overview object

`GET /api/v1/overview` and every SSE `state` event return this shape:

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "status": "degraded",
  "summary": {
    "nodes": {"total": 2, "online": 2},
    "endpoints": {"total": 5, "healthy": 4},
    "models": {"loaded": 3, "available": 7},
    "requests": {"active": 2, "queued": 0},
    "tokens": {"generation_per_sec": 38.4, "prompt_per_sec": 145.2},
    "events_24h": 3
  },
  "nodes": [],
  "endpoints": [],
  "events": []
}
```

`nodes` is the full node snapshot array, `endpoints` is summary-form, and `events` is the last 20 in-memory events. `requests` and `tokens` sums are null when no endpoint reports the metric; `events_24h` counts events in the trailing 24 hours from the store when history is enabled, else from the in-memory ring.

### Status values

Computed in `inframgt/poller.py`:

| Status | Derivation |
|---|---|
| `idle` | No nodes and no endpoints configured |
| `nominal` | All configured nodes online and all endpoints reachable |
| `outage` | Zero nodes online and zero endpoints reachable |
| `degraded` | Everything else |

## Endpoint reference

### GET /api/v1/health

Liveness of the server itself.

```json
{
  "status": "ok",
  "version": "0.1.0",
  "time": "2026-12-16T12:00:10+00:00",
  "uptime_s": 84512.372
}
```

Errors: none expected. This route stays open even when token auth (`server.auth_token_env`) is enabled; it is the only `/api/*` route that does.

### GET /api/v1/overview

Single-call state of the fleet. Response: the overview object above. This is the recommended first call for consumers; it is also the SSE payload format.

Errors: none expected.

### GET /api/v1/nodes

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "nodes": []
}
```

`nodes` is the full node snapshot array (one object per configured node). Truncated here; see the node schema. Errors: none expected.

### GET /api/v1/nodes/{id}

Path parameter is the node id, URL-escaped.

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "node": {},
  "endpoints": []
}
```

`node` is the full node snapshot; `endpoints` is the summary-form list of endpoints bound to this node. Errors: `404 {"error": "not found"}` for an unknown id.

### GET /api/v1/endpoints

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "endpoints": []
}
```

`endpoints` is the full endpoint snapshot array, including `models_available`. Errors: none expected.

### GET /api/v1/endpoints/{id}

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "endpoint": {
    "id": "vllm-workstation",
    "name": "vLLM on workstation",
    "engine": "vllm",
    "detected_engine": "vllm",
    "base_url": "http://100.64.0.10:8000",
    "nodes": ["workstation"],
    "reachable": true,
    "error": null,
    "latency_ms": 5.2,
    "last_seen": "2026-12-16T12:00:10.499001+00:00",
    "capabilities": ["models.loaded", "models.available", "requests", "tokens", "metrics.kv_cache"],
    "models_loaded": [
      {
        "id": "qwen2.5-32b-instruct-q4_k_m",
        "quantization": "Q4_K_M",
        "context_length": 32768,
        "size_bytes": 19856632320,
        "state": "loaded"
      }
    ],
    "models_available": [
      {
        "id": "qwen2.5-14b-instruct-q5_k_m",
        "quantization": "Q5_K_M",
        "context_length": 32768,
        "size_bytes": 10556321600
      }
    ],
    "requests": {"active": 2, "queued": 0, "max_concurrency": 8, "total_completed": 1204, "failed": 3},
    "tokens": {"prompt_per_sec": 145.2, "generation_per_sec": 38.4, "total_prompt": 1204223, "total_generation": 830211},
    "metrics": {"gpu_memory_used_bytes": 21034184704, "gpu_utilization_pct": 74.0, "memory_used_bytes": null, "kv_cache_usage": 42.5},
    "quality": {
      "requests.active": "measured",
      "requests.queued": "measured",
      "requests.max_concurrency": "measured",
      "requests.total_completed": "measured",
      "requests.failed": "measured",
      "tokens.prompt_per_sec": "estimated",
      "tokens.generation_per_sec": "estimated",
      "tokens.total_prompt": "measured",
      "tokens.total_generation": "measured",
      "metrics.gpu_memory_used_bytes": "measured",
      "metrics.gpu_utilization_pct": "measured",
      "metrics.memory_used_bytes": "unavailable",
      "metrics.kv_cache_usage": "measured",
      "models.quantization": "estimated",
      "models.context_length": "estimated"
    },
    "notes": []
  }
}
```

Errors: `404 {"error": "not found"}` for an unknown id.

### GET /api/v1/models

```json
{
  "generated_at": "2026-12-16T12:00:10.512345+00:00",
  "models": [
    {
      "id": "qwen2.5-32b-instruct-q4_k_m",
      "quantization": "Q4_K_M",
      "context_length": 32768,
      "size_bytes": 19856632320,
      "loaded": [{"endpoint_id": "vllm-workstation", "state": "loaded"}],
      "available": ["ollama-workstation"]
    }
  ]
}
```

Errors: none expected.

### GET /api/v1/history

Query parameters:

| Parameter | Required | Rules |
|---|---|---|
| `target` | yes | `node:<id>` or `endpoint:<id>` |
| `metric` | yes | Must match the target type. Node metrics: `cpu.usage_pct`, `cpu.load_1m`, `uptime_s`, `memory.used_bytes`, `memory.total_bytes`, `memory.available_bytes`, `memory.usage_pct`, `disks.<n>.total_bytes`, `disks.<n>.used_bytes`, `gpus.<n>.memory_total_bytes`, `gpus.<n>.memory_used_bytes`, `gpus.<n>.utilization_pct`, `gpus.<n>.temperature_c`, `gpus.<n>.power_w`, `gpus.<n>.power_limit_w`, `gpus.<n>.fan_pct`. Endpoint metrics: `requests.active`, `requests.queued`, `requests.max_concurrency`, `requests.total_completed`, `requests.failed`, `tokens.prompt_per_sec`, `tokens.generation_per_sec`, `tokens.total_prompt`, `tokens.total_generation`, `metrics.gpu_memory_used_bytes`, `metrics.gpu_utilization_pct`, `metrics.memory_used_bytes`, `metrics.kv_cache_usage` |
| `window` | no | Seconds of trailing history, integer, 60 to 604800. Default 3600 |
| `step` | no | Bucket size in seconds, integer, at least 5. Default: window divided across at most 300 buckets, rounded up to a multiple of 5 |

Response:

```json
{
  "target": "node:workstation",
  "metric": "cpu.usage_pct",
  "window_s": 3600,
  "step_s": 15,
  "points": [
    {"ts": 1765878900, "v": 11.2, "q": "measured"},
    {"ts": 1765878915, "v": 12.4, "q": "measured"},
    {"ts": 1765878930, "v": 9.8, "q": "measured"}
  ]
}
```

`points` is ascending in time; `v` is the bucket-averaged value; there are at most 300 points. Bucket quality is `estimated` if any member is estimated, else `measured` if any member is measured. History requires `history.enabled` in config; with history disabled the response is the same shape with an empty `points` array.

Errors: `400 {"error": "target must be 'node:<id>' or 'endpoint:<id'>"}`, `400 {"error": "unknown target"}` (id configured but not in the current state pool), `400 {"error": "invalid metric for target type"}`, `400 {"error": "window must be an integer"}`, `400 {"error": "window must be between 60 and 604800 seconds"}`, `400 {"error": "step must be an integer"}`, `400 {"error": "step must be at least 5 seconds"}`.

### GET /api/v1/events

Query parameters: `since` (optional Unix seconds; returns events with `ts >= since`), `limit` (optional integer, clamped to 1..500, default 50). Requires `history.enabled` for persisted events; returns the empty array otherwise.

```json
{
  "events": [
    {
      "ts": 1765881610,
      "kind": "node.offline",
      "severity": "error",
      "target_type": "node",
      "target_id": "mac-studio",
      "message": "Node mac-studio unreachable: timed out"
    }
  ]
}
```

Errors: `400 {"error": "since must be a unix timestamp"}`, `400 {"error": "limit must be an integer"}`.

### GET /api/v1/config

Returns the running configuration, sanitized: keys starting with `_` and literal-secret keys (`api_key`, `token`, `password`, and similar) are stripped. Environment variable names such as `token_env` and `api_key_env` are kept; no secret values ever appear.

```json
{
  "config": {
    "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": ["100.64.0.0/10"]},
    "poll": {"interval_s": 10, "timeout_s": 4},
    "history": {"enabled": true, "db_path": "data/inframgt.db", "retention_days": 14},
    "nodes": [],
    "endpoints": []
  }
}
```

Errors: none expected.

### GET /api/v1/stream

Server-Sent Events feed of live state.

1. `Content-Type: text/event-stream`, `Cache-Control: no-cache`.
2. On connect the server immediately sends one `state` event whose `data` is the full overview object, compact JSON on a single line.
3. After each successful poll cycle a new `state` event is sent with a fresh overview.
4. When idle for 15 seconds the server writes a ping comment line: `: ping`.
5. No event ids are issued. On disconnect, clients simply reconnect; the next connect delivers a fresh full `state` event.

```text
event: state
data: {"generated_at":"...","status":"nominal","summary":{},"nodes":[],"endpoints":[],"events":[]}

: ping
```

Errors: `401 {"error": "unauthorized"}` when token auth is enabled (`server.auth_token_env`) and the request carries no valid token, and `403 {"error": "forbidden"}` if the client IP is outside `allowed_cidrs`. Like all API routes, the stream accepts the token via the Authorization header or `?token=`. A HEAD request is not dispatched to the stream handler; it falls through to the normal API path handling.

## Collector contract

The node collector (`collector.py`) is a standalone HTTP server with two GET routes. Both are read-only; all other methods return `405 {"error": "method not allowed"}`.

Every response carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a strict `Content-Security-Policy` (`default-src 'none'; frame-ancestors 'none'`), including 401, 404 and 405 responses.

Bind address: `--bind` defaults to `127.0.0.1`. `--tailscale` auto-detects the node's Tailscale IPv4 via `tailscale ip -4` and binds to it, falling back to `127.0.0.1` with a warning when Tailscale is not detected; a non-loopback bind without token auth also prints a warning. The `tailscale` CLI is looked up on `PATH` and then in standard install locations: the macOS app bundle `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, `C:\Program Files\Tailscale\tailscale.exe` (and the x86 equivalent) on Windows, and `/usr/bin` or `/usr/local/bin` on Linux. The server's `tailscale_ip` resolution uses the same lookup. `--bind` and `--tailscale` are mutually exclusive.

Authentication is optional. Started with `--token-env NAME`, the collector compares the `Authorization: Bearer <token>` header against the value of that environment variable using a constant-time comparison. Missing or wrong header: `401 {"error": "unauthorized"}`. Without `--token-env` (or with an empty or unset variable) auth is disabled.

### GET /v1/snapshot

```json
{
  "schema": "inframgt.collector.v1",
  "node_id": "workstation",
  "collected_at": "2026-12-16T12:00:10Z",
  "hostname": "ws-01",
  "os": {"name": "Windows", "version": "11"},
  "uptime_s": 863452,
  "cpu": {"model": "AMD Ryzen 9 7950X", "cores": 32, "usage_pct": 12.5, "load_1m": 1.8},
  "memory": {"total_bytes": 128849018880, "used_bytes": 51539607552, "available_bytes": 77309411328, "usage_pct": 40.0},
  "gpus": [
    {
      "index": 0,
      "name": "NVIDIA GeForce RTX 5090",
      "vendor": "nvidia",
      "memory_total_bytes": 34304618496,
      "memory_used_bytes": 21034184704,
      "utilization_pct": 74.0,
      "temperature_c": 67.0,
      "power_w": 310.5,
      "power_limit_w": 400.0,
      "fan_pct": 55.0
    }
  ],
  "disks": [{"mount": "C:\\", "total_bytes": 2000398934016, "used_bytes": 1200398934016}],
  "quality": {
    "cpu.usage_pct": "measured",
    "cpu.load_1m": "measured",
    "memory.total_bytes": "measured",
    "memory.used_bytes": "measured",
    "memory.available_bytes": "measured",
    "memory.usage_pct": "measured",
    "uptime_s": "measured",
    "gpus.0.memory_total_bytes": "measured",
    "gpus.0.memory_used_bytes": "measured",
    "gpus.0.utilization_pct": "measured",
    "gpus.0.temperature_c": "measured",
    "gpus.0.power_w": "measured",
    "gpus.0.power_limit_w": "measured",
    "gpus.0.fan_pct": "measured",
    "disks.0.total_bytes": "measured",
    "disks.0.used_bytes": "measured"
  },
  "notes": []
}
```

Field notes for anyone building an alternate collector:

1. `schema` must be exactly `inframgt.collector.v1`; the server does not hard-fail on other values but the contract is versioned by it.
2. `node_id` echoes the `--node-id` argument (the server overrides identity from its own config, but the field is part of the schema).
3. Every platform probe fails soft: an unavailable value is `null`, never an exception. Quality paths for null values must be `unavailable`.
4. Quality paths are dotted: `cpu.usage_pct`, `cpu.load_1m`, `memory.used_bytes`, `memory.total_bytes`, `memory.available_bytes`, `memory.usage_pct`, `uptime_s`, `gpus.<i>.<field>` (fields: `memory_total_bytes`, `memory_used_bytes`, `utilization_pct`, `temperature_c`, `power_w`, `power_limit_w`, `fan_pct`), `disks.<i>.total_bytes`, `disks.<i>.used_bytes`.
5. Mark derived values `estimated`: for example macOS CPU usage when the `top -l 1 -n 0` sample is unavailable (the load-average fallback), or `memory.usage_pct` computed from `used`/`total` rather than reported by the OS.
6. `gpus[].vendor` is one of `nvidia`, `apple` or `amd`. NVIDIA GPUs come from `nvidia-smi` on all three platforms; Apple Silicon GPUs come from `ioreg` on macOS and leave `memory_total_bytes`, `temperature_c`, `power_w`, `power_limit_w` and `fan_pct` null; AMD GPUs come from amdgpu sysfs on Linux (appended after any NVIDIA GPUs with a continuing index). A machine with no detected GPU reports an empty `gpus` array, not an error.
7. `disks` has one entry per fixed local drive on Windows (mounts like `C:\`); Linux and macOS report a single root `/` entry.
8. The collector reads only aggregate hardware counters. It never reads user files, process arguments, prompts, or secrets. Errors and notes go in `notes`, not `error`.
9. `GET /health` returns `{"status": "ok", "node_id": "...", "time": "..."}` for probes and load balancers.
10. `python collector.py once --node-id NAME` prints one snapshot to stdout and exits; useful for smoke tests without opening a port.

## Integration guidance

### Token auth

If `server.auth_token_env` is set and its environment variable is non-empty, send `Authorization: Bearer <token>` with every API request (or `?token=<token>` on the SSE stream); requests without it get `401 {"error": "unauthorized"}`. `/api/v1/health` stays open. The examples below omit the header for brevity.

### Iron-Proxy: pick an endpoint with capacity

1. `GET /api/v1/overview`.
2. Reject the whole fleet early if `summary.status` is `outage` or `idle`.
3. For each candidate endpoint, require `reachable: true`.
4. Require the backing node online: match the endpoint's `nodes` array against the `nodes` array and check `online`.
5. Require capacity: `requests.active` is not null and `requests.active < requests.max_concurrency`. Prefer endpoints with `requests.queued == 0`.
6. Rank by throughput: prefer `tokens.generation_per_sec` with quality `measured`; treat quality `estimated` as a directional tiebreaker. A null rate with quality `unavailable` means the engine does not report it.
7. Route to the best candidate; re-read overview per request or subscribe to `/api/v1/stream` and cache the latest `state` payload instead of polling.

Python, standard library only:

```python
import json
import urllib.request

BASE = "http://100.64.0.5:8787"

def pick_endpoint():
    with urllib.request.urlopen(BASE + "/api/v1/overview", timeout=5) as resp:
        overview = json.loads(resp.read())
    if overview["status"] in ("outage", "idle"):
        return None
    online = {n["id"] for n in overview["nodes"] if n["online"]}
    best = None
    for ep in overview["endpoints"]:
        if not ep.get("reachable") or not (set(ep.get("nodes") or []) & online):
            continue
        req = ep.get("requests") or {}
        active, cap = req.get("active"), req.get("max_concurrency")
        if active is None or cap is None or active >= cap:
            continue
        if (req.get("queued") or 0) > 0:
            continue
        tokens = ep.get("tokens") or {}
        rate = tokens.get("generation_per_sec") or 0.0
        if ep.get("quality", {}).get("tokens.generation_per_sec") != "measured":
            rate *= 0.5  # estimated rates are directional only
        if best is None or rate > best[1]:
            best = (ep["id"], rate)
    return best[0] if best else None

print(pick_endpoint())
```

Note: endpoints configured with an empty `nodes` list (unbound/distributed) are skipped by the membership check above; handle them explicitly if they should be candidates.

### Iron-Jarvis: model routing and live state

1. `GET /api/v1/models` for routing: `id` identifies the model, `loaded` lists endpoints that have it resident (with engine-reported `state`), `available` lists endpoints that can serve it, and `quantization`/`context_length`/`size_bytes` inform prompt sizing.
2. `GET /api/v1/endpoints/{id}` when a specific endpoint's queue depth or KV cache headroom matters.
3. `GET /api/v1/history?target=endpoint:<id>&metric=metrics.kv_cache_usage&window=3600` to see whether an endpoint is drifting toward saturation before it rejects work.
4. `GET /api/v1/stream` (EventSource) for live state instead of polling: each `state` event carries the full overview.

JavaScript:

```js
const es = new EventSource("http://100.64.0.5:8787/api/v1/stream");
es.addEventListener("state", (ev) => {
  const overview = JSON.parse(ev.data);
  render(overview.status, overview.summary);
});
es.onerror = () => { /* EventSource reconnects automatically. */ };
```

## Metric quality semantics

| Quality | Meaning | Examples |
|---|---|---|
| `measured` | Reported directly by the source at sample time | GPU temperature and power from nvidia-smi; `requests.active` from vLLM Prometheus metrics; `cpu.load_1m` from the OS; engine-reported `total_prompt`/`total_generation` counters; disk usage from the OS |
| `estimated` | Derived by InfraMGT or the collector; directional, not exact | `tokens.generation_per_sec` and `tokens.prompt_per_sec` computed from counter deltas between polls; macOS `cpu.usage_pct` from the load-average fallback when `top -l 1 -n 0` is unavailable; `memory.usage_pct` computed from used and total; `models.quantization` and `models.context_length` inferred from the model filename; history buckets that averaged any estimated sample |
| `unavailable` | The source does not report it, or the target is offline | Ollama request-queue metrics (engine does not expose them); MLX runtime metrics such as token rates and KV cache; anything on an offline node or unreachable endpoint (null); `nvidia-smi` fields reported `[N/A]` |

Rules for consumers:

1. `null` in a snapshot always means `unavailable`; check `quality` before trusting any number.
2. Treat `estimated` rates as best-effort: they are valid for ranking and alerting, not for billing or SLA math.
3. Counter-derived rates are suppressed after an engine restart (the poller never reports a rate when a total goes backwards); expect a one-cycle gap in that case.
4. History buckets inherit the worst-of quality rule described under `/api/v1/history`.

## Version

Documented against the current implementation: server version string from `inframgt/__version__`, collector schema `inframgt.collector.v1`. Verify with `GET /api/v1/health`.
