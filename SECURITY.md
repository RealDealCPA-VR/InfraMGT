# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| 0.1.x   | Yes       |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately through GitHub Security Advisories on the repository (`https://github.com/RealDealCPA-VR/InfraMGT/security/advisories/new`). Include:

- A clear description of the issue and affected component (`collector.py`, `inframgt/*`, `web/*`, or deployment templates).
- Minimal reproduction steps or proof of concept.
- Potential impact and any suggested remediation.

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.

## Security Model & Operational Guidance

InfraMGT is designed as a **read-only, private-network monitoring tool**:

- **No content inspection**: neither the collector nor the server reads user files, model prompts, completions, or process command-line arguments.
- **Secrets stay out of config**: `config.json` stores environment variable *names* (`token_env`, `api_key_env`, `auth_token_env`), never secret values, and `/api/v1/config` strips secret keys and URL userinfo.
- **Fail-closed authentication**:
  - `collector.py serve --token-env NAME` exits non-zero if `NAME` is unset or empty.
  - `server.auth_token_env` in `config.json` fails closed if the referenced variable is unset or empty.
- **Private binding**: bind both processes to your Tailscale IP (`--tailscale`) or `127.0.0.1` behind `tailscale serve` or an HTTPS reverse proxy. Do not expose plain HTTP ports to the public internet.
- **CIDR allowlisting**: combine `server.allowed_cidrs` and collector `--allowed-cidrs` with bearer tokens for defense in depth.
- **Browser token (`?token=`) tradeoff**: browser `EventSource` (SSE) does not support custom `Authorization` headers, so the web UI supports authenticating via bearer token stored in `sessionStorage` or `?token=` query parameter (immediately stripped from the browser bar via `history.replaceState`). Be aware that query parameters can appear in reverse-proxy access logs; prefer Tailscale ACLs / CIDR allowlists and HTTPS reverse proxies that redact query strings.
- **Outbound HTTP safety**: the poller restricts targets to `http://` / `https://`, blocks HTTP redirects so `Authorization` headers cannot leak cross-origin, and caps response sizes.
- **Least-privilege services**: run systemd units as an unprivileged `inframgt` user with `/opt/inframgt` owned by `root:root`, lock `.env` files to `0640` (`root:inframgt`) and macOS launchd plists to `0600` (`root:wheel`), and avoid `SYSTEM` on Windows (`deploy/install-windows.ps1` defaults to `NT AUTHORITY\LOCAL SERVICE`).
