<p align="center">
  <img src="assets/banner.svg" alt="InfraMGT: self-hosted inference fabric monitoring" width="880">
</p>

<p align="center">
  <img src="assets/badge-python.svg" alt="Python 3.10+">
  &nbsp;
  <img src="assets/badge-stdlib.svg" alt="Zero third-party dependencies">
  &nbsp;
  <img src="assets/badge-tests.svg" alt="150 tests">
  &nbsp;
  <img src="assets/badge-readonly.svg" alt="Read-only API">
</p>

<h1 align="center">InfraMGT</h1>

<p align="center">One calm dashboard for every machine and every local inference endpoint on your Tailscale network.</p>

InfraMGT is a lightweight, self-hosted AI infrastructure monitoring dashboard. A small collector runs on each compute node. A central server polls the collectors and the inference engines, stores samples in SQLite, and serves a JSON API, an SSE stream and a static dashboard on one port. It runs on the Python 3.10+ standard library with zero third-party dependencies and is read-only by design. The browser opens the dashboard over Tailscale.

## 🧭 Why it matters

1. **One screen for the whole fabric.** Physical nodes and logical endpoints from Ollama, vLLM, llama.cpp, MLX, oMLX, TensorFold and any OpenAI-compatible server, in a single fleet view.
2. **No cloud, no accounts.** The server and collectors bind to Tailscale IPs. Nothing is exposed publicly.
3. **Zero dependencies.** Everything is Python 3.10+ standard library. Install and upgrade are copy-and-run.
4. **Read-only by construction.** Only GET and HEAD are implemented. No prompts, responses, API keys or token values are ever stored, logged or returned.
5. **Honest numbers.** Every metric is labeled measured, estimated or unavailable. The UI marks estimates with `~` or `≈` and shows unavailable values as `n/a`.
6. **Built for routing.** The telemetry API gives consumers such as Iron-Proxy and Iron-Jarvis the live state they need to route model work and allocate resources.

## ⚡ Get running in 60 seconds

1. Zero config on one machine. Run:

   ```bash
   python -m inframgt --init
   python -m inframgt
   ```

   Then open `http://127.0.0.1:8787/`. `--init` probes localhost for known services (the InfraMGT collector, Ollama, vLLM and OpenAI-compatible servers, llama.cpp, LM Studio) and writes a starter `config.json`; it never overwrites an existing file. A server started without a config file also auto-discovers on first start. Set `INFRAMGT_NO_DISCOVERY=1` to disable probing.

2. Validate without starting the server:

   ```bash
   python -m inframgt --check
   ```

   `--check` loads the config, runs one poll cycle and prints a plain-text summary: config OK, status, nodes online, endpoints healthy, models and last errors.

3. Tailscale across machines. On each compute node, start a collector:

   ```bash
   python collector.py serve --tailscale --port 8788 --node-id workstation --token-env INFRAMGT_NODE_TOKEN
   ```

   `--tailscale` binds the collector to the node's Tailscale IPv4, auto-detected via `tailscale ip -4`; without it the collector binds to `127.0.0.1`. `--token-env NAME` requires a bearer token read from that environment variable when it is set and non-empty; if the variable is unset or empty, auth is disabled. When `token_env` is set on the node entry, the central server sends `Authorization: Bearer <token>` to the collector on every poll.

4. On the monitoring host, bind the server to its Tailscale IP and list the remote node in `config.json`:

   ```bash
   python -m inframgt --init --tailscale
   ```

   `--init --tailscale` sets `server.host` to the detected Tailscale IPv4 and fails if Tailscale is not detected; on an already-initialized host, pass `--tailscale` on the normal run instead. The minimal config for the remote node:

   ```json
   {
     "nodes": [
       { "id": "workstation", "url": "http://100.64.0.10:8788" }
     ],
     "endpoints": [
       { "id": "ollama-main", "engine": "auto", "base_url": "http://100.64.0.10:11434", "node": "workstation" }
     ]
   }
   ```

   Everything else has defaults. Copy `example.config.json` for a fuller setup, or set the `INFRAMGT_CONFIG` environment variable and skip `--config` entirely. Then open `http://<tailscale-ip>:8787/`. Optional hardening: set `server.allowed_cidrs` to `["100.64.0.0/10"]` to reject clients outside the tailnet range, or set `server.auth_token_env` to the name of an environment variable holding a bearer token and open the dashboard once with `?token=YOUR_TOKEN`.

