<p align="center">
  <img src="assets/banner.svg" alt="InfraMGT: self-hosted inference fabric monitoring" width="880">
</p>

<p align="center">
  <img src="assets/badge-python.svg" alt="Python 3.10+">
  &nbsp;
  <img src="assets/badge-stdlib.svg" alt="Zero third-party dependencies">
  &nbsp;
  <img src="assets/badge-tests.svg" alt="263 tests">
  &nbsp;
  <img src="assets/badge-readonly.svg" alt="Read-only API">
</p>

<h1 align="center">InfraMGT</h1>

<p align="center">One calm dashboard for every machine and every local inference endpoint on your Tailscale network.</p>

InfraMGT is a lightweight, self-hosted AI infrastructure monitoring dashboard. A small collector runs on each compute node. A central server polls the collectors and inference engines, stores samples in SQLite, and serves a JSON API, an SSE stream, and a static dashboard on one port. It runs on the Python 3.10+ standard library with zero third-party dependencies, is read-only by design, and is licensed under the [MIT License](LICENSE).

## Why it matters

1. **One screen for the whole fabric.** Physical nodes and logical endpoints from Ollama, vLLM, llama.cpp, MLX, oMLX, TensorFold, and any OpenAI-compatible server in a single fleet view.
2. **No cloud, no accounts.** The server and collectors bind to Tailscale IPs (or loopback behind `tailscale serve`). Nothing is exposed publicly.
3. **Zero dependencies.** Python 3.10+ standard library only. Copy-and-run from source, install via `pip`/`pipx`, or run the central server in Docker.
4. **Read-only by construction.** The server implements `GET` and `HEAD` only; the collector implements `GET` only. No prompts, responses, API keys, or token values are ever stored, logged, or returned.
5. **Honest numbers.** Every metric carries explicit provenance (`measured`, `estimated`, or `unavailable`). The UI marks estimates consistently with `~` and shows unavailable values as `n/a`.
6. **Built for routing.** The telemetry API gives consumers such as Iron-Proxy and Iron-Jarvis live state for model routing and capacity allocation.

## Get running in 60 seconds

### Option A: Copy-and-run (or `pip` / `pipx`)

Run directly from a clone (`python -m inframgt` and `python collector.py`), or install console scripts (`inframgt` and `inframgt-collector`) using `pyproject.toml`:

```bash
pip install .            # or: pipx install .
```

1. **Zero-config local start:**

   ```bash
   python -m inframgt --init
   python -m inframgt
   ```

   Open `http://127.0.0.1:8787/`. `--init` probes localhost in parallel for known services (InfraMGT collector on `8788`, Ollama `11434`, vLLM/OpenAI-compatible `8000`/`8001`, llama.cpp `8080`, LM Studio `1234`) and writes a starter `config.json` without ever overwriting an existing file. It honors `--config`, `--host`, `--port`, and `--tailscale`. A server started without a config file also auto-discovers on first start; set `INFRAMGT_NO_DISCOVERY=1` to disable probing. If a local collector returns `401` and `INFRAMGT_NODE_TOKEN` is set in your environment, discovery authenticates automatically and records `"token_env": "INFRAMGT_NODE_TOKEN"`.

2. **Dry-run validation without starting the server:**

   ```bash
   python -m inframgt --check
   ```

   `--check` validates the config without auto-creating a missing file, runs one dry-run poll cycle (no SQLite writes), and prints a plain-text summary of fleet status, online nodes, healthy endpoints, models, and errors.

