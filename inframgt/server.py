"""Read-only HTTP API and static server for InfraMGT.

Exposes GET routes only (plus HEAD); never stores or returns prompts,
responses, secrets or API keys.
"""

import hmac
import ipaddress
import json
import logging
import math
import os
import queue
import re
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .models import (
    ENDPOINT_METRIC_PATHS,
    NODE_DISK_FIELDS,
    NODE_GPU_FIELDS,
    NODE_STATIC_PATHS,
)
from .poller import _endpoint_summary, build_overview

log = logging.getLogger("inframgt.server")

CSP = ("default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; "
       "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

MAX_HISTORY_POINTS = 300
MAX_SSE_SUBSCRIBERS = 64

NODE_METRIC_RE = re.compile(
    r"\A(?:"
    + "|".join(re.escape(p) for p in NODE_STATIC_PATHS)
    + r"|disks\.\d+\.(?:" + "|".join(re.escape(f) for f in NODE_DISK_FIELDS) + r")"
    + r"|gpus\.\d+\.(?:" + "|".join(re.escape(f) for f in NODE_GPU_FIELDS) + r")"
    + r")\Z"
)
ENDPOINT_METRIC_RE = re.compile(
    r"\A(?:" + "|".join(re.escape(p) for p in ENDPOINT_METRIC_PATHS) + r")\Z"
)

_LOG_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|api[-_]?key|access[-_]?token|auth[-_]?token|secret|key|password)=)[^&\s\"']+"
)

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}


def _redact_path(text):
    return _LOG_SECRET_RE.sub(r"\1***", str(text))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = (os.name != "nt")
    request_queue_size = 64

    def shutdown(self):
        ctx = getattr(self, "ctx", None)
        if isinstance(ctx, dict):
            poller = ctx.get("poller")
            if poller is not None and hasattr(poller, "close_subscribers"):
                poller.close_subscribers()
        super().shutdown()


class _ServerV6(_Server):
    address_family = socket.AF_INET6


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
    server_cls = _ServerV6 if ":" in str(host) else _Server
    server = server_cls((host, port), _Handler)
    server.ctx = {
        "config": config,
        "poller": poller,
        "store": store,
        "web_dir": web_dir,
        "cidrs": cidrs,
        "started_at": time.time(),
        "max_sse_subscribers": MAX_SSE_SUBSCRIBERS,
    }
    return server