## 🖥️ What it looks like

The frontend is a dark, calm "InfraMGT · Inference fabric" cockpit with no external assets, no inline scripts or styles, no eval: strict CSP, vanilla ES2020, same-origin only.

<p align="center">
  <img src="assets/dashboard.svg" alt="Stylized dashboard view: KPI strip, sparkline, endpoint health, activity rail" width="880">
</p>

1. Hero fleet status: a single headline ("All systems nominal", "Degraded capacity", "Fleet outage", "Idle") with a live connection indicator.
2. KPI strip: nodes online, endpoints healthy, models loaded and available, active and queued requests, token throughput, events in the trailing 24 hours.
3. Topology view: nodes on the left, the hub in the center, endpoints on the right, joined by animated SVG links. Items are clickable.
4. Endpoints and Nodes views: expandable cards with sparklines fed by the history API and provenance chips on each detail cell. Expansion, focus and scroll survive every state tick.
5. Models table with a text filter across the cross-endpoint aggregate.
6. Activity rail: persisted state transitions from `GET /api/v1/events`, last 24 hours.
7. Live updates over SSE (`/api/v1/stream`) with automatic reconnect. A paused state is shown while the connection is down instead of silently stale data.

A local demo harness lives in `.preview/` (gitignored, not committed). Run `python .preview/preview.py` and open `http://127.0.0.1:8797/`. It is local-only and never part of the published tree. No screenshots are included in this repository.

## 🕸️ How it works

Two roles, one process each. A node is a physical machine running `collector.py`, configured under `nodes[]`. An endpoint is a logical inference service, configured under `endpoints[]`. An endpoint binds to nodes with `node` (a single string, normalized to a list) or `nodes` (a list); a distributed endpoint lists several nodes, and an endpoint with no `nodes` entry stands alone.

<p align="center">
  <img src="assets/architecture.svg" alt="Architecture: node collectors and inference endpoints polled by the central server, serving the dashboard and API consumers" width="880">
</p>

1. The node collector serves hardware telemetry over HTTP on port 8788. It reports aggregate CPU, memory, disk and GPU counters only. It never reads user files, prompts, process arguments or secrets.
2. The central server polls collectors and inference engines, persists samples to SQLite, and serves the JSON API, the SSE stream and the static dashboard on port 8787.
3. The browser opens the dashboard over Tailscale. The collector binds to `127.0.0.1` by default; `--tailscale` auto-detects the node's Tailscale IPv4 with `tailscale ip -4` and falls back to `127.0.0.1` with a warning when Tailscale is missing (`could not determine Tailscale IP (is the tailscale CLI installed?); falling back to 127.0.0.1`). The `tailscale` CLI is found on `PATH` and then in standard install locations: the macOS app bundle `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, `C:\Program Files\Tailscale\tailscale.exe` (and the x86 equivalent) on Windows, and `/usr/bin` or `/usr/local/bin` on Linux. The server resolves `tailscale_ip` for `--init --tailscale` the same way. `--tailscale` and `--bind` are mutually exclusive.

## 📡 What it monitors

1. Automatic model discovery per endpoint, plus a cross-endpoint aggregate.
2. Endpoint health: reachability, last error (classified), poll latency, last seen.
3. Hardware telemetry per node: CPU, memory, disk, GPU utilization, VRAM, temperature, power and fan speed.
4. Loaded and available models, with quantization and context capacity.
5. Request state: active, queued, max concurrency, completed and failed counters.
6. Token throughput: prompt and generation per second, plus cumulative counters.
7. KV cache and memory utilization. KV cache usage is stored as a percentage 0..100; engines that report a 0..1 fraction are converted.
8. Errors, classified per endpoint and per node.
9. Historical usage, queryable in windows for any node or endpoint metric.
10. Event transitions: nodes and endpoints going online, offline or unreachable, persisted and streamed.