3. **Tailscale across machines:** on each compute node, export a shared secret and start the collector:

   ```bash
   export INFRAMGT_NODE_TOKEN="replace-with-long-random-secret"
   python collector.py serve --tailscale --port 8788 --node-id workstation --token-env INFRAMGT_NODE_TOKEN
   ```

   - `--tailscale` binds to the node's Tailscale IPv4 (`tailscale ip -4`) and **fails fast (exit 1)** if Tailscale is not yet ready so `systemd`, `launchd`, or Task Scheduler retries cleanly at boot. Pass `--tailscale-fallback` alongside `--tailscale` only for interactive local development if you want loopback fallback.
   - `--token-env NAME` **fails closed (exit 1)** when `NAME` is unset or empty, preventing silent unauthenticated startup. Without `--token-env`, auth is disabled (and a warning is printed on non-loopback binds).
   - Optional flags: `--allowed-cidrs 100.64.0.0/10`, repeatable `--disk-path /mnt/models` (or `INFRAMGT_DISK_PATHS`), `--cache-ttl 1.5`, and `--verbose`.

4. **On the monitoring host**, initialize bound to your Tailscale IP (or pass `--host`/`--port`):

   ```bash
   python -m inframgt --init --tailscale
   # or explicit bind:
   python -m inframgt --init --host 100.64.0.5 --port 8787
   ```

   Minimal `config.json` for a remote node:

   ```json
   {
     "nodes": [
       { "id": "workstation", "url": "http://100.64.0.10:8788", "token_env": "INFRAMGT_NODE_TOKEN" }
     ],
     "endpoints": [
       { "id": "ollama-main", "engine": "auto", "base_url": "http://100.64.0.10:11434", "node": "workstation" }
     ]
   }
   ```

   Copy `example.config.json` for a fuller multi-node setup (it includes `"127.0.0.1/32"`, `"::1/128"`, and `"100.64.0.0/10"` in `allowed_cidrs` so local access works out of the box), or point `INFRAMGT_CONFIG` at your config path. Optional hardening: set `server.auth_token_env` to an environment variable holding a bearer token (fail-closed if unset/empty), then sign in directly via the dashboard's inline token prompt (or once with `?token=YOUR_TOKEN`).

### Option B: Docker (central server)

A hardened non-root `Dockerfile` and `docker-compose.yml` are included in the repository root. By default, `docker-compose.yml` publishes `127.0.0.1:8787:8787` (loopback only, ready for `tailscale serve` or an HTTPS reverse proxy), mounts `./config.json` read-only, and persists SQLite history at `/data/inframgt.db`. Run `collector.py` directly on bare-metal hosts for full CPU, GPU, and disk telemetry.

## What it looks like

The frontend is a dark, calm "InfraMGT · Inference fabric" cockpit with no external assets, no inline scripts or styles, and no `eval`: strict CSP, vanilla ES2020, WCAG AA contrast, full keyboard/ARIA navigation, same-origin only.

<p align="center">
  <img src="assets/dashboard.svg" alt="Stylized dashboard view: 6 KPI cards, tabbed endpoint view with per-card history sparkline, and 24-hour state-transition activity rail" width="880">
</p>

1. **Hero fleet status**: headline (`All systems nominal`, `Degraded capacity`, `Fleet outage`, `Idle`), server version (from `/api/v1/health`), snapshot freshness clock with stale-poller warning, and live connection indicator (`Live`, `Connecting`, `Reconnecting`, `Paused` when the browser tab is backgrounded, `Auth required`, or `Access denied`).
2. **KPI strip (6 cards)**: Nodes online, Endpoints healthy, Models loaded/available, Active/queued requests, Token throughput (with `~` when estimated), and Events 24h.
3. **Topology view**: physical nodes on the left, InfraMGT Hub in the center, logical endpoints on the right, joined by animated SVG links with hover/focus node-to-endpoint highlighting and clickable navigation.
4. **Endpoints & Nodes views**: search and status filter toolbar plus expandable cards with in-place live-field patching (no 10s DOM teardown — expansion, focus, and scroll survive every tick), hardware/engine-gated sparklines, a **history time-window selector (`15m`, `1h`, `6h`, `24h`, `7d`)**, a multi-GPU chart selector, GPU vendor badges (`NVIDIA`, `Apple`, `AMD`), unified `~` estimated markers, and explicit provenance chips on endpoint detail cells.
5. **Models view**: cross-endpoint aggregate table (`loaded/available` tab badge) with live text filtering and provenance markers for inferred quantization/context length.
6. **Activity rail**: live-merged state transitions (`node.online`, `node.offline`, `endpoint.online`, `endpoint.unreachable`) over the trailing 24 hours, clickable to jump directly to the target card.
7. **Live updates & auth UX**: SSE (`/api/v1/stream`) with automatic reconnect and exponential backoff (`1s` to `30s`) showing `Reconnecting` while disconnected and `Paused` only while the browser tab is hidden. On `401`, the dashboard pauses backoff and presents an inline bearer-token sign-in form (with a topbar **Sign out** button); on `403`, it displays a distinct CIDR access-denied banner.

