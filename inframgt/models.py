"""Snapshot helpers: metric quality normalization and sample flattening.

Quality model: every numeric telemetry path carries one of
"measured" | "estimated" | "unavailable".

Rules:
- a null (or missing / non-finite) value is always "unavailable";
- a present value without explicit provenance is "measured";
- an explicit "estimated" from the source is preserved (never fabricated);
- "unavailable" from a source is only kept when the value is indeed null.
"""

import math

QUALITIES = ("measured", "estimated", "unavailable")

# The 13 known endpoint numeric metric paths (models.* handled separately).
ENDPOINT_METRIC_PATHS = (
    "requests.active",
    "requests.queued",
    "requests.max_concurrency",
    "requests.total_completed",
    "requests.failed",
    "tokens.prompt_per_sec",
    "tokens.generation_per_sec",
    "tokens.total_prompt",
    "tokens.total_generation",
    "metrics.gpu_memory_used_bytes",
    "metrics.gpu_utilization_pct",
    "metrics.memory_used_bytes",
    "metrics.kv_cache_usage",
)

ENDPOINT_MODEL_QUALITY_PATHS = (
    "models.quantization",
    "models.context_length",
)

ENDPOINT_QUALITY_PATHS = ENDPOINT_METRIC_PATHS + ENDPOINT_MODEL_QUALITY_PATHS

ENDPOINT_REQUEST_KEYS = tuple(
    p.split(".", 1)[1] for p in ENDPOINT_METRIC_PATHS if p.startswith("requests.")
)
ENDPOINT_TOKEN_KEYS = tuple(
    p.split(".", 1)[1] for p in ENDPOINT_METRIC_PATHS if p.startswith("tokens.")
)
ENDPOINT_METRIC_KEYS = tuple(
    p.split(".", 1)[1] for p in ENDPOINT_METRIC_PATHS if p.startswith("metrics.")
)

NODE_STATIC_PATHS = (
    "cpu.usage_pct",
    "cpu.load_1m",
    "memory.used_bytes",
    "memory.total_bytes",
    "memory.available_bytes",
    "memory.usage_pct",
    "uptime_s",
)

NODE_GPU_FIELDS = (
    "memory_total_bytes",
    "memory_used_bytes",
    "utilization_pct",
    "temperature_c",
    "power_w",
    "power_limit_w",
    "fan_pct",
)

NODE_DISK_FIELDS = ("total_bytes", "used_bytes")


def num(value):
    """Coerce to a finite number, else None. bool and NaN/Inf count as null."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if math.isfinite(value) else None
    return None


def _lookup(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _quality_entry(value, source, path):
    if value is None:
        return "unavailable"
    q = source.get(path)
    if q == "estimated":
        return "estimated"
    return "measured"


def normalize_endpoint_quality(snapshot):
    """Ensure every known endpoint metric path has a quality entry, in place."""
    source = snapshot.get("quality") if isinstance(snapshot.get("quality"), dict) else {}
    q = {}
    for path in ENDPOINT_METRIC_PATHS:
        section, key = path.split(".", 1)
        section_obj = snapshot.get(section)
        value = num(section_obj.get(key)) if isinstance(section_obj, dict) else None
        q[path] = _quality_entry(value, source, path)
    loaded = snapshot.get("models_loaded")
    avail = snapshot.get("models_available")
    models = (list(loaded) if isinstance(loaded, list) else []) + (
        list(avail) if isinstance(avail, list) else []
    )
    for path, field in (("models.quantization", "quantization"),
                        ("models.context_length", "context_length")):
        present = any(isinstance(m, dict) and m.get(field) is not None for m in models)
        q[path] = _quality_entry("x" if present else None, source, path)
    snapshot["quality"] = q
    return snapshot


def normalize_node_quality(snapshot):
    """Ensure every known node metric path has a quality entry, in place."""
    source = snapshot.get("quality") if isinstance(snapshot.get("quality"), dict) else {}
    q = {}
    for path in NODE_STATIC_PATHS:
        q[path] = _quality_entry(num(_lookup(snapshot, path)), source, path)
    gpus = snapshot.get("gpus")
    if isinstance(gpus, list):
        for i, gpu in enumerate(gpus):
            if not isinstance(gpu, dict):
                continue
            for field in NODE_GPU_FIELDS:
                path = "gpus.%d.%s" % (i, field)
                q[path] = _quality_entry(num(gpu.get(field)), source, path)
    disks = snapshot.get("disks")
    if isinstance(disks, list):
        for i, disk in enumerate(disks):
            if not isinstance(disk, dict):
                continue
            for field in NODE_DISK_FIELDS:
                path = "disks.%d.%s" % (i, field)
                q[path] = _quality_entry(num(disk.get(field)), source, path)
    snapshot["quality"] = q
    return snapshot


def flatten_node_samples(snapshot, ts):
    """Numeric, non-null node leaves as (target_type, target_id, metric, ts, value, quality)."""
    rows = []
    nid = snapshot.get("id")
    q = snapshot.get("quality") or {}

    def add(path, value):
        v = num(value)
        if v is not None:
            rows.append(("node", nid, path, int(ts), float(v), q.get(path, "measured")))

    for path in NODE_STATIC_PATHS:
        add(path, _lookup(snapshot, path))
    gpus = snapshot.get("gpus")
    if isinstance(gpus, list):
        for i, gpu in enumerate(gpus):
            if not isinstance(gpu, dict):
                continue
            for field in NODE_GPU_FIELDS:
                add("gpus.%d.%s" % (i, field), gpu.get(field))
    disks = snapshot.get("disks")
    if isinstance(disks, list):
        for i, disk in enumerate(disks):
            if not isinstance(disk, dict):
                continue
            for field in NODE_DISK_FIELDS:
                add("disks.%d.%s" % (i, field), disk.get(field))
    return rows


def flatten_endpoint_samples(snapshot, ts):
    """Numeric, non-null endpoint leaves (the 13 known paths; models.* skipped)."""
    rows = []
    eid = snapshot.get("id")
    q = snapshot.get("quality") or {}
    for path in ENDPOINT_METRIC_PATHS:
        section, key = path.split(".", 1)
        section_obj = snapshot.get(section)
        value = num(section_obj.get(key)) if isinstance(section_obj, dict) else None
        if value is not None:
            rows.append(("endpoint", eid, path, int(ts), float(value), q.get(path, "measured")))
    return rows
