# InfraMGT Telemetry API

Reference for consumers of the InfraMGT server API (`inframgt/server.py`) and node collector (`collector.py`). Intended consumers include Iron-Proxy (endpoint selection), Iron-Jarvis (model routing and live state), and any other read-only tooling.

## Conventions

1. Base URL: `http://<server-host>:8787`, where `8787` is the default `server.port`.
2. Versioning: all server API routes live under `/api/v1/`. Breaking changes would increment the version prefix.
3. Read-only HTTP methods:
   - **Central server (`inframgt/server.py`)**: supports `GET` and `HEAD` only (including `HEAD /api/v1/stream`, which returns `200` with headers only and `Content-Length: 0`). Every other HTTP method — `POST`, `PUT`, `DELETE`, `PATCH`, `OPTIONS`, `TRACE`, `PROPFIND`, `CONNECT`, etc. — checks `allowed_cidrs` first (`403 {"error": "forbidden"}`) and otherwise returns `405 {"error": "read-only"}` with `Allow: GET, HEAD`, `Connection: close`, and security headers.
   - **Node collector (`collector.py`)**: supports `GET` only. Every other method — including `HEAD`, `OPTIONS`, `POST`, `PUT`, `DELETE`, `PATCH`, `TRACE`, `PROPFIND`, etc. — checks `--allowed-cidrs` (`403`), then bearer auth (`401` with `WWW-Authenticate: Bearer`), then returns `405 {"error": "method not allowed"}` with `Allow: GET`, `Connection: close`, and security headers (`HEAD` sends an empty body).
4. Errors: every non-200 API response and malformed HTTP request returns JSON with a single `"error"` string key plus security headers (no stdlib HTML error pages). Static-route exception: when the `web/` UI files are not installed, `/`, `/app.js`, and `/styles.css` return `404 text/plain` (`web UI not installed`); unknown non-API paths return `404 {"error": "not found"}` and `/favicon.ico` returns `204`.
5. Caching:
   - JSON API responses carry `Cache-Control: no-store`.
   - Static dashboard files (`/`, `/app.js`, `/styles.css`, `/favicon.ico`) carry `Cache-Control: no-cache`.
   - SSE `/api/v1/stream` carries `Cache-Control: no-cache`, `Connection: close`, and `X-Accel-Buffering: no`.
6. Timestamps: all ISO-8601 timestamps (`generated_at`, `last_seen`, `collected_at`, and `/api/v1/health` `time`) are standardized compact UTC strings ending in `Z` (for example `2026-12-16T12:00:10Z`). Event `ts` and history point `ts` are integer Unix seconds.
7. Authentication & access control:
   - **Network-level (default)**: bind to a Tailscale IP (or `127.0.0.1` behind `tailscale serve`) and optionally configure `server.allowed_cidrs`. Clients outside every allowed CIDR receive `403 {"error": "forbidden"}` before auth or method checks run. An empty `allowed_cidrs` list allows all clients (the server logs a warning when binding non-loopback with empty `allowed_cidrs` and no `auth_token_env`).
   - **Optional bearer token (fail-closed)**: set `server.auth_token_env` to the **name** of an environment variable holding a bearer token. When omitted or `""`, token auth is disabled. When `server.auth_token_env` is non-empty and the referenced environment variable is unset or empty, the server **fails closed**: startup exits `1` and request auth rejects all protected calls with `401`.
   - When enabled, all `/api/*` routes **except `GET/HEAD /api/v1/health`** require either `Authorization: Bearer <token>` (case-insensitive `Bearer` scheme, trimmed, constant-time `hmac.compare_digest`) or `?token=<token>`. Missing or invalid credentials return `401 {"error": "unauthorized"}` with `WWW-Authenticate: Bearer`.
   - **Query-token redaction & security tradeoffs**: server logs redact `?token=` (and other sensitive query parameters such as `api_key`, `access_token`, `auth_token`, `secret`, `password`) to `***`. API consumers should always prefer `Authorization: Bearer <token>` over `?token=`. Browser `EventSource` cannot send custom headers, so the web UI supports an inline bearer-token sign-in form on `401` (stored in `sessionStorage`, with topbar **Sign out**), a one-time `?token=YOUR_TOKEN` URL bootstrap (immediately stripped via `history.replaceState`; `?token=` empty clears stored tokens), and `?token=` on the SSE stream URL. Because query strings can appear in reverse-proxy access logs or browser history before `replaceState`, pair token auth with Tailscale ACLs / `allowed_cidrs` and HTTPS proxies that redact query strings.
   - Static files (`/`, `/app.js`, `/styles.css`) and `/api/v1/health` stay auth-exempt (CIDR rules still apply).
