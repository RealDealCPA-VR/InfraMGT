# Deployment Notes

InfraMGT runs two processes: the node collector (`collector.py`) on each compute node, and the central monitoring server (`python -m inframgt`) on the monitoring host. Both require Python 3.10+ and use the standard library only.

## Core Security Rules

- **Bind privately**: bind both processes to the machine's Tailscale IPv4 address (`100.x.y.z`), or bind to `127.0.0.1` and front the dashboard with `tailscale serve`. Never bind `0.0.0.0` on an untrusted network.
- **Fail-closed tokens**:
  - Passing `--token-env NAME` to `collector.py serve` **fails closed** (exits `1`) if `NAME` is unset or empty, so a misconfigured environment file can never silently leave a node unauthenticated.
  - Setting `server.auth_token_env` in `config.json` likewise fails closed when the referenced environment variable is unset or empty.
- **Fail-fast `--tailscale`**: both `collector.py serve --tailscale` and `python -m inframgt --tailscale` exit non-zero (`1`) if the Tailscale IPv4 address cannot be resolved, so `systemd`, `launchd`, or Task Scheduler retries until `tailscaled` is ready instead of silently falling back to `127.0.0.1` forever. Pass `--tailscale-fallback` on the collector only for interactive local development. Pass either `--tailscale` or `--bind`/`--host`, not both on the collector.

### Quick Local Trial (No Tailscale)

Start the collector on loopback:

```bash
python3 collector.py serve --port 8788 --node-id test-node
```

In a second terminal from the repository root, initialize and start the server:

```bash
python3 -m inframgt --init
python3 -m inframgt --config config.json
```

Open `http://127.0.0.1:8787` for the dashboard and `curl http://127.0.0.1:8788/health` for the collector.

---

## Linux (systemd)

Checked-in unit and environment templates live in `deploy/`:

- [inframgt.service](inframgt.service)
- [node-collector.service](node-collector.service)
- [inframgt.env.example](inframgt.env.example)
- [collector.env.example](collector.env.example)

### Install Steps

1. Create a dedicated system user:
   ```bash
   sudo useradd -r -s /usr/sbin/nologin inframgt
   ```
2. Install the repository to `/opt/inframgt` owned by `root:root` so the daemon user can read code but **cannot modify its own Python files**:
   ```bash
   sudo cp -a . /opt/inframgt
   sudo chown -R root:root /opt/inframgt
   sudo chmod -R a+rX /opt/inframgt
   ```
3. Create `/etc/inframgt` (readable by group `inframgt`, writable only by `root`):
   ```bash
   sudo install -d -m 750 -o root -g inframgt /etc/inframgt
   ```
4. **On each compute node** (collector):
   - Copy `deploy/collector.env.example` to `/etc/inframgt/collector.env`, set a strong `INFRAMGT_NODE_TOKEN` (and optional `INFRAMGT_DISK_PATHS`), and lock permissions:
     ```bash
     sudo cp /opt/inframgt/deploy/collector.env.example /etc/inframgt/collector.env
     sudo chown root:inframgt /etc/inframgt/collector.env
     sudo chmod 640 /etc/inframgt/collector.env
     ```
   - Install `deploy/node-collector.service` to `/etc/systemd/system/`. It uses `--tailscale`, `SupplementaryGroups=video render` (for GPU device access; remove `render` if your distro lacks that group), `After=tailscaled.service`, and `ProtectSystem=strict`. Replace `%H` in `--node-id %H` if your node ID in `config.json` differs from the hostname.
   - Start and enable:
     ```bash
     sudo systemctl daemon-reload
     sudo systemctl enable --now node-collector.service
     ```
   - Verify with the node's Tailscale IP and bearer token:
     ```bash
     TS_IP=$(tailscale ip -4)
     sudo sh -c '. /etc/inframgt/collector.env && curl -fsS -H "Authorization: Bearer $INFRAMGT_NODE_TOKEN" "http://'"$TS_IP"':8788/health"'
     ```
5. **On the monitoring host** (central server):
   - Create `/etc/inframgt/config.json` (starting from `example.config.json` or `python3 -m inframgt --init --config /etc/inframgt/config.json`) and set:
     ```json
     "history": {
       "enabled": true,
       "db_path": "/var/lib/inframgt/inframgt.db",
       "retention_days": 14
     }
     ```
     `inframgt.service` uses `StateDirectory=inframgt` (creating `/var/lib/inframgt` owned by `inframgt:inframgt`) and `ProtectSystem=strict` + `ReadOnlyPaths=/etc/inframgt`, so SQLite writes stay isolated in `/var/lib/inframgt` while `/etc/inframgt` stays read-only.
   - Copy `deploy/inframgt.env.example` to `/etc/inframgt/inframgt.env` and set `INFRAMGT_NODE_TOKEN` (plus optional `INFRAMGT_API_TOKEN` for `server.auth_token_env` and any engine `api_key_env` values):
     ```bash
     sudo cp /opt/inframgt/deploy/inframgt.env.example /etc/inframgt/inframgt.env
     sudo chown root:inframgt /etc/inframgt/config.json /etc/inframgt/inframgt.env
     sudo chmod 640 /etc/inframgt/config.json /etc/inframgt/inframgt.env
     ```
   - Install `deploy/inframgt.service` to `/etc/systemd/system/`. Append `--tailscale` to `ExecStart` if you want the server bound directly to the Tailscale IP instead of `server.host`.
   - Start and enable:
     ```bash
     sudo systemctl daemon-reload
     sudo systemctl enable --now inframgt.service
     sudo systemctl status inframgt.service
     journalctl -u inframgt.service -f
     ```

