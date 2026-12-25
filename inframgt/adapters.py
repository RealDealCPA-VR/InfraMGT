"""Inference-engine adapters for InfraMGT (Python 3.10+ standard library only).

Single public entry point::

    fetch_snapshot(endpoint: dict, timeout: float) -> dict

The endpoint dict carries: id, name, engine, base_url, api_key (resolved
string or None), nodes, timeout_s and detected_engine (a previously
auto-detected engine id or None). The returned dict has exactly the keys
the poller normalizes (see inframgt/poller.py).

Safety: only outbound GETs are issued, only to http/https URLs under the
configured base_url origin, redirects are strictly disabled so the optional
``Authorization: Bearer`` header can never cross origins, and response reads
are byte-capped. Only model-metadata and metrics endpoints are read; no
prompt or generated content is requested, stored or logged. API keys never
appear in error strings or anywhere in the returned snapshot.

Conventions
-----------
- kv_cache_usage is stored as a percentage 0..100. Engines that report a
  0..1 fraction (vLLM's gpu_cache_usage_perc / kv_cache_usage_perc, generic
  kv_cache_usage gauges, bare utilization ratios) are converted (value * 100).
- Token totals are cumulative counters. Per-second rates are taken from
  explicit rate gauges when an engine exposes them (llama.cpp), otherwise
  left null so the poller can estimate them from deltas.
- Every numeric path carries a quality entry: "measured" (reported by the
  engine), "estimated" (inferred, e.g. from the model name) or
  "unavailable" (null).

Engines
-------
- ollama: native API (/api/version, /api/tags, /api/ps). Ollama exposes no
  request-queue or token metrics, so requests.* and tokens.* stay null.
- vllm: OpenAI-compatible /v1/models plus the Prometheus /metrics endpoint
  (vllm:* metric names; counts summed across label series, ratio/percentage
  gauges averaged).
- llamacpp: llama.cpp server: /props, /health, /slots, /v1/models and the
  optional Prometheus /metrics (llamacpp:* or bare metric names).
- mlx: mlx-lm OpenAI-compatible server; no stats endpoint exists, so the
  served model is treated as loaded and requests/tokens/metrics stay null.
- omlx: OpenAI-compatible with optional /v1/models/status or /status and
  optional Prometheus metrics. Probe failures (404) never make the
  endpoint unreachable once /v1/models succeeded.
- tensorfold: treated as OpenAI-compatible with optional /metrics; the
  engine-specific metric names (tensorfold_*) are best-effort suffix
  matches and may change between versions.
- openai: generic OpenAI-compatible servers (LM Studio, KoboldCpp,
  LocalAI, ...). Only /v1/models is required; /metrics and /health are
  optional probes whose failure is ignored once /v1/models succeeded.
- auto: signature probes in a fixed order (ollama, vllm, llama.cpp, then
  OpenAI-compatible with owned_by sniffing) within a single timeout budget,
  reusing probe responses, then dispatches to the matching adapter.
"""

import json
import math
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from .models import (
    ENDPOINT_METRIC_KEYS,
    ENDPOINT_QUALITY_PATHS,
    ENDPOINT_REQUEST_KEYS,
    ENDPOINT_TOKEN_KEYS,
    num as _num,
)

__all__ = [
    "fetch_snapshot",
    "safe_http_get",
    "HttpStatusError",
    "ResponseTooLargeError",
    "scrub_url",
    "scrub_text",
]

MAX_RESPONSE_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap on outbound reads

# Every numeric telemetry path the snapshot carries (derived from models.py).
_QUALITY_PATHS = ENDPOINT_QUALITY_PATHS
_REQUEST_KEYS = ENDPOINT_REQUEST_KEYS
_TOKEN_KEYS = ENDPOINT_TOKEN_KEYS
_METRIC_KEYS = ENDPOINT_METRIC_KEYS
_NUMERIC_SECTIONS = ("requests", "tokens", "metrics")

# Ratio / percentage gauge suffixes averaged (not summed) across Prometheus series.
_RATIO_METRIC_SUFFIXES = (
    "kv_cache_usage_perc",
    "gpu_cache_usage_perc",
    "kv_cache_usage",
    "gpu_utilization_pct",
    "gpu_utilization",
)

# Prometheus suffix tables: (metric-name suffix, snapshot path). Order
# matters: more specific suffixes first; outer loop over suffixes honors it.
_VLLM_SUFFIXES = (
    ("num_requests_running", "requests.active"),
    ("num_requests_waiting", "requests.queued"),
    ("max_num_seqs", "requests.max_concurrency"),
    ("request_success_total", "requests.total_completed"),
    ("request_failure_total", "requests.failed"),
    ("generation_tokens_total", "tokens.total_generation"),
    ("prompt_tokens_total", "tokens.total_prompt"),
    ("gpu_memory_usage_bytes", "metrics.gpu_memory_used_bytes"),
    ("gpu_memory_used_bytes", "metrics.gpu_memory_used_bytes"),
    ("kv_cache_usage_perc", "metrics.kv_cache_usage"),
    ("gpu_cache_usage_perc", "metrics.kv_cache_usage"),
)

_OMLX_SUFFIXES = (
    ("num_requests_running", "requests.active"),
    ("num_requests_waiting", "requests.queued"),
    ("generation_tokens_total", "tokens.total_generation"),
    ("prompt_tokens_total", "tokens.total_prompt"),
)

_TENSORFOLD_SUFFIXES = (
    ("requests_running", "requests.active"),
    ("requests_active", "requests.active"),
    ("requests_waiting", "requests.queued"),
    ("requests_queued", "requests.queued"),
    ("tokens_generated_total", "tokens.total_generation"),
    ("tokens_generation_total", "tokens.total_generation"),
    ("generation_tokens_total", "tokens.total_generation"),
    ("tokens_prompt_total", "tokens.total_prompt"),
    ("prompt_tokens_total", "tokens.total_prompt"),
    ("gpu_memory_used_bytes", "metrics.gpu_memory_used_bytes"),
    ("gpu_memory_usage_bytes", "metrics.gpu_memory_used_bytes"),
    ("gpu_utilization_pct", "metrics.gpu_utilization_pct"),
    ("gpu_utilization", "metrics.gpu_utilization_pct"),
    ("max_concurrency", "requests.max_concurrency"),
)