8. Security headers: every server response — including JSON API routes, error responses, static assets, `/favicon.ico`, and SSE `/api/v1/stream` (`GET` and `HEAD`) — carries `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and strict `Content-Security-Policy` (`default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`). The `Server` header omits the Python runtime version (`inframgt/<version>`).
9. Outbound HTTP safety: the poller and engine adapters accept `http://` and `https://` target URLs only, disable HTTP redirects so `Authorization` headers cannot leak cross-origin, enforce a 4 MiB response size cap, and scrub embedded credentials/query secrets from URLs and error strings.
10. Static files: `/` serves `index.html`, `/app.js` and `/styles.css` serve the dashboard assets, and `/favicon.ico` returns `204`. API clients should use `/api/v1/`.

## Common objects

### Quality map

Snapshots carry a `quality` object mapping dotted metric paths to one of `measured`, `estimated`, `unavailable`. Rules (implemented in `inframgt/models.py`):

1. A null, missing, or non-finite value is always `unavailable`.
2. A present value with an explicit `estimated` source entry is `estimated`. Typical sources: token rates derived from cumulative counter deltas, macOS CPU usage from the load-average fallback when `top` is unavailable, derived `memory.usage_pct` (Linux/macOS), and name-inferred model metadata.
3. A present value with no source entry is `measured`.
4. Model metadata paths `models.quantization` and `models.context_length` are `estimated` when inferred from model filenames/IDs and `measured` when reported directly by the engine.

The UI marks `estimated` values with a unified `~` prefix (plus provenance chips on endpoint detail cells and `~est` markers on history charts) and renders `unavailable` values as `n/a`. API consumers should treat `estimated` values as directional, not exact.

### Endpoint snapshot

Full form, returned by `GET /api/v1/endpoints/{id}` and inside the `endpoints` array of `GET /api/v1/endpoints`:

| Field | Type | Notes |
|---|---|---|
| `id` | string | Config id |
| `name` | string | Config name, defaults to id |
| `engine` | string | Configured engine: `auto`, `omlx`, `mlx`, `tensorfold`, `vllm`, `ollama`, `llamacpp`, `openai` |
| `detected_engine` | string or null | Engine actually detected when `engine` is `auto`; cached across polls and cleared for re-probing after 2 consecutive poll failures |
| `base_url` | string | Configured base URL (scrubbed of embedded userinfo and sensitive query params) |
| `nodes` | string[] | Deduplicated node ids this endpoint runs on (normalized from `node` and/or `nodes` in config) |
| `reachable` | boolean | Last poll succeeded |
| `error` | string or null | Last poll error, classified and scrubbed (`timed out`, `connection refused`, `HTTP 404`, `invalid JSON`, `response too large`, ...) |
| `latency_ms` | number or null | Last successful poll latency in milliseconds |
| `last_seen` | string or null | Compact UTC `Z` timestamp of last successful poll |
| `capabilities` | string[] | Capability strings emitted by adapters: subset of `models.loaded`, `models.available`, `requests`, `tokens`, `metrics`, `metrics.kv_cache` |
| `models_loaded` | object[] | Model objects with `state` (see below) |
| `models_available` | object[] | Model objects without `state` |
| `requests` | object | `active`, `queued`, `max_concurrency`, `total_completed`, `failed`; each number or null |
| `tokens` | object | `prompt_per_sec`, `generation_per_sec`, `total_prompt`, `total_generation`; each number or null |
| `metrics` | object | `gpu_memory_used_bytes`, `gpu_utilization_pct`, `memory_used_bytes`, `kv_cache_usage`; each number or null (`kv_cache_usage` is 0..100) |
| `quality` | object | Quality map over the 13 numeric paths above plus `models.quantization` and `models.context_length` |
| `notes` | string[] | Free-text probe notes |

