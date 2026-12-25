"""Polling engine: fetches collector and endpoint snapshots, normalizes them,
computes transition events, records history and maintains the live state.
"""

import json
import logging
import os
import queue
import socket
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from . import __version__
from .adapters import (
    HttpStatusError,
    ResponseTooLargeError,
    safe_http_get,
    scrub_text,
    scrub_url,
)
from .models import (
    ENDPOINT_METRIC_KEYS,
    ENDPOINT_REQUEST_KEYS,
    ENDPOINT_TOKEN_KEYS,
    flatten_endpoint_samples,
    flatten_node_samples,
    normalize_endpoint_quality,
    normalize_node_quality,
    num,
)

log = logging.getLogger("inframgt.poller")

AUTO_REPROBE_FAILURES = 2

_REQUEST_KEYS = ENDPOINT_REQUEST_KEYS
_TOKEN_KEYS = ENDPOINT_TOKEN_KEYS
_METRIC_KEYS = ENDPOINT_METRIC_KEYS


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_adapter_fetch(endpoint, timeout):
    """Lazily import the adapters module; never crash if it is missing."""
    try:
        from . import adapters
    except Exception:
        return {"reachable": False, "error": "adapter module unavailable"}
    try:
        return adapters.fetch_snapshot(endpoint, timeout)
    except Exception as e:
        return {"reachable": False, "error": scrub_text(str(e) or e.__class__.__name__, endpoint.get("api_key"))}


def _classify_error(e, secret=None):
    if isinstance(e, json.JSONDecodeError):
        return "invalid JSON"
    if isinstance(e, ResponseTooLargeError):
        return "response too large"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timed out"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, ConnectionResetError):
        return "connection reset"
    if isinstance(e, (HttpStatusError, urllib.error.HTTPError)):
        return "HTTP %s" % e.code
    if isinstance(e, urllib.error.URLError):
        reason = str(getattr(e, "reason", e)).lower()
        if "timed out" in reason or "timeout" in reason:
            return "timed out"
        if "refused" in reason:
            return "connection refused"
        if "no route to host" in reason or "network is unreachable" in reason:
            return "no route to host"
        if "getaddrinfo" in reason or "name or service not known" in reason \
                or "nodename nor servname" in reason:
            return "dns lookup failed"
        return "connection error"
    if isinstance(e, ValueError):
        return scrub_text(str(e) or "invalid value", secret)
    return scrub_text(str(e) or e.__class__.__name__, secret)


def _normalize_model(m, include_state):
    if not isinstance(m, dict):
        return None
    mid = m.get("id")
    if not mid:
        return None
    out = {
        "id": mid,
        "quantization": m.get("quantization"),
        "context_length": num(m.get("context_length")),
        "size_bytes": num(m.get("size_bytes")),
    }
    if include_state:
        out["state"] = m.get("state")
    return out


