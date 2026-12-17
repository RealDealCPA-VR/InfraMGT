# InfraMGT

InfraMGT is a lightweight, self-hosted AI infrastructure monitoring dashboard. It gives a unified real-time view of physical compute nodes and local inference endpoints across a Tailscale network. It has zero third-party dependencies, runs on the Python 3.10+ standard library, and is read-only by design. A small collector runs on each compute node. A central server polls the collectors and the inference engines, stores samples in SQLite, and serves a JSON API, an SSE stream and a static dashboard on one port. The browser opens the dashboard over Tailscale.

## What it does

1. Automatic model discovery: loaded and available models per endpoint, plus a cross-endpoint aggregate.
2. Endpoint health: reachability, last error (classified), poll latency, last seen.
3. Hardware telemetry from each node: CPU, memory, disk, and GPU utilization, VRAM, temperature, power and fan speed.
4. Loaded and available models, with quantization and context capacity.
5. Request state: active, queued, max concurrency, completed and failed counters.
6. Token throughput: prompt and generation per second, plus cumulative counters.
7. KV cache and memory utilization.
8. Errors: classified per endpoint and per node.
9. Historical usage: queryable windows for any node or endpoint metric.
10. Event transitions: nodes and endpoints going online, offline or unreachable, persisted and streamed.

## Architecture

Two roles, one process each:

1. The node collector (`collector.py`) runs on each physical node and serves hardware telemetry over HTTP. It reports aggregate CPU, memory, disk and GPU counters only.
2. The central server (`python -m inframgt`) polls collectors and inference engines, persists samples to SQLite, and serves the JSON API, the SSE stream and the static dashboard (port 8787 by default).
3. The browser opens the dashboard over Tailscale. Nothing is exposed publicly.

Physical nodes and logical endpoints are different things:

1. A node is a physical machine running `collector.py`. It is configured under `nodes[]` and referenced by `id`.
2. An endpoint is a logical inference service: Ollama, vLLM, llama.cpp, MLX, oMLX, TensorFold or any OpenAI-compatible server. It is configured under `endpoints[]`.
3. An endpoint binds to nodes with `node` (a single string, normalized to a list) or `nodes` (a list). A distributed endpoint lists several nodes. An endpoint with no `nodes` entry is unbound and stands alone.

```
                Tailscale network (100.x.y.z)

   physical nodes                        logical endpoints
  +---------------+                     +-------------------+
  | workstation   |                     | ollama   :11434   |
  | collector.py  |                     | vllm     :8000    |
  | :8788         |                     | mlx/omlx :8000    |
  +-------+-------+                     +---------+---------+
          |                                       |
          | GET /v1/snapshot                      | GET /v1/models, /metrics,
          | (hardware only)                       | /slots, /api/ps, ...
          |                                       |
          +-------------------+   +---------------+
                              |   |
                     +--------+---+--------+
                     | monitoring host     |
                     | python -m inframgt  |
                     | poll -> SQLite      |
                     | :8787 JSON + SSE    |
                     | + static dashboard  |
                     +---------+-----------+
                               |
               +---------------+----------------+
               |                                |
        browser dashboard          Iron-Proxy / Iron-Jarvis
        (GET /)                    (GET /api/v1/...)
```

## Dashboard

The frontend is a dark, calm "InfraMGT · Inference fabric" cockpit. No external assets, no inline scripts or styles, no eval: strict CSP, vanilla ES2020, same-origin only.

1. Hero fleet status: a single headline ("All systems nominal", "Degraded capacity", "Fleet outage", "Idle") with a live connection indicator and updated clock.
2. KPI strip: nodes online, endpoints healthy, models loaded and available, active and queued requests, token throughput, events in the trailing 24 hours.
3. Topology view: physical nodes on the left, the monitoring hub in the center, logical endpoints on the right, connected by animated SVG links. Items are clickable and open the matching detail view.
4. Endpoints and Nodes views: keyed expandable cards (expansion, focus and scroll survive every state tick) with sparklines fed by the history API and provenance chips on each detail cell.
5. Models table with a text filter across the cross-endpoint aggregate.
6. Activity rail: persisted state transitions from `GET /api/v1/events`, last 24 hours.
7. Live updates over SSE (`/api/v1/stream`) with automatic reconnect; a paused state is shown while the connection is down instead of silently stale data.