class _Handler(BaseHTTPRequestHandler):
    server_version = "inframgt/" + __version__
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 15.0

    def log_message(self, fmt, *args):
        try:
            msg = fmt % args if args else str(fmt)
        except Exception:
            msg = str(fmt)
        log.debug("%s %s", self.address_string(), _redact_path(msg))

    # -- output helpers --------------------------------------------------------
    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)

    def _send_json(self, status, obj, extra=None):
        self._responded = True
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self._security_headers()
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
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
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        """Always emit JSON with security headers and CIDR enforcement."""
        self.close_connection = True
        if not getattr(self, "request_version", None) or self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        try:
            if not self._client_allowed():
                self._send_json(403, {"error": "forbidden"})
                return
            status = int(code)
            if status == 501:
                self._send_json(405, {"error": "read-only"}, extra={"Allow": "GET, HEAD"})
                return
            self._send_json(status, {"error": str(message or "bad request")})
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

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
        """Optional bearer-token gate (fail-closed when configured).

        If server.auth_token_env is non-empty, its environment variable must
        be set to a non-empty token and the request must present it via
        `Authorization: Bearer <t>` or `?token=<t>` (compared with
        hmac.compare_digest). If auth_token_env is non-empty but the env var
        is unset/empty, every protected request is denied (fail closed).
        """
        token_env = (self.server.ctx.get("config", {}).get("server", {})
                     .get("auth_token_env") or "").strip()
        if not token_env:
            return True
        expected = os.environ.get(token_env) or ""
        if not expected.strip():
            return False
        got = ""
        auth = self.headers.get("Authorization") or ""
        if auth[:7].lower() == "bearer ":
            got = auth[7:].strip()
        if not got:
            got = (parse_qs(parsed.query).get("token") or [""])[0]
        return hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8"))

    # -- request dispatch -------------------------------------------------------
    def handle_one_request(self):
        """Handle a single HTTP request, routing ALL non-GET/HEAD verbs
        (including TRACE, PROPFIND, CONNECT, etc.) through CIDR + JSON 405."""
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                self.requestline = ""
                self.request_version = "HTTP/1.0"
                self.command = ""
                self.send_error(414, "request URI too long")
                return
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            if self.command in ("GET", "HEAD"):
                self._dispatch()
            else:
                self._reject()
            try:
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.close_connection = True
        except (TimeoutError, socket.timeout) as e:
            self.log_error("Request timed out: %r", e)
            self.close_connection = True
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def _reject(self):
        self.close_connection = True
        if not self._client_allowed():
            self._send_json(403, {"error": "forbidden"})
            return
        self._send_json(405, {"error": "read-only"}, extra={"Allow": "GET, HEAD"})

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
                    self._send_json(401, {"error": "unauthorized"},
                                    extra={"WWW-Authenticate": "Bearer"})
                    return
                if path == "/api/v1/stream":
                    if self.command == "HEAD":
                        self._handle_stream_head()
                    else:
                        self._handle_stream()
                    return
                self._handle_api(path, parsed)
            else:
                self._handle_static(path)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("unhandled error serving %s", _redact_path(self.path))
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
            self.send_header("Cache-Control", "no-cache")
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
            self.send_header("Cache-Control", "no-cache")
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
            self._reject()
            return
        ctx = self.server.ctx
        poller = ctx["poller"]
        store = ctx["store"]
        state = poller.get_state()
        if path == "/api/v1/health":
            last_poll_age = (poller.last_poll_age_s()
                             if hasattr(poller, "last_poll_age_s") else None)
            self._send_json(200, {
                "status": "ok",
                "version": __version__,
                "time": self._now_iso(),
                "uptime_s": round(time.time() - ctx["started_at"], 3),
                "history_enabled": bool(store is not None and getattr(store, "enabled", False)),
                "last_poll_age_s": last_poll_age,
            })
        elif path == "/api/v1/overview":
            self._send_json(200, build_overview(state, store))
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
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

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
                if not any(item.get("endpoint_id") == eid for item in entry["loaded"]):
                    entry["loaded"].append({"endpoint_id": eid, "state": m.get("state")})
                for k in ("quantization", "context_length", "size_bytes"):
                    if entry[k] is None and m.get(k) is not None:
                        entry[k] = m.get(k)
            for m in ep.get("models_available") or []:
                entry = models.setdefault(m["id"], {"id": m["id"], "quantization": None,
                                                    "context_length": None, "size_bytes": None,
                                                    "loaded": [], "available": []})
                if eid not in entry["available"]:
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
        if not regex.fullmatch(metric):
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

        now = int(time.time())
        since = now - window
        min_step = max(5, int(math.ceil((window + 1) / float(MAX_HISTORY_POINTS))))
        while ((now // min_step) - (since // min_step) + 1) > MAX_HISTORY_POINTS:
            min_step += 1

        explicit_step = "step" in qs
        if explicit_step:
            try:
                step = int(qs["step"][0])
            except ValueError:
                self._send_json(400, {"error": "step must be an integer"})
                return
            if step < 5:
                self._send_json(400, {"error": "step must be at least 5 seconds"})
                return
            # Hard max_points=300 cap even when an explicit small step is requested.
            if step < min_step:
                step = min_step
            query_bucket_s = step
        else:
            step = max(min_step, int(math.ceil(window / float(MAX_HISTORY_POINTS) / 5.0)) * 5)
            while ((now // step) - (since // step) + 1) > MAX_HISTORY_POINTS:
                step += 5
            # When step is omitted, return raw points if <= MAX_HISTORY_POINTS,
            # else bucket in SQL down to <= MAX_HISTORY_POINTS.
            query_bucket_s = None

        points = []
        if store is not None and getattr(store, "enabled", False):
            points = store.query_history(
                ttype, tid, metric, since, now,
                max_points=MAX_HISTORY_POINTS,
                bucket_s=query_bucket_s,
            )
        self._send_json(200, {"target": target, "metric": metric,
                              "window_s": window, "step_s": step, "points": points})

    def _handle_events(self, parsed):
        ctx = self.server.ctx
        store = ctx["store"]
        poller = ctx["poller"]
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
        events = None
        if store is not None and getattr(store, "enabled", False):
            try:
                events = store.list_events(since_ts=since, limit=limit)
            except Exception:
                log.exception("failed to read events from history store")
        if events is None:
            mem = list((poller.get_state().get("events") or []))
            if since is not None:
                mem = [e for e in mem if e.get("ts", 0) >= since]
            events = mem[-limit:]
        self._send_json(200, {"events": events})

    # -- SSE ---------------------------------------------------------------------------
    def _handle_stream_head(self):
        self._responded = True
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle_stream(self):
        ctx = self.server.ctx
        poller = ctx["poller"]
        store = ctx["store"]
        max_subs = ctx.get("max_sse_subscribers", MAX_SSE_SUBSCRIBERS)
        q = queue.Queue(maxsize=10)
        added = poller.add_subscriber(q, max_subscribers=max_subs)
        if added is False:
            self.close_connection = True
            self._send_json(503, {"error": "too many stream subscribers"})
            return

        self._responded = True
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers()
        self.end_headers()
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
                    if payload is None:
                        break
                    self.wfile.write(b"event: state\ndata: " + payload.encode("utf-8") + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception:
            log.exception("SSE stream aborted")
        finally:
            poller.remove_subscriber(q)
            self.close_connection = True