A local demo harness lives in `.preview/` (gitignored, not part of the published tree). No static screenshots are committed.

## How it works

Two roles, one process each. A **node** is a physical machine running `collector.py`, configured under `nodes[]`. An **endpoint** is a logical inference service, configured under `endpoints[]`, bound via `node` (single string) or `nodes` (list, normalized and deduplicated; omitted for standalone/distributed endpoints).

<p align="center">
  <img src="assets/architecture.svg" alt="Architecture: telemetry flows from node collectors and inference endpoints into the central monitoring server over Tailscale, then to the dashboard and API consumers" width="880">
</p>

1. The **node collector** serves hardware telemetry over HTTP/1.1 on port `8788` (default bind `127.0.0.1`), backed by a `1.5s` single-flight snapshot cache (`--cache-ttl`) and bounded concurrency (`max_workers=16`, returning JSON `503` when saturated). It reports aggregate CPU, memory, disk, and GPU counters only.
2. The **central server** polls collectors and inference engines in parallel, persists samples and transition events to SQLite (WAL mode), and serves the JSON API, SSE stream, and static dashboard on port `8787`.
3. **Tailscale CLI discovery**: both `--tailscale` flags locate `tailscale` on `PATH` and then in standard install locations:
   - macOS: `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, `/usr/local/bin/tailscale`, `/opt/homebrew/bin/tailscale`
   - Windows: `C:\Program Files\Tailscale\tailscale.exe`, `C:\Program Files (x86)\Tailscale\tailscale.exe`
   - Linux: `/usr/bin/tailscale`, `/usr/local/bin/tailscale`

## What it monitors

1. Automatic model discovery per endpoint, plus a deduplicated cross-endpoint aggregate.
2. Endpoint health: reachability, classified and scrubbed last error, poll latency, last seen.
3. Hardware telemetry per node: CPU, memory, disk (including optional `--disk-path` mounts), GPU utilization, VRAM, temperature, power, power limit, and fan speed.
4. Loaded and available models, with quantization, context length, and size.
5. Request state: active, queued, max concurrency, completed, and failed counters.
6. Token throughput: prompt and generation per second, plus cumulative counters.
7. KV cache and memory utilization (`kv_cache_usage` normalized to `0..100`%).
8. Historical time series, queryable in windows from 1 minute to 7 days (`<= 300` points).
9. Persisted state-transition events (`node.online`, `node.offline`, `endpoint.online`, `endpoint.unreachable`).

## Supported engines

| Engine | Discovery | Notes |
|---|---|---|
| Ollama | `/api/version`, `/api/tags`, `/api/ps` | Parses `details.quantization_level` and reports `models.loaded` even when idle. Ollama exposes no request-queue or token metrics, so `requests.*` and `tokens.*` stay unavailable. |
| vLLM | `/v1/models` + Prometheus `/metrics` (`vllm:*`) | Sums counts across label series and averages ratio/percentage gauges (`kv_cache_usage_perc` / `gpu_cache_usage_perc`). Measures active/queued requests, max concurrency, completed/failed counters, tokens, GPU memory, and KV cache. |
| llama.cpp | `/v1/models`, `/props`, `/health`, `/slots`, optional `/metrics` | Supports both modern `is_processing: true` and legacy `state: 1` slots. Measures active slots and max concurrency; uses explicit token-rate gauges when exposed (`measured`). |
| MLX (`mlx-lm`) | OpenAI-compatible (`/v1/models`) | No stats endpoint; served model is treated as loaded, while requests, tokens, and runtime metrics stay unavailable. |
| oMLX | OpenAI-compatible, optional `/v1/models/status` or `/status` and optional `/metrics` | A 404 on optional probes never marks the endpoint unreachable once `/v1/models` succeeds. |
| TensorFold | OpenAI-compatible, optional `/metrics` | `tensorfold_*` suffix matches are best-effort (with token-boundary matching) and may vary across engine versions. |
| Generic OpenAI-compatible | `/v1/models` required; `/metrics` and `/health` optional | LM Studio, KoboldCpp, LocalAI, and similar servers. |
| `auto` | Fixed signature order (Ollama, vLLM, llama.cpp, then OpenAI-compatible with `owned_by`/server metadata sniffing for `omlx`, `tensorfold`, `mlx`) | Runs within a single timeout budget, short-circuits on transport errors, reuses probe responses, caches the detected engine, and automatically clears the cache to re-probe after 2 consecutive poll failures. |

## Metric provenance

1. `null` always means `unavailable` — there are no placeholder numbers.
2. Values reported directly by an engine or OS are `measured`.
3. **Token rates**: explicit rate gauges (e.g. llama.cpp) are `measured`. Otherwise the poller derives rates from cumulative counter deltas between polls and marks them `estimated`. Counter resets (totals moving backwards) suppress rate emission, and baselines are cleared across outages so recovery never emits bogus cross-outage rates.
4. Quantization and context length inferred from model names are `estimated`.
5. **Collector provenance**: Windows and Linux CPU usage is `measured` from counter deltas (excluding Linux KVM guest double-counting); macOS CPU usage is `measured` from the calibrated second sample of `top -l 2 -n 0` (falling back to `top -l 1 -n 0`, then a load-average `estimated` fallback). `memory.usage_pct` is `measured` on Windows (`GlobalMemoryStatusEx`) and `estimated` on Linux/macOS where it is derived from `used/total`.
6. **UI rendering**: estimated values carry a unified `~` prefix everywhere (Endpoints, Nodes, KPIs, Models, and `~est` chart badges), endpoint detail cells show explicit provenance chips, and unavailable values render as `n/a`. History buckets roll quality up in SQL: `estimated` overrides `measured`.

## Telemetry API

| Route | Component | Returns |
|---|---|---|
| `GET /api/v1/health` | Server | Liveness, `version`, `uptime_s`, `history_enabled`, `last_poll_age_s`. Auth-exempt (CIDR still applies). |
| `GET /api/v1/overview` | Server | Full fleet state (`status`, `summary`, `nodes`, endpoint summaries, last 20 events). Also the SSE payload. |
| `GET /api/v1/nodes` | Server | All node snapshots. |
| `GET /api/v1/nodes/{id}` | Server | One node snapshot plus its bound endpoints. |
| `GET /api/v1/endpoints` | Server | All endpoint snapshots (full form). |
| `GET /api/v1/endpoints/{id}` | Server | One endpoint snapshot. |
| `GET /api/v1/models` | Server | Deduplicated cross-endpoint model aggregate. |
| `GET /api/v1/history` | Server | SQL-bucketed time series (`<= 300` points) for `node:<id>` or `endpoint:<id>` metrics. |
| `GET /api/v1/events` | Server | State transitions (`since`, `limit`); falls back to in-memory transitions when history is disabled. |
| `GET /api/v1/config` | Server | Sanitized running config (secrets stripped, URL credentials scrubbed). |
| `GET /api/v1/stream` | Server | SSE stream (`HEAD` returns `200` headers-only; `503` if subscriber cap of 64 is reached). |
| `GET /v1/snapshot` | Collector | Hardware telemetry snapshot for one node (requires bearer token when `--token-env` is set). |
| `GET /health` | Collector | Collector liveness (`status`, `node_id`, `time`); **requires bearer token when `--token-env` is set**. |

See [API.md](API.md) for full schemas, HTTP method/auth contracts, CLI flag tables, and integration examples for Iron-Proxy and Iron-Jarvis.

## Configuration reference

| Key | Default | Notes |
|---|---|---|
| `server.host` | `127.0.0.1` | Bind address (IPv4 or IPv6). Use your Tailscale IP or `127.0.0.1` behind `tailscale serve`. |
| `server.port` | `8787` | Bind port (`0..65535`). |
| `server.allowed_cidrs` | `[]` | Empty allows all clients. Example (`example.config.json`): `["127.0.0.1/32", "::1/128", "100.64.0.0/10"]`. Non-matching clients get `403`. |
| `server.auto_discover` | `true` | Probe localhost ports (`8788`, `11434`, `8000`, `8001`, `8080`, `1234`) when `nodes` and `endpoints` are empty. Preserves relative `history.db_path` when writing a new config. Disable with `INFRAMGT_NO_DISCOVERY=1`. |
| `server.auth_token_env` | `""` | Environment variable **name** holding an optional bearer token. Empty disables auth; non-empty **fails closed** if the variable is unset or empty. |
| `poll.interval_s` | `10` | Seconds between poll cycles (finite number `>= 0.1`). |
| `poll.timeout_s` | `4` | Per-target timeout budget in seconds (finite number `>= 0.1`). |
| `history.enabled` | `true` | Boolean; set to `false` or pass `--no-history` to disable SQLite persistence. |
| `history.db_path` | `data/inframgt.db` | Non-empty string; relative paths resolve against the config file directory. |
| `history.retention_days` | `14` | Finite positive number; older samples and events are pruned hourly. |

- **`nodes[]`**: `id` (required, unique), `name` (default: `id`), `url` (required `http://`/`https://`), `token_env` (optional env var name), `role` (optional label).
- **`endpoints[]`**: `id` (required, unique), `name` (default: `id`), `engine` (`auto`, `omlx`, `mlx`, `tensorfold`, `vllm`, `ollama`, `llamacpp`, `openai`; unknown values warn and fall back to `auto`), `base_url` (required `http://`/`https://`), `api_key_env` (optional env var name), `node` (string) and/or `nodes` (list, normalized and deduplicated).