## Supported engines

1. Ollama (native API). Probes `/api/version`, `/api/tags` and `/api/ps`. Discovers running and available models with quantization. Ollama exposes no request-queue or token metrics, so `requests.*` and `tokens.*` stay unavailable.
2. vLLM. Reads `/v1/models` plus the Prometheus `/metrics` endpoint (`vllm:*` metric names, summed across label series). Measures active and queued requests, max concurrency, completed and failed request counters, prompt and generation token counters, GPU memory and KV cache usage.
3. llama.cpp. Reads `/props`, `/health`, `/slots` and `/v1/models`, plus optional Prometheus `/metrics` (`llamacpp:*` or bare metric names). Measures active slots and max concurrency. Token per-second rates come from explicit rate gauges when present (measured). Quantization and context length are inferred from the model filename and marked estimated.
4. MLX (mlx-lm). OpenAI-compatible. No stats endpoint exists, so the served model is treated as loaded, and requests, tokens and runtime metrics stay unavailable.
5. oMLX. OpenAI-compatible with optional `/v1/models/status` or `/status` probes and optional Prometheus metrics. A 404 on a probe never marks the endpoint unreachable once `/v1/models` succeeded.
6. TensorFold. OpenAI-compatible with optional Prometheus `/metrics`. Engine-specific metric names (`tensorfold_*`) are best-effort suffix matches and may change between versions.
7. Generic OpenAI-compatible (LM Studio, KoboldCpp, LocalAI, ...). Requires `/v1/models` only. `/metrics` and `/health` are optional probes whose failure is ignored once `/v1/models` succeeded.
8. auto. Signature probes run in a fixed order (Ollama, then vLLM, then llama.cpp, then OpenAI-compatible with `owned_by`/id sniffing for omlx, tensorfold and mlx) within the timeout budget. Probe responses are reused, and the detected engine is cached, so later polls skip detection.

KV cache usage is stored as a percentage 0..100. Engines that report a 0..1 fraction are converted.

## Metric provenance

Every numeric metric carries a quality: `measured`, `estimated` or `unavailable`. The rules:

1. null always means unavailable. There are no placeholder values.
2. Values reported directly by the engine are measured.
3. Token per-second rates: an explicit rate gauge (llama.cpp) is measured. Otherwise the poller computes the rate from cumulative counter deltas between polls and marks it estimated. A rate is never fabricated after an engine restart, when the total went backwards.
4. Quantization and context length inferred from model names or filenames are estimated.
5. The node collector marks OS-derived values accordingly: Linux and Windows CPU usage is measured from counter deltas; macOS CPU usage is estimated from load average; `memory.usage_pct` is estimated when derived rather than reported.
6. The UI prefixes estimated values with `~` or `≈` depending on the view (with a tooltip) and shows unavailable values as `n/a`. Detail cells carry an explicit provenance chip. History buckets roll quality up: estimated wins over measured, measured over the raw member quality.

## Telemetry API

| Route | Returns |
|---|---|
| `GET /api/v1/health` | Server liveness, version, uptime. |
| `GET /api/v1/overview` | Full fleet state: summary, nodes, endpoint summaries, last 20 events. Also the SSE payload. |
| `GET /api/v1/nodes` | All node snapshots. |
| `GET /api/v1/nodes/{id}` | One node snapshot plus its bound endpoints. |
| `GET /api/v1/endpoints` | All endpoint snapshots (full form). |
| `GET /api/v1/endpoints/{id}` | One endpoint snapshot. |
| `GET /api/v1/models` | Cross-endpoint model aggregate. |
| `GET /api/v1/history` | Bucketed time series for `node:<id>` or `endpoint:<id>` metrics. |
| `GET /api/v1/events` | Persisted state transitions, `since` and `limit` params. |
| `GET /api/v1/config` | Sanitized running configuration. |
| `GET /api/v1/stream` | Server-sent events; each `state` event carries the overview. |
| `GET /v1/snapshot` | Collector: hardware telemetry for one node. |