def build_overview(state, store=None):
    """Build the /api/v1/overview object from poller state."""
    nodes_dict = state.get("nodes") or {}
    eps_dict = state.get("endpoints") or {}
    nodes = list(nodes_dict.values())
    endpoints = list(eps_dict.values())
    now_ts = int(time.time())

    total_nodes = len(nodes)
    online_nodes = sum(1 for n in nodes if n.get("online"))
    total_eps = len(endpoints)
    healthy_eps = sum(1 for e in endpoints if e.get("reachable"))

    loaded_ids = set()
    available_ids = set()
    for e in endpoints:
        if not e.get("reachable"):
            continue
        for m in e.get("models_loaded") or []:
            if isinstance(m, dict) and m.get("id"):
                loaded_ids.add(m["id"])
                available_ids.add(m["id"])
        for m in e.get("models_available") or []:
            if isinstance(m, dict) and m.get("id"):
                available_ids.add(m["id"])

    def _sum(section, key, as_int=False):
        total = 0.0
        found = False
        for e in endpoints:
            sec = e.get(section)
            v = num(sec.get(key)) if isinstance(sec, dict) else None
            if v is not None:
                total += v
                found = True
        if not found:
            return None
        if as_int and float(total).is_integer():
            return int(total)
        return round(total, 3)

    cutoff = now_ts - 86400
    events_24h = None
    if store is not None and getattr(store, "enabled", False):
        try:
            events_24h = store.count_events_since(cutoff)
        except Exception:
            log.exception("failed to count events in history store")
    if events_24h is None:
        events_24h = sum(1 for e in (state.get("events") or []) if e.get("ts", 0) >= cutoff)

    if total_nodes + total_eps == 0 or state.get("generated_at") is None:
        status = "idle"
    elif online_nodes == total_nodes and healthy_eps == total_eps:
        status = "nominal"
    elif online_nodes == 0 and healthy_eps == 0:
        status = "outage"
    else:
        status = "degraded"

    return {
        "generated_at": state.get("generated_at") or _now_iso(),
        "status": status,
        "summary": {
            "nodes": {"total": total_nodes, "online": online_nodes},
            "endpoints": {"total": total_eps, "healthy": healthy_eps},
            "models": {"loaded": len(loaded_ids), "available": len(available_ids)},
            "requests": {"active": _sum("requests", "active", as_int=True),
                         "queued": _sum("requests", "queued", as_int=True)},
            "tokens": {"generation_per_sec": _sum("tokens", "generation_per_sec"),
                       "prompt_per_sec": _sum("tokens", "prompt_per_sec")},
            "events_24h": events_24h,
        },
        "nodes": nodes,
        "endpoints": [_endpoint_summary(e) for e in endpoints],
        "events": (state.get("events") or [])[-20:],
    }


def _endpoint_summary(endpoint):
    s = dict(endpoint)
    s.pop("models_available", None)
    s["models_available_count"] = len(endpoint.get("models_available") or [])
    return s