_GENERIC_SUFFIXES = (
    ("num_requests_running", "requests.active"),
    ("requests_running", "requests.active"),
    ("requests_active", "requests.active"),
    ("num_requests_waiting", "requests.queued"),
    ("requests_waiting", "requests.queued"),
    ("requests_queued", "requests.queued"),
    ("generation_tokens_total", "tokens.total_generation"),
    ("tokens_generated_total", "tokens.total_generation"),
    ("prompt_tokens_total", "tokens.total_prompt"),
    ("gpu_memory_used_bytes", "metrics.gpu_memory_used_bytes"),
    ("gpu_memory_usage_bytes", "metrics.gpu_memory_used_bytes"),
    ("gpu_utilization_pct", "metrics.gpu_utilization_pct"),
    ("gpu_utilization", "metrics.gpu_utilization_pct"),
    ("kv_cache_usage_perc", "metrics.kv_cache_usage"),
    ("gpu_cache_usage_perc", "metrics.kv_cache_usage"),
    ("kv_cache_usage", "metrics.kv_cache_usage"),
    ("max_concurrency", "requests.max_concurrency"),
)

_SENSITIVE_QUERY_WORDS = (
    "token", "key", "secret", "pass", "pwd", "auth", "bearer", "credential", "sig"
)
_USERINFO_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+@")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:api[-_]?key|access[-_]?token|auth[-_]?token|refresh[-_]?token|"
    r"x[-_]?api[-_]?key|token|key|secret|password|passwd|pwd|auth|bearer)=)[^&\s#\"']+"
)


# ---------------------------------------------------------------------------
# small utilities & credential scrubbing
# ---------------------------------------------------------------------------

def _now_iso_z():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_pct(value):
    """Convert a 0..1 fraction to a 0..100 percentage; pass through others."""
    if value is None:
        return None
    if 0.0 <= value <= 1.0:
        return round(value * 100.0, 2)
    return round(value, 2)


def _is_sensitive_param(name):
    low = str(name).lower()
    return any(word in low for word in _SENSITIVE_QUERY_WORDS)


def scrub_url(url):
    """Return URL with embedded userinfo and sensitive query params redacted.

    Non-string values or URLs without credentials are returned unchanged.
    """
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return _USERINFO_RE.sub(r"\1***@", url)
    netloc = parts.netloc
    changed = False
    if "@" in netloc:
        _, hostport = netloc.rsplit("@", 1)
        netloc = "***@" + hostport
        changed = True
    query = parts.query
    if query:
        pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        new_pairs = []
        q_changed = False
        for k, v in pairs:
            if _is_sensitive_param(k) and v:
                new_pairs.append((k, "***"))
                q_changed = True
            else:
                new_pairs.append((k, v))
        if q_changed:
            query = urllib.parse.urlencode(new_pairs)
            changed = True
    if not changed:
        return url
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def scrub_text(text, secret=None):
    """Remove credentials, embedded URL userinfo and sensitive query params."""
    text = str(text)
    if secret:
        text = text.replace(str(secret), "***")
    text = _USERINFO_RE.sub(r"\1***@", text)
    text = _QUERY_SECRET_RE.sub(r"\1***", text)
    return text[:300]


_scrub = scrub_text


# ---------------------------------------------------------------------------
# Shared outbound HTTP client (GET only, no redirects, http/https, byte-capped)
# ---------------------------------------------------------------------------

class HttpStatusError(Exception):
    """Raised for non-2xx HTTP responses after closing the underlying socket."""

    def __init__(self, code, body=b"", reason=""):
        super().__init__("HTTP %s" % code)
        self.code = int(code)
        self.body = body
        self.reason = reason


class ResponseTooLargeError(ValueError):
    """Raised when an outbound HTTP response exceeds the configured byte cap."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow 3xx redirects so Authorization headers cannot cross origins."""

    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = urllib.request.build_opener(_NoRedirectHandler())
_LOCAL_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirectHandler(),
)


def safe_http_get(url, headers=None, timeout=4.0, max_bytes=MAX_RESPONSE_BYTES,
                  bypass_proxy=False, read_error_body=False):
    """Perform a safe outbound HTTP(S) GET.

    - Only allows http:// and https:// URLs with a non-empty hostname.
    - Blocks all 3xx redirects (no cross-origin Authorization leakage).
    - Caps read bytes to ``max_bytes`` (raises ResponseTooLargeError).
    - Always closes HTTPError responses so no sockets leak.
    - Optionally bypasses HTTP_PROXY / HTTPS_PROXY for loopback discovery.

    Returns ``(status_code, body_bytes)``.
    """
    if not isinstance(url, str) or not url:
        raise ValueError("invalid URL")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("unsupported URL scheme")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("invalid timeout")

    req = urllib.request.Request(url, headers=dict(headers or {}), method="GET")
    opener = _LOCAL_OPENER if bypass_proxy else _OPENER
    try:
        with opener.open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200))
            data = resp.read(int(max_bytes) + 1)
            if len(data) > max_bytes:
                raise ResponseTooLargeError("response too large")
            return status, data
    except urllib.error.HTTPError as e:
        err_body = b""
        try:
            if read_error_body:
                err_body = e.read(min(int(max_bytes), 65536))
        except Exception:
            pass
        finally:
            try:
                e.close()
            except Exception:
                pass
        raise HttpStatusError(e.code, body=err_body, reason=str(getattr(e, "reason", ""))) from None