See `API.md` for the full contract, response shapes and integration examples for Iron-Proxy (model routing) and Iron-Jarvis (resource allocation), which consume `/api/v1/overview`, `/api/v1/models`, `/api/v1/endpoints` and `/api/v1/stream`.

## Quick start

1. On each compute node: `python collector.py serve --bind <tailscale-ip> --port 8788 --node-id workstation`. Add `--token-env INFRAMGT_NODE_TOKEN` to require a bearer token read from that environment variable (optional).
2. On the monitoring host: copy `example.config.json` to `config.json` and edit the node URLs and endpoint base_urls.
3. Start the server: `python -m inframgt --config config.json`.
4. Open `http://<tailscale-ip>:8787/`.

Server flags:

1. `--config PATH` sets the config file. Without it, resolution order is the `INFRAMGT_CONFIG` environment variable, then `./config.json`. A missing file is created with defaults and logged.
2. `--host` and `--port` override `server.host` and `server.port` from the config.
3. `--no-history` disables the history database for this run.
4. `--version` prints the version.

The collector binds to `127.0.0.1` by default. Pass `--bind` with your Tailscale IP (100.x.y.z) for network access.

## Configuration reference

The config is a JSON file. Defaults:

| Key | Default | Notes |
|---|---|---|
| server.host | 127.0.0.1 | Bind address. Use your Tailscale IP for network access. |
| server.port | 8787 | Bind port. |
| server.allowed_cidrs | [] | Empty allows all clients. Example: `["100.64.0.0/10"]` for Tailscale. Non-matching clients get 403. |
| poll.interval_s | 10 | Seconds between poll cycles. Minimum 0.1. |
| poll.timeout_s | 4 | Per-request timeout in seconds. Minimum 0.1. |
| history.enabled | true | Set to false, or run with `--no-history`, to disable. |
| history.db_path | data/inframgt.db | Relative paths resolve against the config file directory. |
| history.retention_days | 14 | Samples and events older than this are pruned. |

`nodes[]` entries: `id` (required, unique), `name` (default: id), `url` (required, collector base URL), `token_env` (default: "", the NAME of an environment variable holding an optional bearer token), `role` (default: "", free-form label such as "primary" or "worker").

`endpoints[]` entries: `id` (required, unique), `name` (default: id), `engine` (default: "auto"), `base_url` (required), `api_key_env` (default: "", the NAME of an environment variable holding an API key), and `node` (single string) or `nodes` (list of node ids). A single `node` string is normalized to a `nodes` list on load. Referencing an unknown node id logs a warning.

Engine values: `auto`, `omlx`, `mlx`, `tensorfold`, `vllm`, `ollama`, `llamacpp`, `openai`. Unknown engine values are treated as `auto` with a warning.

Secrets: `token_env` and `api_key_env` are environment variable NAMES, never stored secret values. Values are resolved at poll time and sent only to the configured origin. `GET /api/v1/config` returns a sanitized copy of the config: internal keys and literal-secret keys are stripped, environment variable names are kept.

## Privacy, security and read-only guarantee

1. The server accepts GET and HEAD only. POST, PUT, DELETE, PATCH and OPTIONS return 405 `{"error": "read-only"}`.
2. There is no API auth on the server. Access control is network-level: Tailscale plus the optional `allowed_cidrs` list. Non-matching clients get 403 `{"error": "forbidden"}`.
3. Nothing user-facing is collected. No prompts, responses, API keys or token values are ever stored, logged or returned. Error strings are scrubbed of credentials and URLs.
4. Tokens and API keys are read from the environment by name at poll time and sent only as a Bearer header to the configured origin.
5. Static responses carry a strict CSP plus `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. API responses are `Cache-Control: no-store`.
6. Bind the server and the collector to Tailscale IPs, or put a firewall in front. Never expose either to the public internet.
7. The collector never reads user files, prompts, process arguments or secrets. It reports aggregate hardware counters only.

## History

1. Samples and events live in a SQLite file at `history.db_path`. WAL journal mode, synchronous NORMAL.
2. Retention pruning runs on the first poll and then at most hourly. Samples and events older than `retention_days` are deleted.
3. `GET /api/v1/history` takes a `window` (60 to 604800 seconds) and a `step` (minimum 5 seconds; the default is derived so a response stays under 300 points).
4. Raw points beyond 300 per response are bucket-averaged. A bucket's quality is `estimated` if any member is estimated, else `measured` if any member is measured.
5. History disabled by config or `--no-history` makes every store call a no-op; history endpoints return empty results.

## UI preview

A local demo and preview harness lives in `.preview/` (gitignored, not committed). It runs the real collector on this machine plus mock engines and nodes, seeds synthetic history, and serves the real dashboard from `web/` so frontend edits show on refresh.

1. Run `python .preview/preview.py`. It listens on `http://127.0.0.1:8797`.
2. The harness is local-only and is never part of the published tree.