**Server CLI flags**: `--config PATH` (order: `--config`, `INFRAMGT_CONFIG`, `./config.json`), `--host HOST` (always overrides `--tailscale` without probing Tailscale, on both `--init` and normal runs), `--port PORT` (honored on `--init` and normal runs), `--tailscale`, `--init`, `--check` (dry-run validation, no config creation or DB writes), `--no-history`, `--log-level {DEBUG,INFO,WARNING,ERROR,CRITICAL}`, `--version`.

## History

1. Samples and events are stored in SQLite at `history.db_path` (`WAL` journal mode, `synchronous=NORMAL`, `busy_timeout=5000`, schema `user_version=1`, indexed on `(target_type, target_id, metric, ts)` and `(ts)`).
2. Retention pruning deletes rows older than `retention_days` on the first poll and at most hourly thereafter (running `PRAGMA wal_checkpoint(PASSIVE)`).
3. `GET /api/v1/history` supports windows from `60s` to `604800s` (7 days) and enforces a hard `<= 300` point cap via SQL `GROUP BY` bucketing (even when an explicit small `step` is passed). When `step` is omitted and `<= 300` raw points exist in the window, raw samples are returned directly.
4. Disabling history (`history.enabled: false` or `--no-history`) makes store calls no-ops; `/api/v1/history` returns empty points, `/api/v1/events` falls back to in-memory transition events, and the UI displays `"History disabled in server configuration."` without issuing dead history polls.