def _is_timeout_error(e):
    """True when an exception represents a socket/request timeout."""
    if isinstance(e, (HttpStatusError, urllib.error.HTTPError)):
        return False
    if isinstance(e, (socket.timeout, TimeoutError)):
        return True
    if isinstance(e, urllib.error.URLError):
        reason = getattr(e, "reason", e)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return True
        low = str(reason).lower()
        return "timed out" in low or "timeout" in low
    return False


def _friendly_error(e):
    """Map an exception to a short, safe error message (no URLs, no keys)."""
    if isinstance(e, json.JSONDecodeError):
        return "invalid JSON"
    if isinstance(e, ResponseTooLargeError):
        return "response too large"
    if _is_timeout_error(e):
        return "timed out"
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, ConnectionResetError):
        return "connection reset"
    if isinstance(e, (HttpStatusError, urllib.error.HTTPError)):
        return "HTTP %s" % e.code
    if isinstance(e, urllib.error.URLError):
        reason = str(getattr(e, "reason", e)).lower()
        if "refused" in reason:
            return "connection refused"
        if "no route to host" in reason or "network is unreachable" in reason:
            return "no route to host"
        if "getaddrinfo" in reason or "name or service not known" in reason \
                or "nodename nor servname" in reason:
            return "dns lookup failed"
        return "connection error"
    if isinstance(e, ValueError):
        return "invalid URL"
    return "request failed"


def _is_transport_error(e):
    """True when an exception indicates host/port/network failure rather than
    an HTTP status or payload mismatch (so probing other paths is pointless)."""
    if isinstance(e, (HttpStatusError, urllib.error.HTTPError, json.JSONDecodeError,
                      ResponseTooLargeError)):
        return False
    return isinstance(e, (
        socket.timeout, TimeoutError, ConnectionRefusedError, ConnectionResetError,
        urllib.error.URLError, ValueError, OSError,
    ))


_MIN_PROBE_TIMEOUT_S = 0.05


class _Deadline:
    """Single wall-clock budget shared across multi-probe adapters."""

    __slots__ = ("end", "_exhausted")

    def __init__(self, timeout):
        self.end = time.monotonic() + max(_MIN_PROBE_TIMEOUT_S, float(timeout))
        self._exhausted = False

    def exhaust(self):
        self._exhausted = True

    def remaining(self, cap=None):
        if self._exhausted:
            return 0.0
        rem = self.end - time.monotonic()
        if cap is not None:
            rem = min(rem, cap)
        return rem

    def expired(self, min_remaining=0.0):
        return self._exhausted or self.remaining() <= min_remaining


def _http_get(url, api_key, timeout, accept="application/json"):
    headers = {"Accept": accept, "User-Agent": "inframgt/adapters"}
    if api_key:
        headers["Authorization"] = "Bearer " + str(api_key)
    _, body = safe_http_get(url, headers=headers, timeout=timeout)
    return body


class _Session:
    """Per-call response cache so auto-mode probes are never re-issued.

    data maps URL -> parsed body or the Exception raised for it; latency
    maps URL -> request duration in ms (only for successful fetches).
    """

    __slots__ = ("data", "latency")

    def __init__(self):
        self.data = {}
        self.latency = {}


def _record_timeout(e, deadline, capped):
    if deadline is not None and _is_timeout_error(e):
        if not capped or deadline.remaining() <= _MIN_PROBE_TIMEOUT_S:
            deadline.exhaust()


def _get_json(url, api_key, timeout, session=None, deadline=None, capped=False):
    """GET url and parse the body as JSON. Cached per session."""
    if session is not None and url in session.data:
        cached = session.data[url]
        if isinstance(cached, Exception):
            raise cached
        return cached
    try:
        t0 = time.monotonic()
        body = _http_get(url, api_key, timeout)
        value = json.loads(body.decode("utf-8", "replace"))
        if session is not None:
            session.latency[url] = round((time.monotonic() - t0) * 1000.0, 1)
            session.data[url] = value
        return value
    except Exception as e:
        _record_timeout(e, deadline, capped)
        if session is not None:
            session.data[url] = e
        raise


def _get_text(url, api_key, timeout, session=None, deadline=None, capped=False):
    """GET url and decode the body as text (Prometheus / NDJSON). Cached."""
    if session is not None and url in session.data:
        cached = session.data[url]
        if isinstance(cached, Exception):
            raise cached
        return cached
    try:
        t0 = time.monotonic()
        body = _http_get(url, api_key, timeout,
                         accept="text/plain; version=0.0.4, text/plain")
        value = body.decode("utf-8", "replace")
        if session is not None:
            session.latency[url] = round((time.monotonic() - t0) * 1000.0, 1)
            session.data[url] = value
        return value
    except Exception as e:
        _record_timeout(e, deadline, capped)
        if session is not None:
            session.data[url] = e
        raise


def _can_probe(deadline, session, url):
    """True if url is already cached in session or deadline still has enough
    budget for an optional probe without clamping past deadline.end."""
    if session is not None and url in session.data:
        return True
    return not deadline.expired(min_remaining=_MIN_PROBE_TIMEOUT_S)


def _probe_timeout(deadline, cap=None):
    return max(_MIN_PROBE_TIMEOUT_S, deadline.remaining(cap))


def _elapsed(session, url, t0):
    """Latency of the primary request: the recorded probe latency when the
    response was already fetched during auto-detection, else measured now."""
    if session is not None:
        lat = session.latency.get(url)
        if lat is not None:
            return lat
    return round((time.monotonic() - t0) * 1000.0, 1)


def _target(endpoint):
    base = endpoint.get("base_url")
    base = str(base).rstrip("/") if isinstance(base, str) else ""
    return base, endpoint.get("api_key")


# ---------------------------------------------------------------------------
# Prometheus text parsing
# ---------------------------------------------------------------------------