## 🔌 Supported engines

| Engine | Discovery | Notes |
|---|---|---|
| Ollama | `/api/version`, `/api/tags`, `/api/ps` | Models with quantization. Ollama exposes no request-queue or token metrics, so `requests.*` and `tokens.*` stay unavailable. |
| vLLM | `/v1/models` plus Prometheus `/metrics` (`vllm:*`, summed across label series) | Measures active and queued requests, max concurrency, completed and failed counters, token counters, GPU memory and KV cache. |
| llama.cpp | `/props`, `/health`, `/slots`, `/v1/models`, optional Prometheus `/metrics` (`llamacpp:*` or bare names) | Measures active slots and max concurrency. Token rates come from explicit rate gauges when present (measured). Quantization and context length inferred from filenames are estimated. |
| MLX (mlx-lm) | OpenAI-compatible | No stats endpoint, so the served model is treated as loaded; requests, tokens and runtime metrics stay unavailable. |
| oMLX | OpenAI-compatible, optional `/v1/models/status` or `/status` probes and optional Prometheus metrics | A 404 on a probe never marks the endpoint unreachable once `/v1/models` succeeded. |
| TensorFold | OpenAI-compatible, optional Prometheus `/metrics` | Engine-specific `tensorfold_*` metric names are best-effort suffix matches and may change between versions. |
| Generic OpenAI-compatible | `/v1/models` only | LM Studio, KoboldCpp, LocalAI and similar. `/metrics` and `/health` are optional probes whose failure is ignored once `/v1/models` succeeded. |
| `auto` | Signature probes in a fixed order (Ollama, vLLM, llama.cpp, then OpenAI-compatible with `owned_by`/id sniffing for omlx, tensorfold and mlx) | Runs within the timeout budget. Probe responses are reused and the detected engine is cached, so later polls skip detection. |

## 🎯 Metric provenance

1. null always means unavailable. There are no placeholder values.
2. Values reported directly by the engine are measured.
3. Token per-second rates: an explicit rate gauge (llama.cpp) is measured. Otherwise the poller computes the rate from cumulative counter deltas between polls and marks it estimated. A rate is never fabricated after an engine restart or when the total went backwards.
4. Quantization and context length inferred from model names or filenames are estimated.
5. The node collector marks OS-derived values: Linux and Windows CPU usage is measured from counter deltas; macOS CPU usage is measured from the first `top -l 1 -n 0` sample, falling back to a load-average estimate (labeled estimated) when `top` is unavailable; `memory.usage_pct` is estimated when derived rather than reported.
6. The UI prefixes estimated values with `~` or `≈` (with a tooltip) and shows unavailable values as `n/a`. Detail cells carry an explicit provenance chip. History buckets roll quality up: estimated wins over measured, measured over the raw member quality.

## 📊 Telemetry API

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

## ⚙️ Configuration reference