## Security notes

See [SECURITY.md](SECURITY.md) for the vulnerability reporting policy and full security model. Key operational properties:

1. **Read-only enforcement**: the central server serves `GET` and `HEAD` only (all other verbs, including `TRACE`/`PROPFIND`, return CIDR-first JSON `405` with `Allow: GET, HEAD` and security headers). The collector serves `GET` only (all other verbs, including `HEAD`/`OPTIONS`/`TRACE`, return CIDR-then-auth-first JSON `405` with `Allow: GET` and security headers).
2. **Fail-closed token auth**: omitting `server.auth_token_env` / `--token-env` leaves auth disabled (both processes warn when binding non-loopback without auth/CIDR). Setting a non-empty `server.auth_token_env` or `--token-env NAME` when the environment variable is unset or empty **refuses to start (exit 1)** and rejects requests with `401` + `WWW-Authenticate: Bearer`.
3. **Query-token (`?token=`) vs `Authorization: Bearer` tradeoffs**: programmatic clients should always send `Authorization: Bearer <token>`. Because browser `EventSource` cannot send custom headers, the dashboard supports an inline bearer-token sign-in form (stored in `sessionStorage`, cleared via topbar **Sign out** or `?token=`), optional `?token=YOUR_TOKEN` bootstrap (immediately stripped via `history.replaceState`), and `?token=` on SSE connections. Server logs redact `?token=` and other secret query parameters, but query strings can still appear in reverse-proxy access logs or browser history before `replaceState` — combine token auth with Tailscale ACLs / `allowed_cidrs` and an HTTPS proxy that redacts query strings.
4. **No native TLS**: InfraMGT speaks plain HTTP and relies on Tailscale's WireGuard encryption, `tailscale serve`, or an HTTPS reverse proxy. Never expose plain HTTP ports to the public internet.
5. **Strict scrubbing & outbound safety**: secrets are read by environment variable name at poll time only; outbound polls restrict URLs to `http://`/`https://`, disable HTTP redirects (preventing cross-origin `Authorization` leakage), cap response sizes at 4 MiB, and scrub embedded URL credentials and secrets from errors, snapshots, and `/api/v1/config`.
6. **Headers**: strict CSP, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on JSON API responses (`no-cache` on static files and SSE), and no Python runtime version in `Server` headers.

