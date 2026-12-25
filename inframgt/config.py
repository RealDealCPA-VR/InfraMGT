"""Configuration loading, defaults and sanitizing for InfraMGT.

Secrets never live in the config file or config dict: token_env / api_key_env
name environment variables whose values are resolved at poll time only.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .adapters import HttpStatusError, safe_http_get, scrub_url

log = logging.getLogger("inframgt.config")

# Ports probed by probe_local() when no explicit list is given.
DEFAULT_PROBE_PORTS = [8788, 11434, 8000, 8001, 8080, 1234]

DEFAULT_CONFIG = {
    "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": [], "auto_discover": True,
               "auth_token_env": ""},
    "poll": {"interval_s": 10, "timeout_s": 4},
    "history": {"enabled": True, "db_path": "data/inframgt.db", "retention_days": 14},
    "nodes": [],
    "endpoints": [],
}

VALID_ENGINES = ("auto", "omlx", "mlx", "tensorfold", "vllm", "ollama", "llamacpp", "openai")

# Keys that must never survive sanitizing (defense in depth; env var NAMES are kept).
_SECRET_KEYS = {
    "api_key", "token", "api_key_value", "token_value", "password",
    "secret", "authorization", "bearer",
    "auth_token", "access_token", "x_api_key", "x-api-key",
    "refresh_token", "client_secret", "private_key",
}


def validate_host(host):
    """Validate and return a non-empty bind host string."""
    if not isinstance(host, str) or not host.strip():
        raise ValueError("config server.host must be a non-empty string")
    return host.strip()


def validate_port(port):
    """Validate and return a TCP port integer in 0..65535."""
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("config server.port must be an integer between 0 and 65535")
    return port


def _validate_http_url(url, where):
    if not isinstance(url, str) or not url.strip():
        raise ValueError("%s requires a non-empty http:// or https:// URL" % where)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("%s must use an http:// or https:// URL with a host" % where)
    return url


def load_config(path=None, create_if_missing=True):
    """Load and normalize the JSON config.

    Resolution order for the path: explicit argument, then INFRAMGT_CONFIG,
    then ./config.json. When create_if_missing is True and the file does not
    exist, a default config is written to that path (and logged) and defaults
    are returned.

    Raises ValueError with a clear message on invalid JSON, missing file
    (when create_if_missing=False), or invalid shape.
    """
    if not path:
        path = os.environ.get("INFRAMGT_CONFIG") or "config.json"
    p = Path(path)
    created = False
    if not p.exists():
        if not create_if_missing:
            raise ValueError("config file %s not found" % p)
        created = True
        log.info("config file %s not found; creating default config", p.resolve())
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
        except OSError as e:
            raise ValueError("cannot create default config file %s: %s" % (p, e))
        config = copy.deepcopy(DEFAULT_CONFIG)
    else:
        try:
            raw = p.read_text(encoding="utf-8")
        except OSError as e:
            raise ValueError("cannot read config file %s: %s" % (p, e))
        try:
            config = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError("invalid JSON in config file %s: %s" % (p, e))
    if not isinstance(config, dict):
        raise ValueError("config file %s must contain a JSON object at the top level" % p)
    config["_config_path"] = str(p.resolve())
    _normalize(config, p.resolve().parent)
    _maybe_auto_discover(
        config,
        config_path=p if created else None,
        raw_db_path=DEFAULT_CONFIG["history"]["db_path"] if created else None,
    )
    return config


def _require_number(obj, key, default, minimum, where):
    value = obj.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("config %s.%s must be a finite number" % (where, key))
    if value < minimum:
        raise ValueError("config %s.%s must be >= %s" % (where, key, minimum))
    return value


def _normalize(config, base_dir):
    # --- server -------------------------------------------------------------
    server = config.get("server")
    if server is None:
        server = {}
        config["server"] = server
    if not isinstance(server, dict):
        raise ValueError("config 'server' must be an object")
    server["host"] = validate_host(server.get("host", "127.0.0.1"))
    server["port"] = validate_port(server.get("port", 8787))
    cidrs = server.get("allowed_cidrs", [])
    if not isinstance(cidrs, list):
        raise ValueError("config server.allowed_cidrs must be a list")
    for c in cidrs:
        if not isinstance(c, str):
            raise ValueError("config server.allowed_cidrs entries must be strings")
        try:
            ipaddress.ip_network(c, strict=False)
        except ValueError as e:
            raise ValueError("config server.allowed_cidrs entry %r is not a valid CIDR: %s" % (c, e))
    server["allowed_cidrs"] = cidrs
    auto = server.get("auto_discover", True)
    if not isinstance(auto, bool):
        raise ValueError("config server.auto_discover must be a boolean")
    server["auto_discover"] = auto
    # auth_token_env: NAME of an env var holding the bearer token (optional).
    # The value never lives in the config; empty string disables token auth.
    token_env = server.get("auth_token_env", "")
    if not isinstance(token_env, str):
        raise ValueError("config server.auth_token_env must be a string")
    server["auth_token_env"] = token_env

    # --- poll ---------------------------------------------------------------
    poll = config.get("poll")
    if poll is None:
        poll = {}
        config["poll"] = poll
    if not isinstance(poll, dict):
        raise ValueError("config 'poll' must be an object")
    poll["interval_s"] = _require_number(poll, "interval_s", 10, 0.1, "poll")
    poll["timeout_s"] = _require_number(poll, "timeout_s", 4, 0.1, "poll")

    # --- history ------------------------------------------------------------
    history = config.get("history")
    if history is None:
        history = {}
        config["history"] = history
    if not isinstance(history, dict):
        raise ValueError("config 'history' must be an object")
    enabled = history.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("config history.enabled must be a boolean")
    history["enabled"] = enabled
    if "db_path" not in history:
        db_path = DEFAULT_CONFIG["history"]["db_path"]
    else:
        db_path = history["db_path"]
    if not isinstance(db_path, str) or not db_path.strip():
        raise ValueError("config history.db_path must be a non-empty string")
    if not os.path.isabs(db_path):
        db_path = str((base_dir / db_path).resolve())
    history["db_path"] = db_path
    retention = history.get("retention_days", 14)
    if isinstance(retention, bool) or not isinstance(retention, (int, float)) \
            or not math.isfinite(retention) or retention <= 0:
        raise ValueError("config history.retention_days must be a finite positive number")
    history["retention_days"] = retention

    # --- nodes --------------------------------------------------------------
    nodes = config.get("nodes")
    if nodes is None:
        nodes = []
        config["nodes"] = nodes
    if not isinstance(nodes, list):
        raise ValueError("config 'nodes' must be a list")
    node_ids = set()
    for n in nodes:
        if not isinstance(n, dict):
            raise ValueError("each entry in config 'nodes' must be an object")
        nid = n.get("id")
        if not isinstance(nid, str) or not nid:
            raise ValueError("each node requires a non-empty string 'id'")
        if nid in node_ids:
            raise ValueError("duplicate node id %r in config" % nid)
        node_ids.add(nid)
        n["url"] = _validate_http_url(n.get("url"), "node %r 'url'" % nid)

        name = n.get("name")
        if name is None:
            n["name"] = nid
        elif not isinstance(name, str):
            raise ValueError("node %r 'name' must be a string" % nid)
        elif not name:
            n["name"] = nid

        role = n.get("role")
        if role is None:
            n["role"] = ""
        elif not isinstance(role, str):
            raise ValueError("node %r 'role' must be a string" % nid)

        tok = n.get("token_env")
        if tok is None:
            n["token_env"] = ""
        elif not isinstance(tok, str):
            raise ValueError("node %r 'token_env' must be a string" % nid)

    # --- endpoints ----------------------------------------------------------
    endpoints = config.get("endpoints")
    if endpoints is None:
        endpoints = []
        config["endpoints"] = endpoints
    if not isinstance(endpoints, list):
        raise ValueError("config 'endpoints' must be a list")
    endpoint_ids = set()
    for ep in endpoints:
        if not isinstance(ep, dict):
            raise ValueError("each entry in config 'endpoints' must be an object")
        eid = ep.get("id")
        if not isinstance(eid, str) or not eid:
            raise ValueError("each endpoint requires a non-empty string 'id'")
        if eid in endpoint_ids:
            raise ValueError("duplicate endpoint id %r in config" % eid)
        endpoint_ids.add(eid)
        ep["base_url"] = _validate_http_url(ep.get("base_url"), "endpoint %r 'base_url'" % eid)

        name = ep.get("name")
        if name is None:
            ep["name"] = eid
        elif not isinstance(name, str):
            raise ValueError("endpoint %r 'name' must be a string" % eid)
        elif not name:
            ep["name"] = eid

        api_env = ep.get("api_key_env")
        if api_env is None:
            ep["api_key_env"] = ""
        elif not isinstance(api_env, str):
            raise ValueError("endpoint %r 'api_key_env' must be a string" % eid)

        engine = ep.get("engine", "auto")
        if engine is None:
            engine = "auto"
        if not isinstance(engine, str):
            raise ValueError("endpoint %r 'engine' must be a string" % eid)
        norm_engine = engine.strip().lower()
        if norm_engine in VALID_ENGINES:
            ep["engine"] = norm_engine
        else:
            log.warning("endpoint %s has unknown engine %r; treating as auto", eid, engine)
            ep["engine"] = "auto"

        if "nodes" in ep:
            raw_nodes = ep["nodes"]
            if not isinstance(raw_nodes, list):
                raise ValueError("endpoint %r 'nodes' must be a list" % eid)
            nodes_list = list(raw_nodes)
        else:
            nodes_list = []

        if "node" in ep:
            node_ref = ep.pop("node")
            if node_ref is not None:
                if not isinstance(node_ref, str):
                    raise ValueError("endpoint %r 'node' must be a string" % eid)
                if node_ref:
                    nodes_list.insert(0, node_ref)

        deduped = []
        seen_refs = set()
        for s in nodes_list:
            if not isinstance(s, str):
                raise ValueError("endpoint %r 'nodes' entries must be strings" % eid)
            if not s or s in seen_refs:
                continue
            seen_refs.add(s)
            deduped.append(s)
        ep["nodes"] = deduped
        for ref in ep["nodes"]:
            if ref not in node_ids:
                log.warning("endpoint %s references unknown node id %r", eid, ref)


def _write_discovered_config(config, p, raw_db_path=None):
    """Persist a newly created config after discovery added entries.

    Writes the normalized config (without the internal _config_path key,
    preserving relative db_path when provided) as pretty JSON. Logs a warning
    and returns False on failure; never raises. Only ever called for a config
    file this call created."""
    try:
        to_write = copy.deepcopy({k: v for k, v in config.items() if k != "_config_path"})
        if raw_db_path and isinstance(to_write.get("history"), dict):
            to_write["history"]["db_path"] = raw_db_path
        p.write_text(json.dumps(to_write, indent=2) + "\n", encoding="utf-8")
        return True
    except Exception as e:
        log.warning("could not write discovered entries to config file %s: %s", p, e)
        return False


def _maybe_auto_discover(config, config_path=None, raw_db_path=None):
    """Run local service discovery when enabled and the config is empty.

    Never raises. Skipped entirely when INFRAMGT_NO_DISCOVERY is set to a
    truthy value (used by tests and offline environments). When config_path
    is given (the config file was newly created by load_config) and discovery
    added entries, the config is written back so the user gets a real starter
    config.json containing the discovered entries."""
    try:
        env_flag = os.environ.get("INFRAMGT_NO_DISCOVERY", "")
        if env_flag and env_flag.lower() not in ("0", "false", "no", "off"):
            return
        if not config.get("server", {}).get("auto_discover", True):
            return
        if config.get("nodes") or config.get("endpoints"):
            return
        discovered = probe_local()
        added = apply_auto_discovery(config, discovered)
        if added["nodes"] or added["endpoints"]:
            if config_path is not None and _write_discovered_config(
                    config, config_path, raw_db_path=raw_db_path):
                log.info("auto-discovered %d local nodes, %d endpoints; "
                         "written to %s",
                         added["nodes"], added["endpoints"], config_path)
            else:
                log.info("auto-discovered %d local nodes, %d endpoints; "
                         "edit config.json to customize",
                         added["nodes"], added["endpoints"])
    except Exception:
        log.debug("auto-discovery skipped", exc_info=True)


def _http_get_json(url, timeout, headers=None):
    """GET a local discovery URL (bypassing HTTP_PROXY, no redirects, byte-capped)
    and parse JSON. Returns (status, parsed, text) or None on network error.
    HTTP error responses (e.g. 401) are returned with their parsed JSON body
    and closed sockets. Never raises."""
    req_headers = {"User-Agent": "inframgt/1.0"}
    if headers:
        req_headers.update(headers)
    try:
        status, body = safe_http_get(
            url,
            headers=req_headers,
            timeout=timeout,
            max_bytes=1024 * 1024,
            bypass_proxy=True,
            read_error_body=True,
        )
    except HttpStatusError as e:
        status, body = e.code, e.body
    except Exception:
        return None
    text = body.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        parsed = None
    return status, parsed, text


def _is_collector_snapshot(data):
    return isinstance(data, dict) and (
        data.get("schema") == "inframgt.collector.v1"
        or ("node_id" in data and "cpu" in data)
    )


def _probe_collector(base, timeout):
    """Probe a collector /v1/snapshot endpoint, handling optional token auth."""
    res = _http_get_json(base + "/v1/snapshot", timeout)
    if not res:
        return None
    status, parsed, _ = res
    if status == 200 and _is_collector_snapshot(parsed):
        return {"id": "local", "name": "Local node", "url": base,
                "token_env": "", "role": "local"}
    if status == 401 and isinstance(parsed, dict) and parsed.get("error") == "unauthorized":
        env_tok = (os.environ.get("INFRAMGT_NODE_TOKEN") or "").strip()
        if env_tok:
            auth_res = _http_get_json(
                base + "/v1/snapshot",
                timeout,
                headers={"Authorization": "Bearer " + env_tok},
            )
            if auth_res and auth_res[0] == 200 and _is_collector_snapshot(auth_res[1]):
                return {"id": "local", "name": "Local node", "url": base,
                        "token_env": "INFRAMGT_NODE_TOKEN", "role": "local"}
        log.warning(
            "local collector detected at %s returned HTTP 401 unauthorized; "
            "set INFRAMGT_NODE_TOKEN or configure nodes[].token_env matching collector --token-env",
            base,
        )
    return None


def _probe_one(port, timeout):
    """Probe one port for a known local service. Returns (node_or_None,
    endpoint_or_None). Never raises."""
    base = "http://127.0.0.1:%d" % port
    # InfraMGT collector on 8788.
    if port == 8788:
        return _probe_collector(base, timeout), None
    # Ollama.
    if port == 11434:
        res = _http_get_json(base + "/api/tags", timeout)
        if res and res[0] == 200 and isinstance(res[1], dict) and isinstance(res[1].get("models"), list):
            return None, ({"id": "ollama-local", "name": "Ollama (local)", "engine": "ollama",
                           "base_url": base, "api_key_env": ""})
        return None, None
    # vLLM (8000/8001).
    if port in (8000, 8001):
        res = _http_get_json(base + "/v1/models", timeout)
        models_ok = bool(res and res[0] == 200 and isinstance(res[1], dict)
                         and isinstance(res[1].get("data"), list))
        if not models_ok:
            return None, None
        metrics = _http_get_json(base + "/metrics", timeout)
        is_vllm = bool(metrics and metrics[0] == 200 and isinstance(metrics[2], str)
                       and "vllm:" in metrics[2])
        if is_vllm:
            return None, ({"id": "vllm-local", "name": "vLLM (local)", "engine": "vllm",
                           "base_url": base, "api_key_env": ""})
        return None, ({"id": "openai-local", "name": "OpenAI-compatible (local)", "engine": "auto",
                       "base_url": base, "api_key_env": ""})
    # llama.cpp server.
    if port == 8080:
        res = _http_get_json(base + "/props", timeout)
        if res and res[0] == 200 and isinstance(res[1], dict) and (
                "default_generation_settings" in res[1] or "total_slots" in res[1]):
            return None, ({"id": "llamacpp-local", "name": "llama.cpp (local)", "engine": "llamacpp",
                           "base_url": base, "api_key_env": ""})
        return None, None
    # Generic OpenAI-compatible (LM Studio on 1234 and custom ports).
    res = _http_get_json(base + "/v1/models", timeout)
    if res and res[0] == 200 and isinstance(res[1], dict) and isinstance(res[1].get("data"), list):
        return None, ({"id": "openai-local", "name": "OpenAI-compatible (local)", "engine": "openai",
                       "base_url": base, "api_key_env": ""})
    # Custom non-default ports may also host a collector (e.g. non-8788 port or tests).
    if port not in DEFAULT_PROBE_PORTS:
        node = _probe_collector(base, timeout)
        if node is not None:
            return node, None
    return None, None


def probe_local(http_timeout=2.0, ports=None):
    """Probe 127.0.0.1 for known local services and return what was found.

    Returns a dict {"nodes": [...], "endpoints": [...]} containing only the
    entries actually discovered. Pure stdlib, parallel threads, bypasses
    HTTP_PROXY, and every exception is swallowed: this never raises."""
    ports = list(ports) if ports else list(DEFAULT_PROBE_PORTS)
    nodes = []
    endpoints = []
    results = {}
    try:
        with ThreadPoolExecutor(max_workers=min(len(ports), 8) or 1) as pool:
            futures = {pool.submit(_probe_one, p, http_timeout): p for p in ports}
            for fut, port in futures.items():
                try:
                    results[port] = fut.result()
                except Exception:
                    results[port] = (None, None)
    except Exception:
        return {"nodes": nodes, "endpoints": endpoints}

    seen_node_urls = set()
    seen_node_ids = set()
    for port in ports:
        node = results.get(port, (None, None))[0]
        if not node:
            continue
        if node.get("url") in seen_node_urls:
            continue
        seen_node_urls.add(node.get("url"))
        if node["id"] in seen_node_ids:
            new_id = "%s-%d" % (node["id"], port)
            node["id"] = new_id
            name = node.get("name") or new_id
            if str(port) not in name:
                node["name"] = "%s (port %d)" % (name, port)
        seen_node_ids.add(node["id"])
        nodes.append(node)

    seen_urls = set()
    seen_ids = set()
    for port in ports:
        ep = results.get(port, (None, None))[1]
        if not ep:
            continue
        if ep["base_url"] in seen_urls:
            continue
        seen_urls.add(ep["base_url"])
        if ep["id"] in seen_ids:
            # Two services advertise the same id (e.g. two OpenAI-compatible
            # servers): rename the later one to carry the port. The first
            # occurrence keeps its id and name.
            new_id = "%s-%d" % (ep["id"], port)
            ep["id"] = new_id
            name = ep.get("name") or new_id
            if str(port) not in name:
                name = "%s (port %d)" % (name, port)
            ep["name"] = name
        seen_ids.add(ep["id"])
        endpoints.append(ep)
    node_ids = [n["id"] for n in nodes]
    for ep in endpoints:
        ep["nodes"] = list(node_ids)
    return {"nodes": nodes, "endpoints": endpoints}


def apply_auto_discovery(config, discovered):
    """Merge discovered nodes/endpoints into config in place.

    Only applies when config["server"]["auto_discover"] is truthy AND the
    config has no nodes and no endpoints (user intent is preserved). Duplicates
    are skipped by node id / url and endpoint id / base_url. Returns counts
    {"nodes": n, "endpoints": m} of entries added. Never touches anything else.
    """
    counts = {"nodes": 0, "endpoints": 0}
    try:
        if not isinstance(config, dict):
            return counts
        if not config.get("server", {}).get("auto_discover", True):
            return counts
        if config.get("nodes") or config.get("endpoints"):
            return counts
        new_nodes = [n for n in (discovered.get("nodes") or []) if isinstance(n, dict) and n.get("id")]
        new_endpoints = [e for e in (discovered.get("endpoints") or []) if isinstance(e, dict) and e.get("id")]
        existing_nodes = config.setdefault("nodes", [])
        existing_endpoints = config.setdefault("endpoints", [])
        if not isinstance(existing_nodes, list):
            existing_nodes = config["nodes"] = []
        if not isinstance(existing_endpoints, list):
            existing_endpoints = config["endpoints"] = []
        node_ids = {n.get("id") for n in existing_nodes if isinstance(n, dict)}
        node_urls = {n.get("url") for n in existing_nodes if isinstance(n, dict)}
        ep_ids = {e.get("id") for e in existing_endpoints if isinstance(e, dict)}
        ep_urls = {e.get("base_url") for e in existing_endpoints if isinstance(e, dict)}
        for n in new_nodes:
            if n["id"] in node_ids or n.get("url") in node_urls:
                continue
            entry = {"id": n["id"], "name": n.get("name") or n["id"], "url": n.get("url", ""),
                     "token_env": n.get("token_env", ""), "role": n.get("role", "")}
            existing_nodes.append(entry)
            node_ids.add(entry["id"])
            node_urls.add(entry["url"])
            counts["nodes"] += 1
        for e in new_endpoints:
            if e["id"] in ep_ids or e.get("base_url") in ep_urls:
                continue
            entry = {"id": e["id"], "name": e.get("name") or e["id"], "engine": e.get("engine", "auto"),
                     "base_url": e.get("base_url", ""), "api_key_env": e.get("api_key_env", ""),
                     "nodes": list(e.get("nodes") or [])}
            existing_endpoints.append(entry)
            ep_ids.add(entry["id"])
            ep_urls.add(entry["base_url"])
            counts["endpoints"] += 1
    except Exception:
        log.debug("apply_auto_discovery failed", exc_info=True)
    return counts


def _tailscale_bin() -> str | None:
    """Return a usable tailscale executable path, or None.

    shutil.which first, then common install locations: the macOS app bundle
    and Homebrew paths, Windows Program Files, Linux standard paths.
    Mirrors collector._tailscale_bin. Never raises.
    """
    try:
        ts = shutil.which("tailscale")
        if ts:
            return ts
        if sys.platform == "darwin":
            candidates = (
                "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                "/usr/local/bin/tailscale",
                "/opt/homebrew/bin/tailscale",
            )
        elif os.name == "nt":
            candidates = (
                r"C:\Program Files\Tailscale\tailscale.exe",
                r"C:\Program Files (x86)\Tailscale\tailscale.exe",
            )
        else:
            candidates = ("/usr/bin/tailscale", "/usr/local/bin/tailscale")
        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate
        return None
    except Exception:
        return None


def tailscale_ip() -> str | None:
    """Return this machine's Tailscale IPv4 address, or None.

    Runs `tailscale ip -4` with a 2 second timeout. Pure stdlib; never raises.
    """
    try:
        ts = _tailscale_bin()
        cmd = [ts, "ip", "-4"] if ts else ["tailscale", "ip", "-4"]
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            check=False,
        )
        if out.returncode != 0:
            return None
        for line in (out.stdout or "").splitlines():
            candidate = line.strip()
            if not candidate:
                continue
            try:
                ipaddress.IPv4Address(candidate)
                return candidate
            except ValueError:
                continue
        return None
    except Exception:
        return None


def sanitized_config(config):
    """Deep copy of the config safe to expose: strips keys starting with '_',
    strips any literal-secret key, and scrubs embedded credentials/tokens from
    URLs. Environment variable NAMES are kept."""
    def clean(obj, key_name=None):
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(k, str) and (k.startswith("_") or k.lower() in _SECRET_KEYS):
                    continue
                out[k] = clean(v, k if isinstance(k, str) else None)
            return out
        if isinstance(obj, list):
            return [clean(v) for v in obj]
        if isinstance(obj, str) and key_name is not None and (
                key_name.lower() in ("url", "base_url") or key_name.lower().endswith("_url")):
            return scrub_url(obj)
        return copy.deepcopy(obj)

    return clean(config)