| Key | Default | Notes |
|---|---|---|
| `server.host` | `127.0.0.1` | Bind address. Use your Tailscale IP for network access. |
| `server.port` | `8787` | Bind port. |
| `server.allowed_cidrs` | `[]` | Empty allows all clients. Example: `["100.64.0.0/10"]` for Tailscale. Non-matching clients get 403. |
| `server.auto_discover` | `true` | Probe localhost ports (collector 8788, Ollama 11434, vLLM and OpenAI-compatible 8000/8001, llama.cpp 8080, LM Studio 1234) and add discovered nodes and endpoints when the config has none. When a new config file is created, discovered entries are written to it; duplicate discovered endpoint ids get a `-<port>` suffix. Set `INFRAMGT_NO_DISCOVERY=1` to disable probing. |
| `server.auth_token_env` | `""` | The NAME of an environment variable holding an optional bearer token. When set and non-empty, all `/api/*` routes except `/api/v1/health` require `Authorization: Bearer <token>` or `?token=<token>`. Static files stay open. |
| `poll.interval_s` | `10` | Seconds between poll cycles. Minimum 0.1. |
| `poll.timeout_s` | `4` | Per-request timeout in seconds. Minimum 0.1. |
| `history.enabled` | `true` | Set to false, or run with `--no-history`, to disable. |
| `history.db_path` | `data/inframgt.db` | Relative paths resolve against the config file directory. |
| `history.retention_days` | `14` | Samples and events older than this are pruned. |

`nodes[]` entries: `id` (required, unique), `name` (default: id), `url` (required, collector base URL), `token_env` (default: "", the NAME of an environment variable holding an optional bearer token), `role` (default: "", a free-form label such as "primary" or "worker").

`endpoints[]` entries: `id` (required, unique), `name` (default: id), `engine` (default: "auto"), `base_url` (required), `api_key_env` (default: "", the NAME of an environment variable holding an API key), and `node` (single string) or `nodes` (list of node ids). A single `node` string is normalized to a `nodes` list on load. Referencing an unknown node id logs a warning.

Engine values: `auto`, `omlx`, `mlx`, `tensorfold`, `vllm`, `ollama`, `llamacpp`, `openai`. Unknown engine values are treated as `auto` with a warning.

Server flags: `--config PATH` sets the config file (resolution order without it: `INFRAMGT_CONFIG`, then `./config.json`; a missing file is created with defaults and logged). `--host` and `--port` override `server.host` and `server.port`. `--no-history` disables the history database for this run. `--init` writes a starter config seeded by auto-discovery and exits; it never overwrites an existing file (it prints `config already exists at <path>`), and `--init --tailscale` sets `server.host` to the detected Tailscale IPv4, failing with exit code 1 when Tailscale is missing. `--tailscale` binds a normal run to the detected Tailscale IPv4 and exits with `Tailscale not detected: install Tailscale or pass --host` when Tailscale is missing. `--check` validates the config, runs one poll cycle and prints a plain-text summary (config OK, status, nodes and endpoints online/healthy, models, errors) without starting the server. `--version` prints the version.

Secrets: `token_env` and `api_key_env` are environment variable NAMES, never stored secret values. Values are resolved at poll time and sent only to the configured origin. `GET /api/v1/config` returns a sanitized copy: internal keys and literal-secret keys are stripped, environment variable names are kept.

## 🔒 Privacy, security and read-only guarantee