No screenshots are included in this repository.

## Deployment examples

See `deploy/README.md` for Linux systemd, Windows Task Scheduler, macOS launchd and Tailscale binding notes. Ready-made unit files: `deploy/node-collector.service` and `deploy/inframgt.service`.

## Testing

1. `python -m unittest discover -s tests -p "test_*.py" -v` runs all 91 tests: collector, adapters, backend and integration suites.
2. The individual suites can be run directly: `python tests/test_collector.py -v`, `python tests/test_adapters.py -v`, `python tests/test_backend.py -v`, `python tests/test_integration.py -v`.
3. Frontend syntax check: `node --check web/app.js`.

Tests bind to loopback only. They never touch the network beyond 127.0.0.1.

## Project layout

```
InfraMGT/
├── inframgt/
│   ├── __init__.py     Version marker.
│   ├── __main__.py     `python -m inframgt` entry point and CLI flags.
│   ├── config.py       Config loading, validation, defaults, sanitizing.
│   ├── adapters.py     Inference-engine adapters and auto-detection.
│   ├── poller.py       Poll loop, normalization, events, SSE push.
│   ├── server.py       Read-only HTTP API, SSE stream, static dashboard.
│   ├── store.py        SQLite history: WAL, retention, bucketed queries.
│   └── models.py       Metric path lists, normalization, flattening.
├── web/                Vanilla JS dashboard (index.html, app.js, styles.css).
├── tests/              Stdlib unittest suites (loopback only).
├── collector.py        Node collector (serve | once).
├── deploy/             systemd unit examples and deployment notes.
├── API.md              Documented telemetry API.
├── example.config.json Example configuration.
├── .gitignore          Local data, config, preview harness and editor files.
└── README.md           This file.
```

Note: `.preview/` is a local-only demo harness and is gitignored; `data/`, `config.json` and log files are likewise never committed.

## Submission notes

What is included: the node collector (`collector.py`), the central server package (`inframgt/`), the vanilla JS dashboard (`web/`), four stdlib unittest suites (`tests/`), deployment examples (`deploy/`), the documented API (`API.md`) and an example configuration (`example.config.json`).

Design decisions:

1. Single-process central server. Polling, persistence, the HTTP API, SSE and static serving run in one Python process with no workers to manage.
2. SQLite with WAL journal mode for history. A single file, concurrent readers, no separate database service.
3. Zero third-party dependencies. Everything is Python 3.10+ standard library, so install and upgrade are copy-and-run.
4. SSE over polling for the dashboard: one persistent connection carries the full overview state on every poll cycle.
5. Strict CSP and no external assets in the frontend, so the dashboard cannot leak requests to third parties.
6. Read-only API by construction: only GET and HEAD are implemented.

Known limitations:

1. Engine-specific metrics are available only where the engine exposes them.
2. Ollama and MLX expose no request or token metrics, so `requests.*` and `tokens.*` stay unavailable there.
3. TensorFold and oMLX metric names are best-effort and may change between versions.
4. No live engines ran on the development machine; adapter paths were verified against mocks and fixtures.
5. The collector binds to 127.0.0.1 by default and must be given a Tailscale IP explicitly.
6. There is no application-layer auth; access control is Tailscale membership plus the optional `allowed_cidrs` list.
