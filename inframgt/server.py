"""Read-only HTTP API and static server for InfraMGT.

Exposes GET routes only (plus HEAD); never stores or returns prompts,
responses, secrets or API keys.
"""

import hmac
import ipaddress
import json
import math
import logging
import os
import queue
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .poller import _endpoint_summary, build_overview

log = logging.getLogger("inframgt.server")

CSP = ("default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

NODE_METRIC_RE = re.compile(
    r"^(cpu\.usage_pct|cpu\.load_1m|uptime_s"
    r"|memory\.(used_bytes|total_bytes|available_bytes|usage_pct)"
    r"|disks\.(\d+)\.(total_bytes|used_bytes)"
    r"|gpus\.(\d+)\.(memory_total_bytes|memory_used_bytes|utilization_pct|"
    r"temperature_c|power_w|power_limit_w|fan_pct))$")
ENDPOINT_METRIC_RE = re.compile(
    r"^(requests\.(active|queued|max_concurrency|total_completed|failed)"
    r"|tokens\.(prompt_per_sec|generation_per_sec|total_prompt|total_generation)"
    r"|metrics\.(gpu_memory_used_bytes|gpu_utilization_pct|memory_used_bytes|kv_cache_usage))$")

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def create_server(config, poller, store, web_dir=None, host=None, port=None):
    """Create the ThreadingHTTPServer. App context is attached as `server.ctx`."""
    if host is None:
        host = (config.get("server", {}).get("host") or "127.0.0.1")
    if port is None:
        port = int(config.get("server", {}).get("port", 8787))
    if web_dir is None:
        web_dir = Path(__file__).resolve().parent.parent / "web"
    web_dir = Path(web_dir)
    cidrs = []
    for c in (config.get("server", {}).get("allowed_cidrs") or []):
        cidrs.append(ipaddress.ip_network(c, strict=False))
    server = _Server((host, port), _Handler)
    server.ctx = {
        "config": config,
        "poller": poller,
        "store": store,
        "web_dir": web_dir,
        "cidrs": cidrs,
        "started_at": time.time(),
    }
    return server


class _Handler(BaseHTTPRequestHandler):
    server_version = "inframgt/" + __version__
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    # -- output helpers --------------------------------------------------------
    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)

    def _send_json(self, status, obj):
        self._responded = True
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_text(self, status, text, ctype="text/plain; charset=utf-8", extra=None):
        self._responded = True
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # -- access control ----------------------------------------------------------
    def _client_allowed(self):
        cidrs = self.server.ctx.get("cidrs") or []
        if not cidrs:
            return True
        ip = self.client_address[0] or ""
        if ip.startswith("::ffff:") and "." in ip:
            ip = ip[len("::ffff:"):]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(addr in net for net in cidrs)

    def _authorized(self, parsed):
        """Optional bearer-token gate. If server.auth_token_env is set and its
        env var has a non-empty value, the request must carry the token via
        `Authorization: Bearer <t>` or `?token=<t>` (compared with
        hmac.compare_digest). Returns True when no token is required."""
        token_env = (self.server.ctx.get("config", {}).get("server", {})
                     .get("auth_token_env") or "")
        if not token_env:
            return True
        expected = os.environ.get(token_env) or ""
        if not expected:
            return True
        got = ""
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            got = auth[7:].strip()
        if not got:
            got = (parse_qs(parsed.query).get("token") or [""])[0]
        return hmac.compare_digest(got, expected)

    # -- methods ------------------------------------------------------------------
    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def _reject(self):
        if not self._client_allowed():
            self._send_json(403, {"error": "forbidden"})
            return
        self._send_json(405, {"error": "read-only"})

    do_POST = _reject
    do_PUT = _reject
    do_DELETE = _reject
    do_PATCH = _reject
    do_OPTIONS = _reject

    def _dispatch(self):
        self._responded = False
        try:
            if not self._client_allowed():
                self._send_json(403, {"error": "forbidden"})
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/"):
                # Auth runs before any /api/ dispatch (including the SSE
                # stream); health stays exempt and static stays open.
                if path != "/api/v1/health" and not self._authorized(parsed):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if path == "/api/v1/stream" and self.command == "GET":
                    self._handle_stream()
                    return
                self._handle_api(path, parsed)
            else:
                self._handle_static(path)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("unhandled error serving %s", self.path)
            if not getattr(self, "_responded", False):
                try:
                    self._send_json(500, {"error": "internal error"})
                except OSError:
                    self.close_connection = True

    # -- static ---------------------------------------------------------------------
    def _handle_static(self, path):
        if path == "/favicon.ico":
            self._responded = True
            self.send_response(204)
            self._security_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        entry = STATIC_FILES.get(path)
        if entry is None:
            self._send_json(404, {"error": "not found"})
            return
        name, ctype = entry
        fpath = self.server.ctx["web_dir"] / name
        if fpath.is_file():
            data = fpath.read_bytes()
            self._responded = True
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self._security_headers()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        else:
            self._send_text(404, "web UI not installed")

    # -- API --------------------------------------------------------------------------
    def _handle_api(self, path, parsed):
        if self.command not in ("GET", "HEAD"):
            self._send_json(405, {"error": "read-only"})
            return
        ctx = self.server.ctx
        poller = ctx["poller"]
        state = poller.get_state()
        if path == "/api/v1/health":
            self._send_json(200, {
                "status": "ok",
                "version": __version__,
                "time": self._now_iso(),
                "uptime_s": round(time.time() - ctx["started_at"], 3),
            })
        elif path == "/api/v1/overview":
            self._send_json(200, build_overview(state, ctx["store"]))
        elif path == "/api/v1/nodes":
            self._send_json(200, {"generated_at": self._generated_at(state),
                                  "nodes": list((state.get("nodes") or {}).values())})
        elif path.startswith("/api/v1/nodes/"):
            nid = unquote(path[len("/api/v1/nodes/"):])
            node = (state.get("nodes") or {}).get(nid)
            if node is None:
                self._send_json(404, {"error": "not found"})
                return
            bound = [e for e in (state.get("endpoints") or {}).values()
                     if nid in (e.get("nodes") or [])]
            self._send_json(200, {"generated_at": self._generated_at(state), "node": node,
                                  "endpoints": [_endpoint_summary(e) for e in bound]})
        elif path == "/api/v1/endpoints":
            self._send_json(200, {"generated_at": self._generated_at(state),
                                  "endpoints": list((state.get("endpoints") or {}).values())})
        elif path.startswith("/api/v1/endpoints/"):
            eid = unquote(path[len("/api/v1/endpoints/"):])
            ep = (state.get("endpoints") or {}).get(eid)
            if ep is None:
                self._send_json(404, {"error": "not found"})
                return
            self._send_json(200, {"generated_at": self._generated_at(state), "endpoint": ep})
        elif path == "/api/v1/models":
            self._send_json(200, {"generated_at": self._generated_at(state),
                                  "models": self._aggregate_models(state)})
        elif path == "/api/v1/history":
            self._handle_history(parsed)
        elif path == "/api/v1/events":
            self._handle_events(parsed)
        elif path == "/api/v1/config":
            from .config import sanitized_config
            self._send_json(200, {"config": sanitized_config(ctx["config"])})
        else:
            self._send_json(404, {"error": "not found"})

    @staticmethod
    def _now_iso():
        return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())

    @staticmethod
    def _generated_at(state):
        return state.get("generated_at") or _Handler._now_iso()

    @staticmethod
    def _aggregate_models(state):
        models = {}
        for ep in (state.get("endpoints") or {}).values():
            if not ep.get("reachable"):
                continue
            eid = ep.get("id")
            for m in ep.get("models_loaded") or []:
                entry = models.setdefault(m["id"], {"id": m["id"], "quantization": None,
                                                    "context_length": None, "size_bytes": None,
                                                    "loaded": [], "available": []})
                entry["loaded"].append({"endpoint_id": eid, "state": m.get("state")})
                for k in ("quantization", "context_length", "size_bytes"):
                    if entry[k] is None and m.get(k) is not None:
                        entry[k] = m.get(k)
            for m in ep.get("models_available") or []:
                entry = models.setdefault(m["id"], {"id": m["id"], "quantization": None,
                                                    "context_length": None, "size_bytes": None,
                                                    "loaded": [], "available": []})
                entry["available"].append(eid)
                for k in ("quantization", "context_length", "size_bytes"):
                    if entry[k] is None and m.get(k) is not None:
                        entry[k] = m.get(k)
        return sorted(models.values(), key=lambda m: m["id"])

    def _handle_history(self, parsed):
        ctx = self.server.ctx
        store = ctx["store"]
        poller = ctx["poller"]
        qs = parse_qs(parsed.query)
        target = (qs.get("target") or [""])[0]
        metric = (qs.get("metric") or [""])[0]
        ttype, sep, tid = target.partition(":")
        if not sep or ttype not in ("node", "endpoint") or not tid:
            self._send_json(400, {"error": "target must be 'node:<id>' or 'endpoint:<id>'"})
            return
        state = poller.get_state()
        pool = (state.get("nodes") or {}) if ttype == "node" else (state.get("endpoints") or {})
        if tid not in pool:
            cfg_ids = {t.get("id") for t in ctx["config"].get(
                "nodes" if ttype == "node" else "endpoints", [])}
            if tid not in cfg_ids:
                self._send_json(400, {"error": "unknown target"})
                return
        regex = NODE_METRIC_RE if ttype == "node" else ENDPOINT_METRIC_RE
        if not regex.match(metric):
            self._send_json(400, {"error": "invalid metric for target type"})
            return
        window = 3600
        if "window" in qs:
            try:
                window = int(qs["window"][0])
            except ValueError:
                self._send_json(400, {"error": "window must be an integer"})
                return
        if window < 60 or window > 604800:
            self._send_json(400, {"error": "window must be between 60 and 604800 seconds"})
            return
        step = None
        if "step" in qs:
            try:
                step = int(qs["step"][0])
            except ValueError:
                self._send_json(400, {"error": "step must be an integer"})
                return
            if step < 5:
                self._send_json(400, {"error": "step must be at least 5 seconds"})
                return
        else:
            step = max(5, int(math.ceil(window / 300.0 / 5.0)) * 5)
        points = []
        if store is not None and getattr(store, "enabled", False):
            now = int(time.time())
            points = store.query_history(ttype, tid, metric, now - window, now, bucket_s=step)
        self._send_json(200, {"target": target, "metric": metric,
                              "window_s": window, "step_s": step, "points": points})

    def _handle_events(self, parsed):
        store = self.server.ctx["store"]
        qs = parse_qs(parsed.query)
        since = None
        if "since" in qs:
            try:
                since = int(qs["since"][0])
            except ValueError:
                self._send_json(400, {"error": "since must be a unix timestamp"})
                return
        limit = 50
        if "limit" in qs:
            try:
                limit = int(qs["limit"][0])
            except ValueError:
                self._send_json(400, {"error": "limit must be an integer"})
                return
        limit = max(1, min(500, limit))
        events = []
        if store is not None and getattr(store, "enabled", False):
            events = store.list_events(since_ts=since, limit=limit)
        self._send_json(200, {"events": events})

    # -- SSE ---------------------------------------------------------------------------
    def _handle_stream(self):
        poller = self.server.ctx["poller"]
        store = self.server.ctx["store"]
        self._responded = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        q = queue.Queue(maxsize=10)
        poller.add_subscriber(q)
        try:
            overview = build_overview(poller.get_state(), store)
            self.wfile.write(b"event: state\ndata: "
                             + json.dumps(overview, separators=(",", ":")).encode("utf-8")
                             + b"\n\n")
            self.wfile.flush()
            while True:
                try:
                    payload = q.get(timeout=15)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                else:
                    self.wfile.write(b"event: state\ndata: " + payload.encode("utf-8") + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception:
            log.exception("SSE stream aborted")
        finally:
            poller.remove_subscriber(q)
            self.close_connection = True
