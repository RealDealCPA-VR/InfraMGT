"""Configuration loading, defaults and sanitizing for InfraMGT.

Secrets never live in the config file or config dict: token_env / api_key_env
name environment variables whose values are resolved at poll time only.
"""

import copy
import ipaddress
import json
import logging
import os
from pathlib import Path

log = logging.getLogger("inframgt.config")

DEFAULT_CONFIG = {
    "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": []},
    "poll": {"interval_s": 10, "timeout_s": 4},
    "history": {"enabled": True, "db_path": "data/inframgt.db", "retention_days": 14},
    "nodes": [],
    "endpoints": [],
}

VALID_ENGINES = ("auto", "omlx", "mlx", "tensorfold", "vllm", "ollama", "llamacpp", "openai")

# Keys that must never survive sanitizing (defense in depth; env var NAMES are kept).
_SECRET_KEYS = {"api_key", "token", "api_key_value", "token_value", "password",
                "secret", "authorization", "bearer"}


def load_config(path=None):
    """Load and normalize the JSON config.

    Resolution order for the path: explicit argument, then INFRAMGT_CONFIG,
    then ./config.json. If the file does not exist a default config is
    written to that path (and logged) and defaults are returned.

    Raises ValueError with a clear message on invalid JSON or shape.
    """
    if path is None:
        path = os.environ.get("INFRAMGT_CONFIG") or "config.json"
    p = Path(path)
    if not p.exists():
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
    return config


def _require_number(obj, key, default, minimum, where):
    value = obj.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("config %s.%s must be a number" % (where, key))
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
    host = server.get("host", "127.0.0.1")
    if not isinstance(host, str) or not host:
        raise ValueError("config server.host must be a non-empty string")
    server["host"] = host
    port = server.get("port", 8787)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("config server.port must be an integer between 0 and 65535")
    server["port"] = port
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
    history["enabled"] = bool(history.get("enabled", True))
    db_path = history.get("db_path") or DEFAULT_CONFIG["history"]["db_path"]
    if not isinstance(db_path, str) or not db_path:
        raise ValueError("config history.db_path must be a non-empty string")
    if not os.path.isabs(db_path):
        db_path = str((base_dir / db_path).resolve())
    history["db_path"] = db_path
    retention = history.get("retention_days", 14)
    if isinstance(retention, bool) or not isinstance(retention, (int, float)) or retention <= 0:
        raise ValueError("config history.retention_days must be a positive number")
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
        url = n.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError("node %r requires a non-empty string 'url'" % nid)
        n.setdefault("name", nid)
        n.setdefault("token_env", "")
        n.setdefault("role", "")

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
        base_url = ep.get("base_url")
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("endpoint %r requires a non-empty string 'base_url'" % eid)
        ep.setdefault("name", eid)
        ep.setdefault("api_key_env", "")
        engine = ep.setdefault("engine", "auto")
        if not isinstance(engine, str):
            raise ValueError("endpoint %r 'engine' must be a string" % eid)
        if engine not in VALID_ENGINES:
            log.warning("endpoint %s has unknown engine %r; treating as auto", eid, engine)
        if "node" in ep:
            node_ref = ep.pop("node")
            ep["nodes"] = [node_ref] if isinstance(node_ref, str) and node_ref else []
        nodes_list = ep.get("nodes", [])
        if not isinstance(nodes_list, list):
            raise ValueError("endpoint %r 'nodes' must be a list" % eid)
        ep["nodes"] = [s for s in nodes_list if isinstance(s, str)]
        for ref in ep["nodes"]:
            if ref not in node_ids:
                log.warning("endpoint %s references unknown node id %r", eid, ref)


def sanitized_config(config):
    """Deep copy of the config safe to expose: strips keys starting with '_'
    and any literal-secret key. Environment variable NAMES are kept."""
    def clean(obj):
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(k, str) and (k.startswith("_") or k.lower() in _SECRET_KEYS):
                    continue
                out[k] = clean(v)
            return out
        if isinstance(obj, list):
            return [clean(v) for v in obj]
        return copy.deepcopy(obj)

    return clean(config)