## Deployment

See [deploy/README.md](deploy/README.md) for complete setup guides across platforms:

- **Linux (`systemd`)**: hardened units `deploy/inframgt.service` and `deploy/node-collector.service` (`ProtectSystem=strict`, `StateDirectory=inframgt`, `SupplementaryGroups=video render`, `After=tailscaled.service`) plus `deploy/inframgt.env.example` and `deploy/collector.env.example`.
- **macOS (`launchd`)**: ready-to-edit daemon template `deploy/com.inframgt.collector.plist` (uses Python 3.10+ via Homebrew, `--tailscale`, `--token-env`, and `chmod 600` guidance).
- **Windows (Task Scheduler)**: automated least-privilege installer `deploy/install-windows.ps1` (runs under `NT AUTHORITY\LOCAL SERVICE`, writes Machine-scope secrets, configures Tailscale firewall rules, supports `-Uninstall`).
- **Docker**: `Dockerfile` and `docker-compose.yml` for the central server.

## Troubleshooting

- **`403 {"error": "forbidden"}` (CIDR lockout)**: your client IP is not in `server.allowed_cidrs` (or collector `--allowed-cidrs`). If `server.host` is `127.0.0.1` or you use `tailscale serve`, include `"127.0.0.1/32"` and `"::1/128"` alongside `"100.64.0.0/10"` (as in `example.config.json`). In Docker bridge networking, traffic arrives from the container bridge gateway rather than `127.0.0.1`; keep host publishing bound to `127.0.0.1:8787:8787` and set `allowed_cidrs` to `[]` or your bridge subnet.
- **`401 {"error": "unauthorized"}` or server/collector exits on startup**: when `server.auth_token_env` or collector `--token-env` is set, the referenced environment variable must be non-empty in the service's environment (on Linux check `/etc/inframgt/*.env` permissions `0640 root:inframgt`; on macOS verify `--token-env` is in `ProgramArguments` and the secret is in `EnvironmentVariables`; on Windows use `setx /M` for Machine scope, not plain `setx`). In the browser, enter the token in the inline `401` sign-in form or click **Sign out** / visit `/?token=` to clear a stale token. Note that collector `GET /health` also requires the bearer token when `--token-env` is enabled.
- **Linux GPU metrics missing under `systemd`**: ensure the `inframgt` service user has access to GPU device nodes via `SupplementaryGroups=video render` (remove `render` if your distribution does not define it) and that `PrivateDevices` is not enabled on `node-collector.service`.
- **Tailscale not ready at boot**: both `--tailscale` flags intentionally exit `1` when `tailscale ip -4` has no IPv4 yet so `systemd` (`Restart=on-failure`), `launchd` (`KeepAlive`), or Task Scheduler retries cleanly once `tailscaled` comes up. For local development without Tailscale, omit `--tailscale` or pass `--tailscale-fallback` on the collector.
- **macOS `SyntaxError` or `TypeError` on startup**: macOS's built-in `/usr/bin/python3` is Python 3.9. Install Python 3.10+ (e.g. `brew install python@3.12`) and point `launchd` at `/opt/homebrew/bin/python3` (Apple Silicon) or `/usr/local/bin/python3` (Intel).
- **Local collector skipped during `--init` / auto-discovery**: if your local collector runs with `--token-env INFRAMGT_NODE_TOKEN`, export `INFRAMGT_NODE_TOKEN` in the shell running `--init` so discovery can authenticate, or add the node entry with `"token_env"` in `config.json`.
- **Engine changed on a port under `engine: "auto"`**: cached `detected_engine` automatically clears after 2 consecutive poll failures and re-probes on recovery; restarting the server also clears it immediately.