1. The server accepts GET and HEAD only. POST, PUT, DELETE, PATCH and OPTIONS return 405 `{"error": "read-only"}`.
2. Access control is network-level by default: Tailscale plus the optional `allowed_cidrs` list. Non-matching clients get 403 `{"error": "forbidden"}`. An optional application-layer bearer token can be enabled with `server.auth_token_env` (the NAME of an environment variable holding the token): when set and non-empty, all `/api/*` routes except `/api/v1/health` require `Authorization: Bearer <token>` or `?token=<token>` and anything else gets 401 `{"error": "unauthorized"}`. Static dashboard files stay open. The dashboard reads `?token=...` from its URL once, stores it in `sessionStorage`, strips it from the URL, and sends the header on API fetches and `?token=` on the SSE stream; a 401 shows a banner explaining to open the dashboard with `?token=YOUR_TOKEN`.
3. Nothing user-facing is collected. No prompts, responses, API keys or token values are ever stored, logged or returned. Error strings are scrubbed of credentials and URLs.
4. Tokens and API keys are read from the environment by name at poll time and sent only as a Bearer header to the configured origin.
5. Static responses carry a strict CSP plus `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`. API responses are `Cache-Control: no-store`.
6. Bind the server and the collector to Tailscale IPs, or put a firewall in front. Never expose either to the public internet.
7. The collector reports aggregate hardware counters only.
8. The collector sends `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a strict CSP on every response, and prints a warning when it binds a non-loopback address without token auth.

## 🗄️ History

1. Samples and events live in a SQLite file at `history.db_path`. WAL journal mode, synchronous NORMAL.
2. Retention pruning runs on the first poll and then at most hourly. Samples and events older than `retention_days` are deleted.
3. `GET /api/v1/history` takes a `window` (60 to 604800 seconds) and a `step` (minimum 5 seconds; the default is derived so a response stays under 300 points).
4. Raw points beyond 300 per response are bucket-averaged. A bucket's quality is `estimated` if any member is estimated, else `measured` if any member is measured.
5. History disabled by config or `--no-history` makes every store call a no-op; history endpoints return empty results.

## 🚀 Deployment

See `deploy/README.md` for Linux systemd, Windows Task Scheduler, macOS launchd and Tailscale binding notes. Ready-made unit files: `deploy/node-collector.service` and `deploy/inframgt.service`.

## ✅ Testing

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

150 tests: collector, adapters, backend and integration suites. The only conditional skip is a stub-collector smoke test that is skipped when local port 8788 is already in use. The individual suites run directly: `python tests/test_collector.py -v`, `python tests/test_adapters.py -v`, `python tests/test_backend.py -v`, `python tests/test_integration.py -v`. Frontend syntax check: `node --check web/app.js`. Tests bind to loopback only and never touch the network beyond 127.0.0.1.

## 📁 Project layout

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
├── assets/             Self-contained animated SVG graphics used by this README.
├── API.md              Documented telemetry API.
├── example.config.json Example configuration.
├── .gitignore          Local data, config, preview harness and editor files.
└── README.md           This file.
```

Note: `.preview/` is a local-only demo harness and is gitignored; `data/`, `config.json` and log files are likewise never committed.

## 📝 Submission notes

What is included: the node collector (`collector.py`), the central server package (`inframgt/`), the vanilla JS dashboard (`web/`), four stdlib unittest suites (`tests/`), deployment examples (`deploy/`), the documented API (`API.md`) and an example configuration (`example.config.json`).

Design decisions:

1. Single-process central server. Polling, persistence, the HTTP API, SSE and static serving run in one Python process with no workers to manage.
2. SQLite with WAL journal mode for history. A single file, concurrent readers, no separate database service.
3. Zero third-party dependencies. Everything is Python 3.10+ standard library, so install and upgrade are copy-and-run.
4. SSE over polling for the dashboard: one persistent connection carries the full overview state on every poll cycle.
5. Strict CSP and no external assets in the frontend, so the dashboard cannot leak requests to third parties.
6. Read-only API by construction: only GET and HEAD are implemented.

## ⚠️ Known limitations

1. Engine-specific metrics are available only where the engine exposes them.
2. Ollama and MLX expose no request or token metrics, so `requests.*` and `tokens.*` stay unavailable there.
3. TensorFold and oMLX metric names are best-effort and may change between versions.
4. No live engines ran on the development machine; adapter paths were verified against mocks and fixtures.
5. The collector binds to 127.0.0.1 by default; use `--tailscale` (auto-detected via `tailscale ip -4`) or an explicit `--bind` for network access.
6. Application-layer auth is optional. By default access control is Tailscale membership plus the optional `allowed_cidrs` list; set `server.auth_token_env` to require a bearer token on API routes (`/api/v1/health` and static files stay open).
7. Platform coverage: Windows, Linux and macOS are supported for both the server and the collector. GPU telemetry: NVIDIA via `nvidia-smi` on all three; Apple Silicon via `ioreg` on macOS (utilization and in-use memory only); AMD via sysfs on Linux (VRAM, utilization, temperature and power where the driver exposes them). Other GPUs show no GPU entry, not an error. The Windows collector reports all fixed local drives; Linux and macOS report the root filesystem.