class Poller:
    """Polls nodes (collector snapshots) and endpoints (via adapters) and
    keeps the aggregated state. Read-only: only outbound GETs are issued and
    resolved secrets are never stored or logged."""

    def __init__(self, config, store, on_update=None, adapter_fetch=None):
        self.config = config
        self.store = store
        self._on_update = on_update
        self._adapter_fetch = adapter_fetch
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None
        self._executor = None
        self._subscribers = []
        self._detected = {}
        self._fail_counts = {}
        self._prev_tokens = {}
        self._prev_online = {}
        self._warned_missing_envs = set()
        self._last_prune = 0.0
        self._last_poll_ts = None

        initial_events = []
        if store is not None and getattr(store, "enabled", False):
            try:
                initial_events = store.list_events(limit=200)
            except Exception:
                log.exception("failed to load recent events from history store")

        initial_nodes, initial_eps = self._seed_initial_targets()
        self.state = {
            "generated_at": None,
            "nodes": initial_nodes,
            "endpoints": initial_eps,
            "events": initial_events,
        }

    def _seed_initial_targets(self):
        """Seed configured targets into initial state so detail routes do not
        return spurious 404s before the first poll completes."""
        nodes_cfg = self.config.get("nodes", [])
        eps_cfg = self.config.get("endpoints", [])
        bindings = {n["id"]: [] for n in nodes_cfg if isinstance(n, dict) and n.get("id")}
        for ep in eps_cfg:
            if not isinstance(ep, dict) or not ep.get("id"):
                continue
            for nid in ep.get("nodes", []):
                if nid in bindings and ep["id"] not in bindings[nid]:
                    bindings[nid].append(ep["id"])
        nodes = {}
        for n in nodes_cfg:
            if not isinstance(n, dict) or not n.get("id"):
                continue
            snap = self._offline_node_snapshot(n, None)
            snap["endpoints"] = list(bindings.get(n["id"], []))
            snap["notes"] = ["awaiting initial poll"]
            normalize_node_quality(snap)
            nodes[n["id"]] = snap
        eps = {}
        for ep in eps_cfg:
            if not isinstance(ep, dict) or not ep.get("id"):
                continue
            snap = self._endpoint_snapshot_from_result(
                {"reachable": False, "error": None, "notes": ["awaiting initial poll"]},
                ep,
            )
            normalize_endpoint_quality(snap)
            eps[ep["id"]] = snap
        return nodes, eps

    def _get_executor(self):
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=8,
                    thread_name_prefix="inframgt-poll",
                )
            return self._executor

    def _warn_missing_env_once(self, target_kind, target_id, field_name, env_name):
        key = (target_kind, target_id, env_name)
        should_warn = False
        with self._lock:
            if key not in self._warned_missing_envs:
                self._warned_missing_envs.add(key)
                should_warn = True
        if should_warn:
            log.warning(
                "%s %s: configured %s %r is unset or empty; polling without Authorization header",
                target_kind, target_id, field_name, env_name,
            )

    def _clear_missing_env_warning(self, target_kind, target_id, env_name):
        key = (target_kind, target_id, env_name)
        with self._lock:
            self._warned_missing_envs.discard(key)

    # -- subscribers (SSE) ---------------------------------------------------
    def add_subscriber(self, q, max_subscribers=None):
        with self._lock:
            if q in self._subscribers:
                return True
            if max_subscribers is not None and len(self._subscribers) >= max_subscribers:
                return False
            self._subscribers.append(q)
            return True

    def remove_subscriber(self, q):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _push_to_subscribers(self, payload):
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            if q.full():
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
            try:
                q.put_nowait(payload)
            except queue.Full:
                pass

    def close_subscribers(self):
        """Signal every active SSE subscriber to exit cleanly."""
        self._push_to_subscribers(None)

    # -- state ----------------------------------------------------------------
    def get_state(self):
        with self._lock:
            return self.state

    def last_poll_age_s(self):
        with self._lock:
            ts = self._last_poll_ts
        if ts is None:
            return None
        return round(max(0.0, time.time() - ts), 3)

    def _get_prev(self, section, target_id):
        with self._lock:
            prev = self.state.get(section, {}).get(target_id)
        return prev if isinstance(prev, dict) else None

    # -- nodes ----------------------------------------------------------------
    def _node_snapshot_from_payload(self, node_cfg, payload):
        os_info = payload.get("os") if isinstance(payload.get("os"), dict) else {}
        cpu = payload.get("cpu") if isinstance(payload.get("cpu"), dict) else {}
        mem = payload.get("memory") if isinstance(payload.get("memory"), dict) else {}
        gpus = []
        raw_gpus = payload.get("gpus")
        if isinstance(raw_gpus, list):
            for g in raw_gpus:
                if not isinstance(g, dict):
                    continue
                raw_idx = g.get("index")
                if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 0:
                    gpu_idx = raw_idx
                else:
                    gpu_idx = len(gpus)
                gpus.append({
                    "index": gpu_idx,
                    "name": g.get("name"),
                    "vendor": g.get("vendor"),
                    "memory_total_bytes": num(g.get("memory_total_bytes")),
                    "memory_used_bytes": num(g.get("memory_used_bytes")),
                    "utilization_pct": num(g.get("utilization_pct")),
                    "temperature_c": num(g.get("temperature_c")),
                    "power_w": num(g.get("power_w")),
                    "power_limit_w": num(g.get("power_limit_w")),
                    "fan_pct": num(g.get("fan_pct")),
                })
        disks = []
        raw_disks = payload.get("disks")
        if isinstance(raw_disks, list):
            for d in raw_disks:
                if not isinstance(d, dict):
                    continue
                disks.append({
                    "mount": d.get("mount"),
                    "total_bytes": num(d.get("total_bytes")),
                    "used_bytes": num(d.get("used_bytes")),
                })
        raw_notes = payload.get("notes")
        if isinstance(raw_notes, list):
            notes = [str(n) for n in raw_notes]
        elif isinstance(raw_notes, str) and raw_notes:
            notes = [raw_notes]
        else:
            notes = []
        quality = payload.get("quality")
        return {
            "id": node_cfg["id"],
            "name": node_cfg.get("name", node_cfg["id"]),
            "role": node_cfg.get("role", ""),
            "url": scrub_url(node_cfg.get("url")),
            "online": True,
            "error": None,
            "latency_ms": None,
            "last_seen": None,
            "collected_at": payload.get("collected_at"),
            "hostname": payload.get("hostname"),
            "os": {"name": os_info.get("name"), "version": os_info.get("version")},
            "uptime_s": num(payload.get("uptime_s")),
            "cpu": {"model": cpu.get("model"), "cores": num(cpu.get("cores")),
                    "usage_pct": num(cpu.get("usage_pct")), "load_1m": num(cpu.get("load_1m"))},
            "memory": {"total_bytes": num(mem.get("total_bytes")),
                       "used_bytes": num(mem.get("used_bytes")),
                       "available_bytes": num(mem.get("available_bytes")),
                       "usage_pct": num(mem.get("usage_pct"))},
            "gpus": gpus,
            "disks": disks,
            "quality": dict(quality) if isinstance(quality, dict) else {},
            "notes": notes,
            "endpoints": [],
        }

    @staticmethod
    def _offline_node_snapshot(node_cfg, prev):
        return {
            "id": node_cfg["id"],
            "name": node_cfg.get("name", node_cfg["id"]),
            "role": node_cfg.get("role", ""),
            "url": scrub_url(node_cfg.get("url")),
            "online": False,
            "error": None,
            "latency_ms": None,
            "last_seen": (prev or {}).get("last_seen"),
            "collected_at": None,
            "hostname": None,
            "os": {"name": None, "version": None},
            "uptime_s": None,
            "cpu": {"model": None, "cores": None, "usage_pct": None, "load_1m": None},
            "memory": {"total_bytes": None, "used_bytes": None,
                       "available_bytes": None, "usage_pct": None},
            "gpus": [],
            "disks": [],
            "quality": {},
            "notes": [],
            "endpoints": [],
        }

    def _poll_node(self, node_cfg, timeout):
        nid = node_cfg["id"]
        url = node_cfg["url"].rstrip("/") + "/v1/snapshot"
        headers = {"Accept": "application/json", "User-Agent": "inframgt/" + __version__}
        token = None
        env_name = node_cfg.get("token_env") or ""
        if env_name:
            token = (os.environ.get(env_name) or "").strip() or None
            if token:
                headers["Authorization"] = "Bearer " + token
                self._clear_missing_env_warning("node", nid, env_name)
            else:
                self._warn_missing_env_once("node", nid, "token_env", env_name)
        prev = self._get_prev("nodes", nid)
        start = time.monotonic()
        try:
            _, body = safe_http_get(url, headers=headers, timeout=timeout)
            latency_ms = round((time.monotonic() - start) * 1000.0, 1)
            payload = json.loads(body.decode("utf-8", "replace"))
            if not isinstance(payload, dict):
                raise ValueError("response is not a JSON object")
            snap = self._node_snapshot_from_payload(node_cfg, payload)
            snap["latency_ms"] = latency_ms
            snap["last_seen"] = _now_iso()
            normalize_node_quality(snap)
            return snap
        except Exception as e:
            err = _classify_error(e, secret=token)
            log.warning("node %s poll failed: %s", nid, err)
            snap = self._offline_node_snapshot(node_cfg, prev)
            snap["error"] = err
            normalize_node_quality(snap)
            return snap

    # -- endpoints ------------------------------------------------------------
    @staticmethod
    def _endpoint_snapshot_from_result(result, ep_cfg):
        result = result if isinstance(result, dict) else {}
        reachable = bool(result.get("reachable"))
        raw_notes = result.get("notes")
        if isinstance(raw_notes, list):
            notes = [str(n) for n in raw_notes]
        elif isinstance(raw_notes, str) and raw_notes:
            notes = [raw_notes]
        else:
            notes = []
        raw_caps = result.get("capabilities")
        caps = [str(c) for c in raw_caps] if isinstance(raw_caps, list) else []
        raw_loaded = result.get("models_loaded")
        raw_avail = result.get("models_available")
        req_obj = result.get("requests") if isinstance(result.get("requests"), dict) else {}
        tok_obj = result.get("tokens") if isinstance(result.get("tokens"), dict) else {}
        met_obj = result.get("metrics") if isinstance(result.get("metrics"), dict) else {}
        snap = {
            "id": ep_cfg["id"],
            "name": ep_cfg.get("name", ep_cfg["id"]),
            "engine": ep_cfg.get("engine", "auto"),
            "detected_engine": result.get("detected_engine"),
            "base_url": scrub_url(ep_cfg.get("base_url")),
            "nodes": list(ep_cfg.get("nodes", [])),
            "reachable": reachable,
            "error": result.get("error"),
            "latency_ms": num(result.get("latency_ms")),
            "last_seen": result.get("last_seen"),
            "capabilities": caps,
            "models_loaded": [m for m in (_normalize_model(x, True)
                                          for x in (raw_loaded if isinstance(raw_loaded, list) else [])) if m],
            "models_available": [m for m in (_normalize_model(x, False)
                                             for x in (raw_avail if isinstance(raw_avail, list) else [])) if m],
            "requests": {k: num(req_obj.get(k)) for k in _REQUEST_KEYS},
            "tokens": {k: num(tok_obj.get(k)) for k in _TOKEN_KEYS},
            "metrics": {k: num(met_obj.get(k)) for k in _METRIC_KEYS},
            "quality": dict(result.get("quality")) if isinstance(result.get("quality"), dict) else {},
            "notes": notes,
        }
        if not reachable:
            # A failed endpoint reports nothing: null metrics, no models.
            snap["requests"] = {k: None for k in _REQUEST_KEYS}
            snap["tokens"] = {k: None for k in _TOKEN_KEYS}
            snap["metrics"] = {k: None for k in _METRIC_KEYS}
            snap["models_loaded"] = []
            snap["models_available"] = []
            snap["capabilities"] = []
        return snap

    def _estimate_throughput(self, eid, snap):
        """Delta-based throughput estimation from token totals; never fabricates
        a rate when the engine restarted (total went backwards)."""
        tokens = snap["tokens"]
        now_mono = time.monotonic()
        tg = tokens.get("total_generation")
        tp = tokens.get("total_prompt")
        quality = snap.setdefault("quality", {})
        with self._lock:
            prev = self._prev_tokens.get(eid)
            self._prev_tokens[eid] = (now_mono, tg, tp)
        if prev is not None:
            dt = now_mono - prev[0]
            if tokens.get("generation_per_sec") is None and tg is not None \
                    and prev[1] is not None and dt > 0 and tg >= prev[1]:
                tokens["generation_per_sec"] = round((tg - prev[1]) / dt, 3)
                quality["tokens.generation_per_sec"] = "estimated"
            if tokens.get("prompt_per_sec") is None and tp is not None \
                    and prev[2] is not None and dt > 0 and tp >= prev[2]:
                tokens["prompt_per_sec"] = round((tp - prev[2]) / dt, 3)
                quality["tokens.prompt_per_sec"] = "estimated"

    def _poll_endpoint(self, ep_cfg, timeout):
        eid = ep_cfg["id"]
        api_key = None
        env_name = ep_cfg.get("api_key_env") or ""
        if env_name:
            api_key = (os.environ.get(env_name) or "").strip() or None
            if api_key:
                self._clear_missing_env_warning("endpoint", eid, env_name)
            else:
                self._warn_missing_env_once("endpoint", eid, "api_key_env", env_name)

        with self._lock:
            cached_detected = self._detected.get(eid)

        endpoint_input = {
            "id": eid,
            "name": ep_cfg.get("name", eid),
            "engine": ep_cfg.get("engine", "auto"),
            "base_url": ep_cfg.get("base_url"),
            "api_key": api_key,
            "nodes": list(ep_cfg.get("nodes", [])),
            "timeout_s": timeout,
            "detected_engine": cached_detected,
        }
        if self._adapter_fetch is not None:
            try:
                result = self._adapter_fetch(endpoint_input, timeout)
            except Exception as e:
                result = {"reachable": False, "error": scrub_text(str(e) or e.__class__.__name__, api_key)}
        else:
            result = _default_adapter_fetch(endpoint_input, timeout)

        snap = self._endpoint_snapshot_from_result(result, ep_cfg)
        if snap["reachable"]:
            snap["error"] = None
            snap["last_seen"] = _now_iso()
            detected = snap.get("detected_engine")
            with self._lock:
                self._fail_counts[eid] = 0
                if detected:
                    self._detected[eid] = detected
                else:
                    snap["detected_engine"] = self._detected.get(eid)
            self._estimate_throughput(eid, snap)
        else:
            if snap.get("error"):
                snap["error"] = scrub_text(snap["error"], api_key)
            snap["last_seen"] = (self._get_prev("endpoints", eid) or {}).get("last_seen")
            reprobed = False
            with self._lock:
                # Drop token baseline on outage so recovery never produces bogus
                # cross-outage instantaneous rates.
                self._prev_tokens.pop(eid, None)
                fails = self._fail_counts.get(eid, 0) + 1
                self._fail_counts[eid] = fails
                if ep_cfg.get("engine", "auto") == "auto" and fails >= AUTO_REPROBE_FAILURES:
                    if eid in self._detected:
                        self._detected.pop(eid, None)
                        reprobed = True
                    snap["detected_engine"] = None
                elif not snap.get("detected_engine"):
                    snap["detected_engine"] = self._detected.get(eid)
            if reprobed:
                log.info(
                    "endpoint %s failed %d consecutive polls; clearing cached detected_engine for re-probe",
                    eid, fails,
                )
        normalize_endpoint_quality(snap)
        return snap

    # -- polling ---------------------------------------------------------------
    def poll_once(self):
        with self._poll_lock:
            nodes_cfg = self.config.get("nodes", [])
            eps_cfg = self.config.get("endpoints", [])
            timeout = float(self.config.get("poll", {}).get("timeout_s", 4))

            node_snaps = {}
            ep_snaps = {}
            if nodes_cfg or eps_cfg:
                ex = self._get_executor()
                futures = {}
                for n in nodes_cfg:
                    futures[ex.submit(self._poll_node, n, timeout)] = ("node", n["id"])
                for ep in eps_cfg:
                    futures[ex.submit(self._poll_endpoint, ep, timeout)] = ("endpoint", ep["id"])
                for fut, (kind, tid) in futures.items():
                    snap = fut.result()
                    (node_snaps if kind == "node" else ep_snaps)[tid] = snap

            # Config ordering + node/endpoint bindings (deduplicated).
            bindings = {n["id"]: [] for n in nodes_cfg}
            for ep in eps_cfg:
                for nid in ep.get("nodes", []):
                    if nid in bindings and ep["id"] not in bindings[nid]:
                        bindings[nid].append(ep["id"])
            node_snaps = {n["id"]: node_snaps[n["id"]] for n in nodes_cfg}
            for nid, ids in bindings.items():
                node_snaps[nid]["endpoints"] = ids
            ep_snaps = {ep["id"]: ep_snaps[ep["id"]] for ep in eps_cfg}

            # Transition events (none on a healthy first poll).
            now_ts = int(time.time())
            new_events = []
            for nid, snap in node_snaps.items():
                key = ("node", nid)
                was = self._prev_online.get(key)
                if was is None:
                    if not snap["online"]:
                        new_events.append((now_ts, "node.offline", "error", "node", nid,
                                           "Node %s unreachable: %s" % (snap["name"], snap["error"])))
                elif was and not snap["online"]:
                    new_events.append((now_ts, "node.offline", "error", "node", nid,
                                       "Node %s unreachable: %s" % (snap["name"], snap["error"])))
                elif not was and snap["online"]:
                    new_events.append((now_ts, "node.online", "info", "node", nid,
                                       "Node %s back online" % snap["name"]))
                self._prev_online[key] = snap["online"]
            for eid, snap in ep_snaps.items():
                key = ("endpoint", eid)
                was = self._prev_online.get(key)
                if was is None:
                    if not snap["reachable"]:
                        new_events.append((now_ts, "endpoint.unreachable", "error", "endpoint", eid,
                                           "Endpoint %s unreachable: %s" % (snap["name"], snap["error"])))
                elif was and not snap["reachable"]:
                    new_events.append((now_ts, "endpoint.unreachable", "error", "endpoint", eid,
                                       "Endpoint %s unreachable: %s" % (snap["name"], snap["error"])))
                elif not was and snap["reachable"]:
                    new_events.append((now_ts, "endpoint.online", "info", "endpoint", eid,
                                       "Endpoint %s back online" % snap["name"]))
                self._prev_online[key] = snap["reachable"]

            for ts, kind, severity, ttype, tid, message in new_events:
                if self.store is not None:
                    try:
                        self.store.add_event(ts, kind, severity, ttype, tid, message)
                    except Exception:
                        log.exception("failed to persist event %s for %s:%s", kind, ttype, tid)

            with self._lock:
                prev_events = list(self.state.get("events") or [])
            state_events = prev_events + [
                {"ts": ts, "kind": kind, "severity": severity, "target_type": ttype,
                 "target_id": tid, "message": message}
                for ts, kind, severity, ttype, tid, message in new_events]
            state_events = state_events[-200:]

            # History samples (only from successful polls).
            if self.store is not None:
                rows = []
                for snap in node_snaps.values():
                    if snap["online"]:
                        rows.extend(flatten_node_samples(snap, now_ts))
                for snap in ep_snaps.values():
                    if snap["reachable"]:
                        rows.extend(flatten_endpoint_samples(snap, now_ts))
                if rows:
                    try:
                        self.store.record_samples_bulk(rows)
                    except Exception:
                        log.exception("failed to persist history samples")

            # Prune on first poll and at most hourly.
            now_mono = time.monotonic()
            if self._last_prune == 0.0 or (now_mono - self._last_prune) > 3600.0:
                self._last_prune = now_mono
                if self.store is not None and getattr(self.store, "enabled", False):
                    try:
                        retention = self.config.get("history", {}).get("retention_days", 14)
                        self.store.prune(retention, now_ts)
                    except Exception:
                        log.exception("history prune failed")

            new_state = {
                "generated_at": _now_iso(),
                "nodes": node_snaps,
                "endpoints": ep_snaps,
                "events": state_events,
            }
            with self._lock:
                self.state = new_state
                self._last_poll_ts = time.time()

            # Notify SSE subscribers with a compact overview payload.
            try:
                payload = json.dumps(build_overview(new_state, self.store), separators=(",", ":"))
                self._push_to_subscribers(payload)
            except Exception:
                log.exception("failed to push update to subscribers")
            if self._on_update is not None:
                try:
                    self._on_update(new_state)
                except Exception:
                    log.exception("on_update callback failed")

            return new_state

    # -- lifecycle ---------------------------------------------------------------
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _run():
            interval = float(self.config.get("poll", {}).get("interval_s", 10))
            while not self._stop_event.is_set():
                t0 = time.monotonic()
                try:
                    self.poll_once()
                except Exception:
                    log.exception("poll cycle failed")
                elapsed = time.monotonic() - t0
                self._stop_event.wait(max(0.1, interval - elapsed))

        self._thread = threading.Thread(target=_run, name="inframgt-poller", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        self.close_subscribers()
        if self._thread is not None:
            timeout_s = float(self.config.get("poll", {}).get("timeout_s", 4))
            self._thread.join(timeout=max(5.0, timeout_s + 2.0))
            self._thread = None
        with self._lock:
            ex = self._executor
            self._executor = None
        if ex is not None:
            ex.shutdown(wait=True, cancel_futures=True)