## Upgrade, backup & maintenance

1. **Back up history safely (SQLite WAL-aware)**: never copy a live `.db` file without its `-wal`/`-shm` sidecars. Use SQLite's online backup command:
   ```bash
   sqlite3 /var/lib/inframgt/inframgt.db ".backup '/tmp/inframgt-backup-$(date +%Y%m%d).db'"
   ```
   Back up `config.json` alongside it (secrets live in `.env` files, `launchd` plists, or Machine environment variables, not in `config.json`).
2. **Upgrade**: stop the running service, replace the installed source (or re-run `pip install --upgrade .` / `docker compose up -d --build`), validate your config with a dry-run check, and restart:
   ```bash
   python -m inframgt --config /etc/inframgt/config.json --check
   ```
3. **Retention & uninstall**: SQLite prunes samples and events older than `history.retention_days` hourly. Platform-specific uninstall steps are documented in [deploy/README.md](deploy/README.md#uninstalling).

## Testing

**263 automated tests** (240 Python + 23 Node), 0 skipped, 0 `ResourceWarning`s. Tests bind to loopback only and never touch the network beyond `127.0.0.1`.

```bash
# Python suite (240 tests: collector 82, adapters 47, backend 93, integration 18)
python -W error::ResourceWarning -m unittest discover -s tests -v
# or with pytest:
python -m pytest -v -p no:cacheprovider -W default

# Frontend syntax check & unit/VM suite (23 tests)
node --check web/app.js
node --test tests/test_frontend.mjs
```

Individual Python suites also run directly: `python tests/test_collector.py -v`, `python tests/test_adapters.py -v`, `python tests/test_backend.py -v`, `python tests/test_integration.py -v`. GitHub Actions CI (`.github/workflows/ci.yml`) runs the Python suite across Python 3.10, 3.12, and 3.13 on Linux, macOS, and Windows alongside Node 22 frontend tests and LF line-ending verification.

## Project layout

```
InfraMGT/
├── inframgt/
│   ├── __init__.py         Version marker (`__version__`).
│   ├── __main__.py         `python -m inframgt` entry point and CLI flags.
│   ├── config.py           Config loading, validation, auto-discovery, sanitizing.
│   ├── adapters.py         Inference-engine adapters, auto-detection, safe HTTP client.
│   ├── poller.py           Poll loop, normalization, transition events, SSE push.
│   ├── server.py           Read-only HTTP API, SSE stream, static dashboard.
│   ├── store.py            SQLite WAL history store, retention pruning, SQL bucketing.
│   └── models.py           Metric path registry, quality normalization, flattening.
├── web/                    Vanilla JS dashboard (`index.html`, `app.js`, `styles.css`).
├── tests/                  Python unittest suites (`test_*.py`) & Node frontend tests (`test_frontend.mjs`).
├── collector.py            Standalone cross-platform node collector (`serve` | `once`).
├── deploy/                 systemd units, `.env` templates, macOS launchd plist, Windows PS1 installer, `README.md`.
├── assets/                 Self-contained animated SVG graphics used by this README.
├── .github/workflows/      GitHub Actions CI (`ci.yml`).
├── Dockerfile              Non-root container image for the central server.
├── docker-compose.yml      Hardened loopback-published compose stack.
├── pyproject.toml          Package metadata and `inframgt` / `inframgt-collector` entry points.
├── example.config.json     Example multi-node configuration.
├── API.md                  Documented telemetry API and CLI reference.
├── SECURITY.md             Security policy and operational guidance.
├── LICENSE                 MIT License.
├── .gitattributes          LF line-ending normalization.
├── .gitignore              Local data, config, preview harness, `.env`, and editor files.
└── README.md               This file.
```

## Design decisions

1. **Single-process central server**: polling, persistence, JSON API, SSE, and static serving run in one Python process with no broker or worker pool to manage.
2. **SQLite WAL for history**: single file, concurrent readers, SQL `GROUP BY` bucketing, and automatic hourly retention pruning with no external database service.
3. **Zero third-party dependencies**: Python 3.10+ standard library only, keeping upgrades simple and supply-chain surface minimal.
4. **SSE over client polling**: one persistent stream pushes each poll cycle's full overview snapshot with automatic reconnect and clean shutdown.
5. **Strict CSP, zero external frontend assets**: dashboard cannot leak requests to third parties.
6. **Read-only API by construction**: only `GET` and `HEAD` on the server, and `GET` only on the collector.

## Known limitations

1. Engine-specific metrics are available only where the engine exposes them.
2. Ollama and MLX expose no request or token metrics, so `requests.*` and `tokens.*` stay `unavailable` there.
3. TensorFold and oMLX metric names are best-effort suffix matches and may change between engine versions.
4. Adapter paths are verified against mocks and fixtures in CI rather than live GPU engine instances.
5. The collector binds to `127.0.0.1` by default; pass `--tailscale` (fails fast if unavailable unless `--tailscale-fallback` is added) or an explicit `--bind` for network access.
6. Application-layer bearer auth is optional (`server.auth_token_env` / `--token-env`), fail-closed when configured; combine with Tailscale / `allowed_cidrs` and an HTTPS proxy where appropriate.
7. Platform coverage: Windows, Linux, and macOS are supported for both server and collector. GPU telemetry covers NVIDIA via `nvidia-smi` on Windows/Linux, macOS GPUs via `ioreg` (Apple Silicon exposes utilization and in-use memory only), and Linux AMD GPUs via amdgpu sysfs (`hwmon/hwmon*`). Other GPUs report an empty `gpus` list rather than an error. Windows reports all fixed local drives; Linux and macOS report `/` by default; extra mount paths can be added on any platform via `--disk-path` or `INFRAMGT_DISK_PATHS`.

## License

MIT — see [LICENSE](LICENSE).