# Supports optional {labels} (including quoted spaces/braces) and optional trailing timestamp.
_PROM_LINE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)\s*(?:\{(?:[^{}"]|"(?:\\.|[^"\\])*")*\})?\s+(\S+)(?:\s+[+-]?\d+)?\s*$'
)


def _suffix_match_rank(low_name, suffix):
    """Return match specificity rank for a Prometheus metric name against a suffix:
    0 = exact match, 1 = colon namespace (e.g. vllm:<suffix>),
    2 = single underscore prefix (e.g. tensorfold_<suffix>), or None if no match.

    Prevents sub-metrics like ``vllm:prefix_cache_prompt_tokens_total`` or
    ``prefix_cache_prompt_tokens_total`` from matching ``prompt_tokens_total``.
    """
    if low_name == suffix:
        return 0
    if ":" in low_name:
        if low_name.rsplit(":", 1)[1] == suffix:
            return 1
        return None
    if low_name.endswith("_" + suffix):
        head = low_name[: -(len(suffix) + 1)]
        if head and "_" not in head and ":" not in head:
            return 2
    return None


def _is_ratio_metric(name):
    low = name.lower()
    return any(_suffix_match_rank(low, s) is not None for s in _RATIO_METRIC_SUFFIXES)


def _parse_prometheus(text):
    """Parse Prometheus exposition text into {metric: aggregated value}.

    Labels and optional trailing timestamps are stripped; multiple series of
    counters/counts are summed while ratio/percentage gauges are averaged;
    NaN/+Inf/-Inf values and HELP/TYPE/comments are skipped.
    """
    sums = {}
    counts = {}
    if not isinstance(text, str):
        return {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE.match(line)
        if not m:
            continue
        name, raw_value = m.group(1), m.group(2)
        try:
            v = float(raw_value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(v):
            continue
        sums[name] = sums.get(name, 0.0) + v
        counts[name] = counts.get(name, 0) + 1

    values = {}
    for name, total in sums.items():
        if _is_ratio_metric(name) and counts[name] > 1:
            values[name] = total / counts[name]
        else:
            values[name] = total
    return values


def _match_metric(parsed, suffix):
    """Return (lowercased_name, value) for the highest-specificity match to suffix."""
    best_rank = None
    best = None
    for name, value in parsed.items():
        low = name.lower()
        rank = _suffix_match_rank(low, suffix)
        if rank is None:
            continue
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best = (low, value)
            if rank == 0:
                break
    return best


def _find_metric(parsed, *suffixes):
    """First parsed metric matching any suffix in priority order."""
    for suffix in suffixes:
        match = _match_metric(parsed, suffix)
        if match is not None:
            return match[1]
    return None


def _apply_suffix_metrics(inner, parsed, suffixes):
    """Fill snapshot numeric paths from parsed Prometheus metrics by suffix
    priority (outer loop over suffixes); each path is set at most once."""
    matched_paths = set()
    for suffix, path in suffixes:
        if path in matched_paths:
            continue
        match = _match_metric(parsed, suffix)
        if match is None:
            continue
        low, v = match
        if path == "metrics.kv_cache_usage":
            v = _to_pct(v)
        elif path == "metrics.gpu_utilization_pct" \
                and not low.endswith("pct") and v is not None and 0.0 <= v <= 1.0:
            v = round(v * 100.0, 2)
        _set(inner, path, v)
        matched_paths.add(path)


# ---------------------------------------------------------------------------
# model-name inference
# ---------------------------------------------------------------------------

_QUANT_RE = re.compile(
    r"(?:^|[._:/-])(IQ\d_[A-Za-z0-9]+|Q\d(?:_[A-Za-z0-9]+)*|BF16|FP\d{1,2}|F16|F32|F8)(?=[._:/-]|$)",
    re.IGNORECASE,
)
_BIT_RE = re.compile(r"(?:^|[._:/-])([1-9]\d?)\s*bit(?=[._:/-]|$)", re.IGNORECASE)
_CTX_K_RE = re.compile(r"(?:^|[._:/-])([1-9]\d{0,3})k(?=[._:/-]|$)", re.IGNORECASE)
_CTX_NUM_RE = re.compile(r"(?:^|[._:/-])(\d{4,7})(?=[._:/-]|$)")


def _infer_quant_from_name(name):
    """Infer a quantization label from a model name/path, else None."""
    if not name:
        return None
    m = _QUANT_RE.search(name)
    if m:
        return m.group(1).upper()
    m = _BIT_RE.search(name)
    if m:
        return m.group(1).upper() + "BIT"
    return None


def _infer_ctx_from_name(name):
    """Infer a context length from a model name ("32k", "131072"), else None."""
    if not name:
        return None
    m = _CTX_K_RE.search(name)
    if m:
        k = int(m.group(1))
        if 1 <= k <= 4096:
            return k * 1024
    m = _CTX_NUM_RE.search(name)
    if m:
        n = int(m.group(1))
        if 2048 <= n <= 4194304 and (n % 1024 == 0):
            return n
    return None


# ---------------------------------------------------------------------------
# snapshot scaffolding
# ---------------------------------------------------------------------------

def _blank_inner():
    """Inner snapshot fields (everything except id/name/nodes/engine/base_url
    and latency, which the dispatcher fills)."""
    return {
        "reachable": False,
        "error": None,
        "detected_engine": None,
        "capabilities": [],
        "models_loaded": [],
        "models_available": [],
        "requests": {k: None for k in _REQUEST_KEYS},
        "tokens": {k: None for k in _TOKEN_KEYS},
        "metrics": {k: None for k in _METRIC_KEYS},
        "quality": {p: "unavailable" for p in _QUALITY_PATHS},
        "notes": [],
        "latency_ms": None,
    }


def _set(inner, path, value, quality="measured"):
    """Assign a numeric path and its quality; null always means unavailable."""
    section, key = path.split(".", 1)
    if section in _NUMERIC_SECTIONS:
        inner[section][key] = value
    inner["quality"][path] = quality if value is not None else "unavailable"


def _has_any(inner, section):
    return any(v is not None for v in inner[section].values())


def _models_from_openai_payload(data):
    """Model entries from an OpenAI-compatible /v1/models payload."""
    out = []
    if not isinstance(data, dict):
        return out
    items = data.get("data")
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        if not mid:
            continue
        meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
        ctx = _num(item.get("max_model_len"))
        if ctx is None:
            ctx = _num(item.get("context_length"))
        if ctx is None:
            ctx = _num(item.get("n_ctx"))
        if ctx is None:
            ctx = _num(meta.get("n_ctx"))
        quant = item.get("quantization")
        if not isinstance(quant, str) or not quant:
            quant = None
        out.append({"id": str(mid), "quantization": quant,
                    "context_length": ctx, "size_bytes": _num(item.get("size_bytes"))})
    return out


def _apply_inferred_metadata(inner):
    """Fill missing quantization/context_length from model names and set the
    models.* quality entries. Measured values always win: inference only
    applies when no model reported the field."""
    models = [m for m in inner["models_available"] + inner["models_loaded"]
              if isinstance(m, dict)]
    quality = inner["quality"]

    if not any(m.get("quantization") is not None for m in models):
        for m in models:
            m["quantization"] = _infer_quant_from_name(m.get("id") or "")
        quality["models.quantization"] = "estimated" \
            if any(m.get("quantization") is not None for m in models) else "unavailable"
    else:
        quality["models.quantization"] = "measured"

    if not any(m.get("context_length") is not None for m in models):
        for m in models:
            m["context_length"] = _infer_ctx_from_name(m.get("id") or "")
        quality["models.context_length"] = "estimated" \
            if any(m.get("context_length") is not None for m in models) else "unavailable"
    else:
        quality["models.context_length"] = "measured"


# ---------------------------------------------------------------------------
# engine adapters (return inner snapshot fields)
# ---------------------------------------------------------------------------

def fetch_ollama(endpoint, timeout, session=None, deadline=None):
    """Ollama native API: /api/version, /api/tags (required), /api/ps."""
    inner = _blank_inner()
    inner["detected_engine"] = "ollama"
    base, api_key = _target(endpoint)
    deadline = deadline if deadline is not None else _Deadline(timeout)
    url = base + "/api/tags"
    t0 = time.monotonic()
    try:
        tags = _get_json(url, api_key, _probe_timeout(deadline), session,
                         deadline=deadline)
    except Exception as e:
        inner["error"] = _friendly_error(e)
        return inner
    inner["latency_ms"] = _elapsed(session, url, t0)
    inner["reachable"] = True

    items = tags.get("models") if isinstance(tags, dict) else None
    if not isinstance(items, list):
        items = []
    quant_by_name = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = item.get("name") or item.get("model")
        if not mid:
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        quant = item.get("quantization") or details.get("quantization_level")
        if not isinstance(quant, str) or not quant:
            quant = None
        inner["models_available"].append(
            {"id": str(mid), "quantization": quant,
             "context_length": None, "size_bytes": _num(item.get("size"))})
        quant_by_name[str(mid)] = quant

    ver_url = base + "/api/version"
    if _can_probe(deadline, session, ver_url):
        try:
            version = _get_json(ver_url, api_key, _probe_timeout(deadline), session,
                                deadline=deadline)
            if isinstance(version, dict) and version.get("version"):
                inner["notes"].append("ollama version %s" % version["version"])
        except Exception:
            pass

    ps_url = base + "/api/ps"
    if _can_probe(deadline, session, ps_url):
        try:
            ps = _get_json(ps_url, api_key, _probe_timeout(deadline), session,
                           deadline=deadline)
            ps_models = ps.get("models") if isinstance(ps, dict) else None
            if isinstance(ps_models, list):
                for item in ps_models:
                    if not isinstance(item, dict):
                        continue
                    mid = item.get("name") or item.get("model")
                    if not mid:
                        continue
                    info = item.get("model_info") if isinstance(item.get("model_info"), dict) else {}
                    ps_details = item.get("details") if isinstance(item.get("details"), dict) else {}
                    ps_quant = item.get("quantization") or ps_details.get("quantization_level")
                    if not isinstance(ps_quant, str) or not ps_quant:
                        ps_quant = quant_by_name.get(str(mid))
                    ctx = _num(item.get("context_length")) or _num(info.get("general.context_length"))
                    size = _num(item.get("size_vram"))
                    if size is None:
                        size = _num(item.get("size"))
                    inner["models_loaded"].append(
                        {"id": str(mid), "quantization": ps_quant,
                         "context_length": ctx, "size_bytes": size, "state": "loaded"})
                inner["capabilities"].append("models.loaded")
        except Exception:
            pass

    inner["capabilities"].append("models.available")
    inner["notes"].append("Ollama exposes no request-queue or token-rate metrics; "
                          "requests and tokens unavailable.")
    _apply_inferred_metadata(inner)
    return inner


def fetch_vllm(endpoint, timeout, session=None, deadline=None):
    """vLLM: OpenAI-compatible /v1/models plus the Prometheus /metrics."""
    inner = _blank_inner()
    inner["detected_engine"] = "vllm"
    base, api_key = _target(endpoint)
    deadline = deadline if deadline is not None else _Deadline(timeout)
    url = base + "/v1/models"
    t0 = time.monotonic()
    try:
        data = _get_json(url, api_key, _probe_timeout(deadline), session,
                         deadline=deadline)
    except Exception as e:
        inner["error"] = _friendly_error(e)
        return inner
    inner["latency_ms"] = _elapsed(session, url, t0)
    inner["reachable"] = True
    inner["models_available"] = _models_from_openai_payload(data)

    metrics_ok = False
    metrics_url = base + "/metrics"
    if _can_probe(deadline, session, metrics_url):
        try:
            parsed = _parse_prometheus(
                _get_text(metrics_url, api_key, _probe_timeout(deadline), session,
                          deadline=deadline)
            )
            metrics_ok = True
        except Exception:
            parsed = {}
    else:
        parsed = {}

    if metrics_ok:
        _apply_suffix_metrics(inner, parsed, _VLLM_SUFFIXES)
        # vLLM loads its models at startup; a reachable /metrics means the
        # server is serving everything listed in /v1/models.
        for m in inner["models_available"]:
            inner["models_loaded"].append(dict(m, state="loaded"))
        inner["capabilities"].append("models.loaded")
    else:
        inner["notes"].append("/metrics unavailable; loaded state not confirmed")

    inner["capabilities"].append("models.available")
    if _has_any(inner, "requests"):
        inner["capabilities"].append("requests")
    if _has_any(inner, "tokens"):
        inner["capabilities"].append("tokens")
    if _has_any(inner, "metrics"):
        inner["capabilities"].append("metrics")
    if inner["metrics"]["kv_cache_usage"] is not None:
        inner["capabilities"].append("metrics.kv_cache")
    _apply_inferred_metadata(inner)
    return inner


def fetch_llamacpp(endpoint, timeout, session=None, deadline=None):
    """llama.cpp server: /v1/models (required); /props, /health, /slots and
    /metrics are optional probes within a single timeout budget."""
    inner = _blank_inner()
    inner["detected_engine"] = "llamacpp"
    base, api_key = _target(endpoint)
    deadline = deadline if deadline is not None else _Deadline(timeout)
    url = base + "/v1/models"
    t0 = time.monotonic()
    try:
        data = _get_json(url, api_key, _probe_timeout(deadline), session,
                         deadline=deadline)
    except Exception as e:
        inner["error"] = _friendly_error(e)
        return inner
    inner["latency_ms"] = _elapsed(session, url, t0)
    inner["reachable"] = True
    inner["models_available"] = _models_from_openai_payload(data)
    inner["capabilities"].append("models.available")

    props = None
    props_url = base + "/props"
    if _can_probe(deadline, session, props_url):
        try:
            props = _get_json(props_url, api_key, _probe_timeout(deadline), session,
                              deadline=deadline)
            if not isinstance(props, dict):
                props = None
        except Exception:
            props = None
    n_ctx = None
    total_slots = None
    model_path = None
    if props is not None:
        dgs = props.get("default_generation_settings")
        dgs = dgs if isinstance(dgs, dict) else {}
        n_ctx = _num(dgs.get("n_ctx")) or _num(props.get("n_ctx"))
        total_slots = _num(props.get("total_slots"))
        model_path = props.get("model_path")

    slots = None
    slots_url = base + "/slots"
    if _can_probe(deadline, session, slots_url):
        try:
            slots = _get_json(slots_url, api_key, _probe_timeout(deadline), session,
                              deadline=deadline)
            if not isinstance(slots, list):
                slots = None
        except Exception:
            slots = None
    if slots is not None:
        active = sum(
            1 for s in slots
            if isinstance(s, dict) and (
                s.get("is_processing") is True or str(s.get("state")) == "1"
            )
        )
        _set(inner, "requests.active", active)
        _set(inner, "requests.max_concurrency", len(slots) if slots else total_slots)
        inner["capabilities"].append("requests")
    elif total_slots is not None:
        _set(inner, "requests.max_concurrency", total_slots)
        inner["capabilities"].append("requests")

    health_url = base + "/health"
    if _can_probe(deadline, session, health_url):
        try:
            health = _get_json(health_url, api_key, _probe_timeout(deadline), session,
                               deadline=deadline)
            if isinstance(health, dict) and health.get("status"):
                inner["notes"].append("health: %s" % health["status"])
        except Exception:
            pass

    loaded_id = None
    if model_path:
        loaded_id = str(model_path).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not loaded_id and inner["models_available"]:
        loaded_id = inner["models_available"][0]["id"]
    if loaded_id:
        matched_avail = None
        for m in inner["models_available"]:
            if m.get("id") == loaded_id:
                matched_avail = m
                break
        if matched_avail is None and len(inner["models_available"]) == 1:
            matched_avail = inner["models_available"][0]
        inner["models_loaded"].append({
            "id": str(loaded_id),
            "quantization": matched_avail.get("quantization") if matched_avail else None,
            "context_length": n_ctx if n_ctx is not None else (
                matched_avail.get("context_length") if matched_avail else None
            ),
            "size_bytes": matched_avail.get("size_bytes") if matched_avail else None,
            "state": "loaded",
        })
        inner["capabilities"].append("models.loaded")

    metrics_url = base + "/metrics"
    if _can_probe(deadline, session, metrics_url):
        try:
            parsed = _parse_prometheus(
                _get_text(metrics_url, api_key, _probe_timeout(deadline), session,
                          deadline=deadline)
            )
            _set(inner, "tokens.total_prompt",
                 _find_metric(parsed, "prompt_tokens_total"))
            _set(inner, "tokens.total_generation",
                 _find_metric(parsed, "tokens_predicted_total", "predicted_tokens_total",
                              "tokens_generated_total", "generation_tokens_total"))
            _set(inner, "tokens.prompt_per_sec",
                 _find_metric(parsed, "prompt_tokens_seconds"))
            _set(inner, "tokens.generation_per_sec",
                 _find_metric(parsed, "tokens_predicted_seconds", "predicted_tokens_seconds"))
            if _has_any(inner, "tokens"):
                inner["capabilities"].append("tokens")
        except Exception:
            pass

    _apply_inferred_metadata(inner)
    return inner


def _fetch_openai_compatible(endpoint, timeout, engine_id, session=None,
                             metric_suffixes=None, status_probe=False,
                             all_loaded=False, loaded_note=None, probe_health=False,
                             deadline=None):
    """Shared adapter for OpenAI-compatible engines.

    /v1/models is the only required request; every other probe tolerates
    404/connection errors without marking the endpoint unreachable, all within
    one timeout budget.
    """
    inner = _blank_inner()
    inner["detected_engine"] = engine_id
    base, api_key = _target(endpoint)
    deadline = deadline if deadline is not None else _Deadline(timeout)
    url = base + "/v1/models"
    t0 = time.monotonic()
    try:
        data = _get_json(url, api_key, _probe_timeout(deadline), session,
                         deadline=deadline)
    except Exception as e:
        inner["error"] = _friendly_error(e)
        return inner
    inner["latency_ms"] = _elapsed(session, url, t0)
    inner["reachable"] = True
    inner["models_available"] = _models_from_openai_payload(data)
    inner["capabilities"].append("models.available")

    if metric_suffixes:
        metrics_url = base + "/metrics"
        if _can_probe(deadline, session, metrics_url):
            try:
                parsed = _parse_prometheus(
                    _get_text(metrics_url, api_key, _probe_timeout(deadline), session,
                              deadline=deadline)
                )
                _apply_suffix_metrics(inner, parsed, metric_suffixes)
                if _has_any(inner, "requests"):
                    inner["capabilities"].append("requests")
                if _has_any(inner, "tokens"):
                    inner["capabilities"].append("tokens")
                if _has_any(inner, "metrics"):
                    inner["capabilities"].append("metrics")
                if inner["metrics"]["kv_cache_usage"] is not None:
                    inner["capabilities"].append("metrics.kv_cache")
            except Exception:
                pass

    if status_probe:
        status_ok = False
        by_id = {}
        for probe_path in ("/v1/models/status", "/status"):
            probe_url = base + probe_path
            if not _can_probe(deadline, session, probe_url):
                break
            try:
                status = _get_json(probe_url, api_key, _probe_timeout(deadline), session,
                                   deadline=deadline)
            except Exception:
                continue
            if isinstance(status, dict) and isinstance(status.get("models"), list):
                status_ok = True
                for m in status["models"]:
                    if isinstance(m, dict) and m.get("id"):
                        by_id[str(m["id"])] = m
                break
        if status_ok:
            for m in inner["models_available"]:
                st = by_id.get(m["id"])
                if st is not None and st.get("loaded"):
                    mem = _num(st.get("memory_bytes"))
                    if mem is not None and m["size_bytes"] is None:
                        m["size_bytes"] = mem
                    inner["models_loaded"].append(dict(m, state="loaded"))
            inner["capabilities"].append("models.loaded")
            if not inner["models_loaded"]:
                inner["notes"].append("status endpoint reports no loaded models")
        elif all_loaded:
            for m in inner["models_available"]:
                inner["models_loaded"].append(dict(m, state="loaded"))
            if loaded_note:
                inner["notes"].append(loaded_note)
            inner["capabilities"].append("models.loaded")
    elif all_loaded:
        for m in inner["models_available"]:
            inner["models_loaded"].append(dict(m, state="loaded"))
        if loaded_note:
            inner["notes"].append(loaded_note)
        inner["capabilities"].append("models.loaded")

    if probe_health:
        health_url = base + "/health"
        if _can_probe(deadline, session, health_url):
            try:
                health = _get_json(health_url, api_key, _probe_timeout(deadline), session,
                                   deadline=deadline)
                if isinstance(health, dict) and health.get("status"):
                    inner["notes"].append("health status: %s" % health["status"])
            except Exception:
                pass

    _apply_inferred_metadata(inner)
    return inner


def fetch_mlx(endpoint, timeout, session=None, deadline=None):
    """mlx-lm server: OpenAI-compatible; the served model is loaded."""
    return _fetch_openai_compatible(
        endpoint, timeout, "mlx", session=session, all_loaded=True,
        loaded_note="MLX server exposes no stats endpoint; requests, tokens "
                    "and metrics unavailable.", deadline=deadline)


def fetch_omlx(endpoint, timeout, session=None, deadline=None):
    """oMLX: OpenAI-compatible with optional status endpoints and metrics."""
    return _fetch_openai_compatible(
        endpoint, timeout, "omlx", session=session,
        metric_suffixes=_OMLX_SUFFIXES, status_probe=True, all_loaded=True,
        loaded_note="loaded state inferred: engine exposes no runtime model list",
        deadline=deadline)


def fetch_tensorfold(endpoint, timeout, session=None, deadline=None):
    """TensorFold: OpenAI-compatible; tensorfold_* metric names best-effort."""
    return _fetch_openai_compatible(
        endpoint, timeout, "tensorfold", session=session,
        metric_suffixes=_TENSORFOLD_SUFFIXES, all_loaded=True,
        loaded_note="loaded state inferred: engine exposes no runtime model list",
        deadline=deadline)


def fetch_openai(endpoint, timeout, session=None, deadline=None):
    """Generic OpenAI-compatible server; metrics/health are optional probes."""
    return _fetch_openai_compatible(
        endpoint, timeout, "openai", session=session,
        metric_suffixes=_GENERIC_SUFFIXES, probe_health=True, deadline=deadline)


# ---------------------------------------------------------------------------
# auto-detection
# ---------------------------------------------------------------------------

_MLX_OWNER_RE = re.compile(r"(?:^|[^a-z0-9])mlx(?:$|[^a-z0-9])")


def _auto_detect(endpoint, timeout, session, deadline=None):
    """Probe signatures in a fixed order within the timeout budget.

    Returns (resolved_engine or None, first_error or None). Probe responses
    are cached in the session so the chosen adapter never re-issues them.
    Short-circuits immediately on transport-level failures (connection
    refused, DNS failure, timeout, invalid URL).
    """
    base, api_key = _target(endpoint)
    deadline = deadline if deadline is not None else _Deadline(timeout)
    first_error = None

    def budget():
        return _probe_timeout(deadline, cap=2.0)

    def record(e):
        nonlocal first_error
        if first_error is None:
            first_error = _friendly_error(e)

    # 1. Ollama native API.
    try:
        tags = _get_json(base + "/api/tags", api_key, budget(), session,
                         deadline=deadline, capped=True)
        if isinstance(tags, dict) and isinstance(tags.get("models"), list):
            return "ollama", None
    except Exception as e:
        record(e)
        if _is_transport_error(e):
            return None, first_error

    ver_url = base + "/api/version"
    if not _can_probe(deadline, session, ver_url):
        return None, first_error or "timed out"
    try:
        version = _get_json(ver_url, api_key, budget(), session,
                            deadline=deadline, capped=True)
        if isinstance(version, dict) and version.get("version"):
            return "ollama", None
    except Exception as e:
        record(e)
        if _is_transport_error(e):
            return None, first_error

    # 2. vLLM Prometheus metrics.
    metrics_url = base + "/metrics"
    if not _can_probe(deadline, session, metrics_url):
        return None, first_error or "timed out"
    try:
        text = _get_text(metrics_url, api_key, budget(), session,
                         deadline=deadline, capped=True)
        if "vllm:" in text:
            return "vllm", None
    except Exception as e:
        record(e)
        if _is_transport_error(e):
            return None, first_error

    # 3. llama.cpp /props (the /health signature alone is not conclusive).
    props_url = base + "/props"
    if not _can_probe(deadline, session, props_url):
        return None, first_error or "timed out"
    try:
        props = _get_json(props_url, api_key, budget(), session,
                          deadline=deadline, capped=True)
        if isinstance(props, dict) and ("default_generation_settings" in props
                                        or "total_slots" in props):
            return "llamacpp", None
    except Exception as e:
        record(e)
        if _is_transport_error(e):
            return None, first_error

    # 4. OpenAI-compatible: sniff owned_by / server metadata (not model IDs)
    # for known local engines so an OpenAI server hosting an "mlx-*" model is
    # not misclassified as mlx-lm.
    models_url = base + "/v1/models"
    if not _can_probe(deadline, session, models_url):
        return None, first_error or "timed out"
    try:
        data = _get_json(models_url, api_key, budget(), session,
                         deadline=deadline, capped=True)
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            owners = []
            for item in data["data"]:
                if isinstance(item, dict):
                    ob = item.get("owned_by")
                    if isinstance(ob, str) and ob:
                        owners.append(ob.lower())
            for field in ("engine", "server", "owned_by"):
                val = data.get(field)
                if isinstance(val, str) and val:
                    owners.append(val.lower())
            owner_blob = " ".join(owners)
            for eng in ("omlx", "tensorfold"):
                if eng in owner_blob:
                    return eng, None
            if _MLX_OWNER_RE.search(owner_blob):
                return "mlx", None
            return "openai", None
    except Exception as e:
        record(e)

    return None, first_error


# ---------------------------------------------------------------------------
# dispatcher
# ---------------------------------------------------------------------------

_ENGINE_ADAPTERS = {
    "ollama": fetch_ollama,
    "vllm": fetch_vllm,
    "llamacpp": fetch_llamacpp,
    "mlx": fetch_mlx,
    "omlx": fetch_omlx,
    "tensorfold": fetch_tensorfold,
    "openai": fetch_openai,
}


def _build_result(endpoint, engine, inner):
    nodes = endpoint.get("nodes")
    return {
        "id": endpoint.get("id"),
        "name": endpoint.get("name") or endpoint.get("id"),
        "engine": engine,
        "detected_engine": inner.get("detected_engine"),
        "base_url": scrub_url(endpoint.get("base_url")),
        "nodes": list(nodes) if isinstance(nodes, (list, tuple)) else [],
        "reachable": bool(inner.get("reachable")),
        "error": inner.get("error"),
        "latency_ms": _num(inner.get("latency_ms")),
        "last_seen": _now_iso_z() if inner.get("reachable") else None,
        "capabilities": [str(c) for c in (inner.get("capabilities") or [])],
        "models_loaded": inner.get("models_loaded") or [],
        "models_available": inner.get("models_available") or [],
        "requests": dict(inner["requests"]),
        "tokens": dict(inner["tokens"]),
        "metrics": dict(inner["metrics"]),
        "quality": dict(inner["quality"]),
        "notes": [str(n) for n in (inner.get("notes") or [])],
    }


def _valid_timeout(raw):
    if isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def fetch_snapshot(endpoint, timeout):
    """Fetch a snapshot for one inference endpoint. Never raises; on any
    failure returns reachable False with a short, safe error string."""
    ep = endpoint if isinstance(endpoint, dict) else {}
    engine = ep.get("engine")
    engine = engine.strip().lower() if isinstance(engine, str) and engine.strip() else "auto"

    resolved_timeout = _valid_timeout(timeout)
    if resolved_timeout is None:
        resolved_timeout = _valid_timeout(ep.get("timeout_s")) or 4.0

    try:
        if engine in _ENGINE_ADAPTERS:
            inner = _ENGINE_ADAPTERS[engine](ep, resolved_timeout)
        else:
            detected = ep.get("detected_engine")
            if isinstance(detected, str) and detected in _ENGINE_ADAPTERS:
                # Auto with a cached detection: dispatch directly, no probes.
                inner = _ENGINE_ADAPTERS[detected](ep, resolved_timeout)
            else:
                session = _Session()
                deadline = _Deadline(resolved_timeout)
                resolved, first_error = _auto_detect(
                    ep, resolved_timeout, session, deadline=deadline
                )
                if resolved is None:
                    inner = _blank_inner()
                    inner["error"] = first_error or "no compatible engine detected"
                else:
                    inner = _ENGINE_ADAPTERS[resolved](
                        ep, resolved_timeout, session, deadline=deadline
                    )
        return _build_result(ep, engine, inner)
    except Exception as e:
        inner = _blank_inner()
        inner["error"] = _scrub(str(e) or e.__class__.__name__, ep.get("api_key"))
        return _build_result(ep, engine, inner)
