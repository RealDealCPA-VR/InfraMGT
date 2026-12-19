# Deployment Notes

InfraMGT runs two processes: the node collector on each compute node, and the central server on the monitoring host. Both are plain Python 3.10+ with no third-party dependencies. Below are working setups for Linux, Windows, and macOS, plus Tailscale binding rules that apply everywhere.

Rule for every platform: bind both processes to the Tailscale IP (100.x.y.z) of the machine, or front them with `tailscale serve`. Never bind 0.0.0.0 on an untrusted network.

The collector can find its own Tailscale IP: run `python collector.py serve --tailscale --port 8788 --node-id <id> --token-env INFRAMGT_NODE_TOKEN`. This is the simplest secure way to run a node: it asks `tailscale ip -4` for the address, so no unit file or task needs a hardcoded IP. If the tailscale CLI is missing it falls back to 127.0.0.1 with a note on stderr. Pass either `--tailscale` or `--bind`, not both.

Quick local trial (no Tailscale): start the collector on loopback with `python collector.py serve --port 8788 --node-id test-node`, then start the server in another terminal from the repo root with `python -m inframgt --config config.json`. Open `http://127.0.0.1:8787` for the dashboard and `curl http://127.0.0.1:8788/health` for the collector. Everything stays on 127.0.0.1, so nothing leaves the machine.

## Linux (systemd)

1. Create a service user: `sudo useradd -r -s /usr/sbin/nologin inframgt`.
2. Copy the repository to `/opt/inframgt` and chown it to `inframgt`.
3. Edit `deploy/node-collector.service`: replace `<TAILSCALE_IP>` with the node's Tailscale IP and `CHANGEME` with the node id from your config. Alternatively, drop the `--bind` argument from `ExecStart` and add `--tailscale` so the collector detects the IP itself at startup.
4. Copy both unit files to `/etc/systemd/system/`.
5. Optional: create `/etc/inframgt/collector.env` with `INFRAMGT_NODE_TOKEN=<shared-secret>` and uncomment the `EnvironmentFile` line in the collector unit.
6. Reload and start: `sudo systemctl daemon-reload`, then `sudo systemctl enable --now node-collector.service` on each node, and `sudo systemctl enable --now inframgt.service` on the monitor host.
7. Check status: `systemctl status inframgt` and `journalctl -u inframgt -f`.

The server unit grants write access to `/etc/inframgt` because the history database defaults to `data/inframgt.db` relative to the config file. If you point `history.db_path` elsewhere, adjust `ReadWritePaths` in the unit.

## Windows (Task Scheduler)

Run the collector and server under `python.exe` (console visible) or `pythonw.exe` (no window). Example command lines, assuming the repo is at `C:\inframgt`:

1. Collector: `"C:\Python312\python.exe" "C:\inframgt\collector.py" serve --tailscale --port 8788 --node-id workstation --token-env INFRAMGT_NODE_TOKEN` (or use `--bind 100.64.0.10` instead of `--tailscale` if you prefer a fixed address).
2. Server: `"C:\Python312\python.exe" -m inframgt --config "C:\inframgt\config.json"` (run with `C:\inframgt` as the working directory, or use an absolute config path and start in that folder).

Register them with `schtasks`:

1. `schtasks /Create /TN "InfraMGT collector" /SC ONSTART /RU SYSTEM /TR "\"C:\Python312\python.exe\" \"C:\inframgt\collector.py\" serve --tailscale --port 8788 --node-id workstation --token-env INFRAMGT_NODE_TOKEN"`
2. `schtasks /Create /TN "InfraMGT server" /SC ONSTART /RU SYSTEM /TR "cmd /c cd /d C:\inframgt && \"C:\Python312\python.exe\" -m inframgt --config C:\inframgt\config.json"`

For finer control (working directory, restart on failure, delayed start), use the Task Scheduler GUI: Create Task, set the action to the same command lines, and set "Start in" to the repo folder.

Token setup: `setx INFRAMGT_NODE_TOKEN "<shared-secret>"`, then start a fresh shell so the variable is picked up.

Firewall: open the ports only for Tailscale peers, not for every interface. Example for the collector:

1. `netsh advfirewall firewall add rule name="InfraMGT collector" dir=in action=allow protocol=TCP localport=8788 remoteip=100.64.0.0/10`
2. Repeat for port 8787 with a rule named "InfraMGT server" if you do not bind the server to the Tailscale IP only.

## macOS (launchd)

No `brew services` formula is needed; launchd runs it directly. Save a plist like the sketch below as `/Library/LaunchDaemons/com.inframgt.collector.plist` (root-owned, `chown root:wheel`, mode 644). For the server, duplicate it with the server arguments and a different label. Pass the token with the `EnvironmentVariables` plist key (launchd's equivalent of an `EnvironmentFile`) or export it in a wrapper script; keep it off the command line.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.inframgt.collector</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/opt/inframgt/collector.py</string>
    <string>serve</string>
    <string>--tailscale</string>
    <string>--port</string><string>8788</string>
    <string>--node-id</string><string>mac-studio</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>EnvironmentVariables</key>
  <dict>
    <key>INFRAMGT_NODE_TOKEN</key><string>shared-secret</string>
  </dict>
</dict>
</plist>
```

Load it with `sudo launchctl load -w /Library/LaunchDaemons/com.inframgt.collector.plist`. Verify with `launchctl list | grep inframgt` and `curl http://127.0.0.1:8788/health`.

The example uses `--tailscale`: the collector resolves the node's Tailscale IPv4 at startup and falls back to `127.0.0.1` if the CLI is missing. The `tailscale` CLI is found on `PATH` and then in standard install locations, so the Tailscale app's binary at `/Applications/Tailscale.app/Contents/MacOS/Tailscale` is auto-detected on a stock macOS install.

macOS telemetry needs no sudo: CPU usage comes from `top -l 1 -n 0` (measured, with a load-average estimate as the fallback when `top` is unavailable) and Apple Silicon GPU data comes from `ioreg`, both runnable by any user.

## Tailscale binding

1. Find the machine's Tailscale IP with `tailscale ip -4`, or let the collector do it: pass `--tailscale` and it binds to that address automatically (falling back to 127.0.0.1 if the CLI is unavailable).
2. Pass a fixed address instead if you prefer: `--bind 100.x.y.z` for the collector, `--host 100.x.y.z` or `server.host` in the config for the server.
3. Alternatively, keep both on localhost and expose them with `tailscale serve`: `tailscale serve --bg --https 443 http://127.0.0.1:8787`. The dashboard and API then work over your tailnet without touching the firewall.
4. The server also accepts `server.allowed_cidrs` (for example `["100.64.0.0/10"]`) to reject clients outside the tailnet range. The collector accepts a shared bearer token via `--token-env` and the `Authorization` header.
5. Never expose either process to the public internet. The server is read-only, but it still reveals node inventory and load.