---

## macOS (launchd)

A ready-to-edit plist template is checked in at [com.inframgt.collector.plist](com.inframgt.collector.plist).

1. **Require Python 3.10+**: macOS's stock `/usr/bin/python3` is Python 3.9 and will not run InfraMGT. Install Python 3.10+ (for example `brew install python@3.12`) and use `/opt/homebrew/bin/python3` (Apple Silicon) or `/usr/local/bin/python3` (Intel).
2. Install the repository to `/opt/inframgt` owned by `root:wheel`:
   ```bash
   sudo cp -a . /opt/inframgt
   sudo chown -R root:wheel /opt/inframgt
   sudo chmod -R a+rX /opt/inframgt
   ```
3. Copy `deploy/com.inframgt.collector.plist` to `/Library/LaunchDaemons/com.inframgt.collector.plist`, set `--node-id` (for example `mac-studio`), verify the Python 3.10+ binary path, and replace `INFRAMGT_NODE_TOKEN` in `EnvironmentVariables`. Note that `ProgramArguments` **must** include `--token-env INFRAMGT_NODE_TOKEN` alongside the `EnvironmentVariables` key so bearer auth is enabled.
4. Restrict plist permissions so the secret token is **not world-readable**:
   ```bash
   sudo chown root:wheel /Library/LaunchDaemons/com.inframgt.collector.plist
   sudo chmod 600 /Library/LaunchDaemons/com.inframgt.collector.plist
   ```
5. Load the daemon:
   ```bash
   sudo launchctl bootstrap system /Library/LaunchDaemons/com.inframgt.collector.plist
   ```
   (On older macOS versions without `bootstrap`, use `sudo launchctl load -w /Library/LaunchDaemons/com.inframgt.collector.plist`.)
6. Verify using the node's Tailscale IP and bearer token:
   ```bash
   sudo launchctl print system/com.inframgt.collector
   TS_IP=$(/Applications/Tailscale.app/Contents/MacOS/Tailscale ip -4)
   curl -fsS -H "Authorization: Bearer $INFRAMGT_NODE_TOKEN" "http://${TS_IP}:8788/health"
   ```

The collector auto-detects the Tailscale binary on `PATH` and in `/Applications/Tailscale.app/Contents/MacOS/Tailscale`, `/opt/homebrew/bin/tailscale`, and `/usr/local/bin/tailscale`.

macOS telemetry requires no `sudo`: CPU usage comes from `top -l 2 -n 0` (calibrated second sample, falling back to single-sample `top` then load average), memory from `sysctl` + `vm_stat`, and GPU metrics from `ioreg`.

For the central server on macOS, duplicate the plist with label `com.inframgt.server`, `--config /etc/inframgt/config.json`, Python 3.10+, and `chmod 600`.

---

## Windows (PowerShell & Task Scheduler)

### Recommended: Automated Least-Privilege Install Script

Use [install-windows.ps1](install-windows.ps1) from an **elevated PowerShell** prompt. It runs tasks under `NT AUTHORITY\LOCAL SERVICE` (least privilege instead of `SYSTEM`), writes secrets to **Machine** scope so service accounts can read them, delays startup 15s for Tailscale, configures automatic restart on failure, and restricts Windows Firewall to `100.64.0.0/10`:

```powershell
# Node collector
.\deploy\install-windows.ps1 -Role Collector -InstallDir C:\inframgt `
    -NodeId workstation -Token "<shared-secret>" -Tailscale -ConfigureFirewall

# Central server (after creating C:\inframgt\config.json via `python -m inframgt --init`)
.\deploy\install-windows.ps1 -Role Server -InstallDir C:\inframgt `
    -ConfigPath C:\inframgt\config.json -Tailscale -ConfigureFirewall
```

You can also pass `-Account "<DOMAIN\dedicated-user>"` if you prefer a dedicated local/domain service account. To remove the task and firewall rule later, run with `-Uninstall`.

### Manual Setup Notes

If configuring Task Scheduler manually:

- **Token environment variable**: use **Machine** scope (`setx /M INFRAMGT_NODE_TOKEN "<shared-secret>"` from an elevated prompt), **not** plain `setx` without `/M`. Plain `setx` writes to `HKCU` (current user only), which is invisible to service accounts (`LOCAL SERVICE` / `SYSTEM`). Restart the scheduled task after updating Machine environment variables.
- **Least privilege**: prefer `NT AUTHORITY\LOCAL SERVICE` or a dedicated non-admin local account over `NT AUTHORITY\SYSTEM`. Ensure the account has read access to `C:\inframgt` (and write access to `C:\inframgt\data` for the server's SQLite history DB).
- **Firewall**: allow inbound TCP only from Tailscale peers (`100.64.0.0/10`):
  ```powershell
  netsh advfirewall firewall add rule name="InfraMGT Collector" dir=in action=allow protocol=TCP localport=8788 remoteip=100.64.0.0/10
  netsh advfirewall firewall add rule name="InfraMGT Server" dir=in action=allow protocol=TCP localport=8787 remoteip=100.64.0.0/10
  ```

---

## Tailscale Binding, CIDR Filtering & Server Auth

1. **Direct Tailscale bind**:
   - Collector: `python3 collector.py serve --tailscale --port 8788 --node-id <id> --token-env INFRAMGT_NODE_TOKEN` (optionally add `--allowed-cidrs 100.64.0.0/10` for defense in depth).
   - Server: `python3 -m inframgt --init --tailscale` (or `--init --host 100.x.y.z`) and `python3 -m inframgt --tailscale --config /etc/inframgt/config.json`.
2. **`tailscale serve` proxy (HTTPS on your tailnet)**:
   - Keep the server bound to `127.0.0.1:8787` and include `"127.0.0.1/32"` and `"::1/128"` in `server.allowed_cidrs` (matching `example.config.json`), then run:
     ```bash
     tailscale serve --bg --https 443 http://127.0.0.1:8787
     ```
   - Note: if `server.allowed_cidrs` only lists `["100.64.0.0/10"]` while `server.host` is `"127.0.0.1"`, local requests and `tailscale serve` proxied requests arrive from `127.0.0.1` and receive `403 forbidden`.
3. **Central server bearer auth**:
   - Set `"auth_token_env": "INFRAMGT_API_TOKEN"` under `server` in `config.json` and export `INFRAMGT_API_TOKEN` in `/etc/inframgt/inframgt.env` (or Machine env / launchd plist). All `/api/v1/*` routes except `/api/v1/health` then require the bearer token.

---

## Docker (Central Server)

A minimal non-root `Dockerfile` and hardened `docker-compose.yml` are included in the repository root for running the central server. By default, `docker-compose.yml` publishes `127.0.0.1:8787:8787` (loopback only), mounts `./config.json` read-only, and persists history in a named volume mounted at `/data` (set `"db_path": "/data/inframgt.db"` in `config.json`).

Run the node collector directly on each bare-metal host (via systemd, launchd, or Task Scheduler) rather than inside a container so it has direct access to host CPU, GPU, and disk telemetry.

---

## Upgrades, Backup & Uninstall

### Upgrading

1. Back up your config and history database (below).
2. Stop the service (`systemctl stop inframgt node-collector`, `launchctl bootout`, or `Stop-ScheduledTask`).
3. Replace `/opt/inframgt` (or `C:\inframgt`) with the updated release, preserving `root:root` ownership on Linux (`root:wheel` on macOS).
4. Validate config before restarting the server:
   ```bash
   sudo -u inframgt /usr/bin/python3 -m inframgt --config /etc/inframgt/config.json --check --no-history
   ```
5. Restart the service and confirm `/api/v1/health` and `/health`.

### Backing Up History (SQLite WAL-Safe)

Never copy a live SQLite `.db` file without its `-wal`/`-shm` files. Use SQLite's online backup command:

```bash
sqlite3 /var/lib/inframgt/inframgt.db ".backup '/tmp/inframgt-backup-$(date +%Y%m%d).db'"
```

Also back up `/etc/inframgt/config.json` (secrets live in `.env` files / launchd plists / Machine env vars, not in `config.json`).

### Uninstalling

- **Linux (systemd)**:
  ```bash
  sudo systemctl disable --now inframgt.service node-collector.service
  sudo rm -f /etc/systemd/system/inframgt.service /etc/systemd/system/node-collector.service
  sudo systemctl daemon-reload
  sudo rm -rf /opt/inframgt /etc/inframgt /var/lib/inframgt
  sudo userdel inframgt
  ```
- **macOS (launchd)**:
  ```bash
  sudo launchctl bootout system /Library/LaunchDaemons/com.inframgt.collector.plist
  sudo rm -f /Library/LaunchDaemons/com.inframgt.collector.plist /var/log/inframgt-collector.log
  sudo rm -rf /opt/inframgt
  ```
- **Windows**:
  ```powershell
  .\deploy\install-windows.ps1 -Role Collector -Uninstall
  .\deploy\install-windows.ps1 -Role Server -Uninstall
  # Optionally remove Machine env vars and C:\inframgt:
  [Environment]::SetEnvironmentVariable("INFRAMGT_NODE_TOKEN", $null, "Machine")
  ```