Summary form: `GET /api/v1/overview` and `GET /api/v1/nodes/{id}` return endpoint summaries where `models_available` is replaced by `models_available_count` (integer).

An unreachable endpoint reports nothing: `requests`, `tokens`, and `metrics` are all-null objects, `models_loaded`, `models_available`, and `capabilities` are empty, and `error` carries the reason. Before the first poll finishes at startup, configured targets are pre-seeded with `reachable: false` and `notes: ["awaiting initial poll"]` so detail routes do not return spurious `404`s.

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

`quantization`, `context_length`, and `size_bytes` may be null; `state` is emitted by adapters as `"loaded"` (treat as opaque) and appears only in `models_loaded`. Available models share the same shape without `state`.

`GET /api/v1/models` returns the deduplicated cross-endpoint aggregate:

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

Aggregate metadata fields take the first non-null value across endpoints; entries are sorted by `id` and include only reachable endpoints.

### Node snapshot

As returned inside `nodes` arrays:

| Field | Type | Notes |
|---|---|---|
| `id` | string | Config id |
| `name` | string | Config name, defaults to id |
| `role` | string | Config role, for example `primary` or `worker` |
| `url` | string | Collector base URL (scrubbed of embedded userinfo and sensitive query params) |
| `online` | boolean | Last poll succeeded |
| `error` | string or null | Last poll error (classified and scrubbed) |
| `latency_ms` | number or null | Last successful poll latency in milliseconds |
| `last_seen` | string or null | Compact UTC `Z` timestamp of last successful poll |
| `collected_at` | string or null | Collector-side UTC `Z` timestamp from the snapshot payload |
| `hostname` | string or null | Collector hostname |
| `os` | object | `{name, version}`, each string or null |
| `uptime_s` | number or null | Host uptime in seconds |
| `cpu` | object | `{model, cores, usage_pct, load_1m}` |
| `memory` | object | `{total_bytes, used_bytes, available_bytes, usage_pct}`, each number or null |
| `gpus` | object[] | `{index, name, vendor, memory_total_bytes, memory_used_bytes, utilization_pct, temperature_c, power_w, power_limit_w, fan_pct}` |
| `disks` | object[] | `{mount, total_bytes, used_bytes}` |
| `quality` | object | Quality map: `cpu.usage_pct`, `cpu.load_1m`, `memory.*`, `uptime_s`, `gpus.<i>.<field>`, `disks.<i>.<field>` |
| `notes` | string[] | Collector notes (for example `nvidia-smi not available`) |
| `endpoints` | string[] | Deduplicated ids of endpoints bound to this node by config |

An offline node preserves identity fields (`id`, `name`, `role`, `url`, `last_seen`) and reports `online: false`, its classified `error`, and nulls or empty arrays for telemetry.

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

`kind` is one of `node.online`, `node.offline`, `endpoint.online`, `endpoint.unreachable`. `severity` is `info` or `error`. Events record transitions only: a healthy initial poll emits none, and no event repeats while a target stays in the same state. On server restart with history enabled, recent persisted events (up to 200) are reloaded into memory.

### Overview object

`GET /api/v1/overview` and every SSE `state` event return this shape:

```json
{
  "generated_at": "2026-12-16T12:00:10Z",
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

- `nodes` is the full node snapshot array; `endpoints` is summary-form; `events` is the last 20 in-memory events.
- `summary.requests.active` and `summary.requests.queued` are integers (or `null` when no endpoint reports the metric).
- `summary.tokens.generation_per_sec` and `prompt_per_sec` are numbers rounded to 3 decimals (or `null` when unreported).
- `summary.events_24h` counts events in the trailing 24 hours from SQLite when history is enabled, else from the in-memory ring.

### Status values

Computed in `inframgt/poller.py`:

| Status | Derivation |
|---|---|
| `idle` | No nodes and no endpoints configured, or before the first poll cycle completes |
| `nominal` | All configured nodes online and all endpoints reachable |
| `outage` | Zero nodes online and zero endpoints reachable |
| `degraded` | Everything else |

## Endpoint reference

### GET /api/v1/health

Liveness and runtime metadata for the central server.

```json
{
  "status": "ok",
  "version": "0.1.0",
  "time": "2026-12-16T12:00:10Z",
  "uptime_s": 84512.372,
  "history_enabled": true,
  "last_poll_age_s": 3.412
}
```

- `history_enabled` reflects whether SQLite history is active (`false` when `history.enabled: false` or `--no-history` is used).
- `last_poll_age_s` is seconds since the last completed poll cycle, or `null` before the first poll finishes.
- This is the **only** `/api/*` server route exempt from bearer token auth (`server.auth_token_env`); `server.allowed_cidrs` still applies.

### GET /api/v1/overview

Single-call state of the fleet. Response: the overview object above. Also the SSE `state` event payload format.

### GET /api/v1/nodes

```json
{
  "generated_at": "2026-12-16T12:00:10Z",
  "nodes": []
}
```

`nodes` is the full node snapshot array (one object per configured node).

### GET /api/v1/nodes/{id}

Path parameter is the URL-escaped node id.

```json
{
  "generated_at": "2026-12-16T12:00:10Z",
  "node": {},
  "endpoints": []
}
```

`node` is the full node snapshot; `endpoints` is the summary-form list of endpoints bound to this node. Errors: `404 {"error": "not found"}` for an unknown id.

### GET /api/v1/endpoints

```json
{
  "generated_at": "2026-12-16T12:00:10Z",
  "endpoints": []
}
```

`endpoints` is the full endpoint snapshot array, including `models_available`.

### GET /api/v1/endpoints/{id}

```json
{
  "generated_at": "2026-12-16T12:00:10Z",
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
    "last_seen": "2026-12-16T12:00:10Z",
    "capabilities": ["models.loaded", "models.available", "requests", "tokens", "metrics", "metrics.kv_cache"],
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
  "generated_at": "2026-12-16T12:00:10Z",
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

### GET /api/v1/history

Query parameters:

| Parameter | Required | Rules |
|---|---|---|
| `target` | yes | `node:<id>` or `endpoint:<id>` |
| `metric` | yes | Must match the target type (anchored fullmatch). Node metrics: `cpu.usage_pct`, `cpu.load_1m`, `uptime_s`, `memory.used_bytes`, `memory.total_bytes`, `memory.available_bytes`, `memory.usage_pct`, `disks.<n>.total_bytes`, `disks.<n>.used_bytes`, `gpus.<n>.memory_total_bytes`, `gpus.<n>.memory_used_bytes`, `gpus.<n>.utilization_pct`, `gpus.<n>.temperature_c`, `gpus.<n>.power_w`, `gpus.<n>.power_limit_w`, `gpus.<n>.fan_pct`. Endpoint metrics: `requests.active`, `requests.queued`, `requests.max_concurrency`, `requests.total_completed`, `requests.failed`, `tokens.prompt_per_sec`, `tokens.generation_per_sec`, `tokens.total_prompt`, `tokens.total_generation`, `metrics.gpu_memory_used_bytes`, `metrics.gpu_utilization_pct`, `metrics.memory_used_bytes`, `metrics.kv_cache_usage` |
| `window` | no | Seconds of trailing history, integer, `60` to `604800` (7 days). Default `3600` |
| `step` | no | Bucket size in seconds, integer, at least `5`. Enforces a hard `max_points=300` cap: an explicit small `step` is clamped upward automatically so returned points never exceed 300. When omitted, raw points are returned if `<= 300` samples exist in the window, otherwise bucketed in SQL down to `<= 300` points |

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

`points` is ascending in time and strictly capped at `300` points (`max_points=300`). Bucketing and quality rollup run in SQL (`GROUP BY`): `v` is the bucket mean (rounded to 6 decimals), and bucket `q` is `estimated` if any member is `estimated`, else `measured` if any member is `measured`, else the fallback member quality. With history disabled (`history.enabled: false` or `--no-history`), `points` is empty.

Errors:
- `400 {"error": "target must be 'node:<id>' or 'endpoint:<id>'"}`
- `400 {"error": "unknown target"}` (target id is neither in the current state pool nor in server config)
- `400 {"error": "invalid metric for target type"}`
- `400 {"error": "window must be an integer"}`
- `400 {"error": "window must be between 60 and 604800 seconds"}`
- `400 {"error": "step must be an integer"}`
- `400 {"error": "step must be at least 5 seconds"}`

### GET /api/v1/events

Query parameters: `since` (optional Unix seconds; returns events with `ts >= since`), `limit` (optional integer, clamped to `1..500`, default `50`).

When history is enabled, reads persisted events from SQLite. When history is disabled (`history.enabled: false` or `--no-history`) — or if the SQLite query fails — falls back to the in-memory transition ring (filtered by `since` and capped to `limit`, up to the 200 most recent transitions).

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

Returns a sanitized copy of the running configuration:
- Strips keys starting with `_` and literal-secret keys (`api_key`, `token`, `api_key_value`, `token_value`, `password`, `secret`, `authorization`, `bearer`, `auth_token`, `access_token`, `x_api_key`, `x-api-key`, `refresh_token`, `client_secret`, `private_key`).
- Scrubs embedded URL credentials (`user:pass@` -> `***@`) and sensitive query parameters (`?api_key=...` -> `?api_key=***`) in `url`, `base_url`, and `*_url` fields.
- Keeps environment variable **names** (`auth_token_env`, `token_env`, `api_key_env`); secret values never appear.

```json
{
  "config": {
    "server": {
      "host": "127.0.0.1",
      "port": 8787,
      "allowed_cidrs": ["127.0.0.1/32", "::1/128", "100.64.0.0/10"],
      "auto_discover": true,
      "auth_token_env": ""
    },
    "poll": {"interval_s": 10, "timeout_s": 4},
    "history": {"enabled": true, "db_path": "data/inframgt.db", "retention_days": 14},
    "nodes": [],
    "endpoints": []
  }
}
```

### GET /api/v1/stream (and HEAD /api/v1/stream)

Server-Sent Events feed of live fleet state.

1. Response headers: `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `Connection: close`, `X-Accel-Buffering: no`, plus all security headers (`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, strict `Content-Security-Policy`).
2. `HEAD /api/v1/stream` returns `200` with those same headers and `Content-Length: 0` (headers-only, does not allocate a subscriber slot).
3. On `GET`, the server immediately sends one `state` event whose `data` is the full overview object as compact single-line JSON.
4. After each completed poll cycle, a new `state` event is pushed.
5. Every 15 seconds of inactivity, the server writes a keepalive comment: `: ping`.
6. No event ids are issued. On disconnect, reconnect to receive a fresh full `state` event. On graceful shutdown (`SIGTERM` / `SIGINT`), the server wakes and closes open stream connections cleanly.

```text
event: state
data: {"generated_at":"2026-12-16T12:00:10Z","status":"nominal","summary":{},"nodes":[],"endpoints":[],"events":[]}

: ping
```

Errors:
- `403 {"error": "forbidden"}` if the client IP is outside `server.allowed_cidrs`.
- `401 {"error": "unauthorized"}` with `WWW-Authenticate: Bearer` when token auth is enabled (`server.auth_token_env`) and neither `Authorization: Bearer` nor `?token=` is valid.
- `503 {"error": "too many stream subscribers"}` when the active SSE subscriber cap (`64`) is reached.

## Collector contract

The node collector (`collector.py` / `inframgt-collector`) is a standalone HTTP/1.1 server exposing two `GET` routes: `/v1/snapshot` and `/health`.

- **Methods**: `GET` only. Every other method — including `HEAD`, `OPTIONS`, `POST`, `PUT`, `DELETE`, `PATCH`, `TRACE`, `PROPFIND`, etc. — enforces `--allowed-cidrs` (`403`) and bearer auth (`401` with `WWW-Authenticate: Bearer`) **first**, then returns `405 {"error": "method not allowed"}` with `Allow: GET`, `Connection: close`, and security headers (`HEAD` sends an empty body). Malformed HTTP requests return JSON errors with security headers.
- **Security headers**: every response (including `401`, `403`, `404`, `405`, `500`, `503`) carries `Content-Type: application/json; charset=utf-8`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, and `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`. The `Server` header is `InfraMGT-Collector/<version>` (no Python version).
- **Concurrency & caching**: single-flight TTL snapshot cache defaults to `1.5s` (`--cache-ttl`, `0` disables) so concurrent scrapes never stampede hardware probes. Concurrency is bounded (`max_workers=16`); saturating the cap returns `503 {"error": "server busy"}` with `Retry-After: 1` and security headers. Request socket timeout is `5s`.
- **Bind address & Tailscale**: `--bind` defaults to `127.0.0.1` (IPv4 or IPv6 supported). `--tailscale` auto-detects the node's Tailscale IPv4 via `tailscale ip -4` and **fails fast (exits `1`)** if unavailable so service managers retry at boot; pass `--tailscale-fallback` alongside `--tailscale` to fall back to `127.0.0.1` with a warning. `--bind` and `--tailscale` are mutually exclusive. Binding non-loopback without `--token-env` prints a warning to stderr.
- **Tailscale CLI lookup order** (shared by both collector and central server): `PATH`, then on macOS `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, `/usr/local/bin/tailscale`, and `/opt/homebrew/bin/tailscale`; on Windows `C:\Program Files\Tailscale\tailscale.exe` and `C:\Program Files (x86)\Tailscale\tailscale.exe`; on Linux `/usr/bin/tailscale` and `/usr/local/bin/tailscale`.
- **Authentication (fail-closed) & CIDR allowlist**:
  - Without `--token-env`, auth is disabled.
  - With `--token-env NAME`, the collector **fails closed** (exits `1`) if `NAME` is empty or the environment variable is unset/empty.
  - When enabled, **both `GET /v1/snapshot` and `GET /health` require `Authorization: Bearer <token>`** (case-insensitive `Bearer` scheme, whitespace-trimmed, constant-time `hmac.compare_digest`), unlike the central server where `GET /api/v1/health` is auth-exempt. Missing or wrong credentials return `401 {"error": "unauthorized"}` with `WWW-Authenticate: Bearer`.
  - Optional `--allowed-cidrs CIDR[,CIDR...]` restricts client IPs (including IPv4-mapped IPv6); non-matching clients get `403 {"error": "forbidden"}`.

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

### GET /health

Returns `{"status": "ok", "node_id": "...", "time": "2026-12-16T12:00:10Z"}`. Requires `Authorization: Bearer <token>` when `--token-env` is configured and passes `--allowed-cidrs` first.

### Alternate collector field notes

1. `schema` must be `inframgt.collector.v1` (the server does not hard-fail on other values, but the contract is versioned by it).
2. `node_id` echoes `--node-id` (the server uses its configured node `id` for identity).
3. Platform probes fail soft: unavailable values are `null` with quality `"unavailable"`.
4. Quality paths are dotted: `cpu.usage_pct`, `cpu.load_1m`, `memory.used_bytes`, `memory.total_bytes`, `memory.available_bytes`, `memory.usage_pct`, `uptime_s`, `gpus.<i>.<field>` (`memory_total_bytes`, `memory_used_bytes`, `utilization_pct`, `temperature_c`, `power_w`, `power_limit_w`, `fan_pct`), `disks.<i>.total_bytes`, `disks.<i>.used_bytes`.
5. Derived values are marked `estimated`: for example macOS `cpu.usage_pct` from the load-average fallback (when `top -l 2 -n 0` and `top -l 1 -n 0` both fail), or `memory.usage_pct` derived from `used/total` on Linux/macOS.
6. `gpus[].vendor` is `nvidia`, `apple`, `amd`, or `intel`: NVIDIA via `nvidia-smi` on Windows/Linux; macOS via `ioreg` (`PerformanceStatistics`, vendor inferred from model name; Apple Silicon leaves `memory_total_bytes`, `temperature_c`, `power_w`, `power_limit_w`, and `fan_pct` null); Linux AMD via `/sys/class/drm/card*/device/hwmon/hwmon*` (VRAM, utilization, temp, `power1_average`/`power1_input`, `power1_cap`, `pwm1`/`pwm1_max` fan %, appended with non-colliding indices on hybrid systems).
7. `disks` includes all fixed local drives on Windows and `/` on Linux/macOS, plus any extra mount paths passed via `--disk-path` or `INFRAMGT_DISK_PATHS`.
8. The collector reads aggregate hardware counters only (never user files, process arguments, prompts, or secrets). Non-fatal probe issues go in `notes`.

## CLI reference

### Central server (`python -m inframgt` / `inframgt`)

| Flag | Default | Behavior |
|---|---|---|
| `--config PATH` | `INFRAMGT_CONFIG` or `./config.json` | Config file path. Missing file is auto-created with defaults on normal run (not on `--check`). |
| `--host HOST` | `server.host` | Bind host override (validated non-empty). Always overrides `--tailscale` without probing Tailscale, on both `--init` and normal runs. |
| `--port PORT` | `server.port` | Bind port override (`0..65535`). Honored on both `--init` and normal runs. |
| `--tailscale` | off | Bind to detected Tailscale IPv4 (`exits 1` if unavailable; overridden by `--host`). |
| `--init` | off | Write starter config seeded by local auto-discovery and exit; never overwrites an existing file. Honors `--config`, `--host`, `--port`, `--tailscale`. |
| `--check` | off | Dry-run validation: loads config without auto-creating a missing file, runs one poll cycle without writing to SQLite, prints a plain-text summary, and exits. |
| `--no-history` | off | Disable SQLite history DB for this run (also reflected as `history_enabled: false` in `/api/v1/health` and `config.history.enabled: false`). |
| `--log-level LEVEL` | `INFO` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. |
| `--version` | — | Print `inframgt <version>` and exit. |

### Node collector (`python collector.py` / `inframgt-collector`)

Top-level flags: `--version` (prints `inframgt-collector <version>`), `-v` / `--verbose` (enable verbose stderr logging; also accepted after `serve` or `once`).

Subcommand `serve`:

| Flag | Default | Behavior |
|---|---|---|
| `--bind ADDR` | `127.0.0.1` | Bind IPv4 or IPv6 address (mutually exclusive with `--tailscale`). |
| `--tailscale` | off | Bind to detected Tailscale IPv4; exits `1` if unavailable unless `--tailscale-fallback` is also passed. |
| `--tailscale-fallback` | off | With `--tailscale`, fall back to `127.0.0.1` with a warning instead of exiting `1`. |
| `--port PORT` | `8788` | Listen TCP port (`0..65535`). |
| `--node-id ID` | hostname | `node_id` echoed in snapshots and `/health`. |
| `--token-env NAME` | none | Environment variable name holding a bearer token; fails closed (exits `1`) if unset or empty. |
| `--allowed-cidrs CIDR[,CIDR...]` | none | Allowed client CIDR(s), comma-separated or repeatable. |
| `--disk-path PATH` | none | Repeatable extra disk mount path to include (also read from `INFRAMGT_DISK_PATHS`). |
| `--cache-ttl SECONDS` | `1.5` | Single-flight snapshot cache TTL in seconds (`0` disables caching). |
| `-v`, `--verbose` | off | Enable verbose request/error logging to stderr (query strings and `Authorization` headers are never logged). |

Subcommand `once`: prints one snapshot JSON to stdout and exits (`--node-id ID`, repeatable `--disk-path PATH`, `-v`/`--verbose`).

## Integration guidance

### Token auth

When `server.auth_token_env` is configured (non-empty), send `Authorization: Bearer <token>` on every API request (prefer headers over `?token=` in programmatic clients to keep tokens out of proxy access logs). Requests without a valid token receive `401 {"error": "unauthorized"}` with `WWW-Authenticate: Bearer`. `/api/v1/health` remains open for liveness checks. The examples below omit the header for brevity.

### Iron-Proxy: pick an endpoint with capacity

1. `GET /api/v1/overview`.
2. Reject the whole fleet early if `overview["status"]` is `"outage"` or `"idle"`.
3. For each candidate endpoint, require `reachable: true`.
4. Require at least one backing node online: intersect the endpoint's `nodes` array with online node ids from `overview["nodes"]`.
5. Require capacity: `requests.active` is not null and `requests.active < requests.max_concurrency`. Prefer endpoints with `requests.queued == 0`.
6. Rank by throughput: prefer `tokens.generation_per_sec` with quality `measured`; treat `estimated` as a directional tiebreaker. A null rate with quality `unavailable` means the engine does not report it.
7. Route to the best candidate; re-read overview or subscribe to `/api/v1/stream` and cache the latest `state` payload instead of polling.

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
4. `GET /api/v1/stream` (`EventSource`) for live state instead of polling: each `state` event carries the full overview.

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
| `measured` | Reported directly by the source at sample time | GPU temperature and power from `nvidia-smi` or amdgpu sysfs; `requests.active` from vLLM Prometheus metrics; `cpu.load_1m` from the OS; engine-reported `total_prompt`/`total_generation` counters; macOS CPU from `top -l 2 -n 0`; disk usage from the OS |
| `estimated` | Derived by InfraMGT or the collector; directional, not exact | `tokens.generation_per_sec` and `tokens.prompt_per_sec` computed from counter deltas between polls; macOS `cpu.usage_pct` from the load-average fallback when `top` is unavailable; `memory.usage_pct` computed from `used`/`total`; `models.quantization` and `models.context_length` inferred from model names; history buckets that averaged any estimated sample |
| `unavailable` | The source does not report it, or the target is offline | Ollama request-queue metrics (engine does not expose them); MLX runtime metrics such as token rates and KV cache; anything on an offline node or unreachable endpoint (`null`); `nvidia-smi` fields reported `[N/A]` |

Rules for consumers:

1. `null` in a snapshot always means `unavailable`; check `quality` before trusting any number.
2. Treat `estimated` rates as best-effort: valid for ranking and alerting, not for billing or SLA math.
3. Counter-derived rates are suppressed after an engine restart (when cumulative totals go backwards) and baselines are cleared on outage so recovery never emits bogus cross-outage rates; expect a one-cycle gap in those cases.
4. History buckets inherit the worst-of quality rule described under `GET /api/v1/history`.

## Version

Documented against the current implementation: server version string from `inframgt.__version__` (`inframgt/__init__.py`), collector schema `inframgt.collector.v1`. Verify at runtime with `GET /api/v1/health`.
