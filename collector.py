#!/usr/bin/env python3
"""InfraMGT node collector.

A standalone, cross-platform (Windows / Linux / macOS) hardware telemetry
collector. Reports ONLY aggregate hardware metrics: it never reads user
files, prompts, process arguments, or secrets.

Usage:
    python collector.py serve [--tailscale [--tailscale-fallback]]
                              [--bind ADDR] [--port 8788]
                              [--node-id ID] [--token-env NAME]
                              [--allowed-cidrs CIDR[,CIDR...]]
                              [--disk-path PATH ...] [--cache-ttl SECONDS]
                              [--verbose]
    python collector.py once [--node-id ID] [--disk-path PATH ...]

Python 3.10+ standard library only; no third-party dependencies.
"""
from __future__ import annotations

import argparse
import ctypes
import hmac
import ipaddress
import json
import logging
import math
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "0.1.0"
__version__ = VERSION

SCHEMA = "inframgt.collector.v1"
SMI_TIMEOUT_S = 2.5
CPU_SAMPLE_DELAY_S = 0.15
CPU_MIN_DELTA_S = 0.1
SNAPSHOT_CACHE_TTL_S = 1.5
REQUEST_TIMEOUT_S = 5.0
MAX_CONCURRENT_REQUESTS = 16
GPU_FIELDS = (
    "memory_total_bytes",
    "memory_used_bytes",
    "utilization_pct",
    "temperature_c",
    "power_w",
    "power_limit_w",
    "fan_pct",
)

log = logging.getLogger("inframgt.collector")

# Module-level cached CPU counters (lock-protected) so successive requests
# compute CPU usage over the elapsed time since the previous baseline without
# returning None on rapid back-to-back calls.
_cpu_lock = threading.Lock()
_cpu_prev: tuple[int, int] | None = None
_cpu_prev_ts: float = 0.0
_cpu_last_pct: float | None = None

# Static host facts cache (cpu model, macOS hw.memsize) to avoid spawning
# helper subprocesses on every snapshot.
_static_lock = threading.Lock()
_static_cache: dict[tuple, object] = {}


def _clear_static_caches() -> None:
    """Reset cached static host facts (intended for tests)."""
    with _static_lock:
        _static_cache.clear()


def _reset_cpu_state() -> None:
    """Reset cached CPU counter state (intended for tests)."""
    global _cpu_prev, _cpu_prev_ts, _cpu_last_pct
    with _cpu_lock:
        _cpu_prev = None
        _cpu_prev_ts = 0.0
        _cpu_last_pct = None


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def _run_cmd(cmd: list[str], timeout: float = SMI_TIMEOUT_S):
    """Run a short-lived helper command, never exposing anything sensitive."""
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
        check=False,
    )


def _parse_scalar(token: str) -> float | None:
    """Parse '45', '45.0', '120.5 W', '[N/A]', '[Not Supported]' -> float|None."""
    token = token.strip()
    if not token or token.startswith("["):
        return None
    m = re.match(r"(-?\d+(?:\.\d+)?)", token)
    return float(m.group(1)) if m else None


def _mib_to_bytes(value: float | None) -> int | None:
    return None if value is None else int(value * 1024 * 1024)


def _tailscale_bin() -> str | None:
    """Return a usable tailscale executable path, or None if none is found.

    shutil.which first, then platform-specific install locations: the macOS
    app bundle and Homebrew paths, Windows Program Files, Linux standard
    paths. Only returns a candidate that exists on disk. Never raises.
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


def _tailscale_ip() -> str | None:
    """Return this machine's Tailscale IPv4 address, or None if unavailable.

    Runs `tailscale ip -4` (using the CLI found by _tailscale_bin) and
    returns the first stripped line that parses as an IPv4 address. Never
    raises.
    """
    try:
        ts = _tailscale_bin()
        cmd = [ts, "ip", "-4"] if ts else ["tailscale", "ip", "-4"]
        out = _run_cmd(cmd, timeout=2.0)
        if out is None or out.returncode != 0:
            return None
        for line in out.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                addr = ipaddress.ip_address(line)
            except ValueError:
                continue
            if addr.version == 4:
                return str(addr)
        return None
    except Exception:
        return None


def _find_nvidia_smi() -> str | None:
    """Locate nvidia-smi on PATH or standard Windows NVSMI install paths."""
    smi = shutil.which("nvidia-smi")
    if smi:
        return smi
    if os.name == "nt":
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        for candidate in (
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
            os.path.join(sys_root, "System32", "nvidia-smi.exe"),
        ):
            if os.path.isfile(candidate):
                return candidate
    return None


def _parse_cidrs(raw_items: list[str] | None) -> list[str]:
    """Flatten comma-separated / repeatable CIDR arguments and validate each."""
    cidrs: list[str] = []
    for item in raw_items or []:
        for part in str(item).split(","):
            cidr = part.strip()
            if not cidr:
                continue
            # Raises ValueError on invalid CIDR so CLI fails fast.
            ipaddress.ip_network(cidr, strict=False)
            cidrs.append(cidr)
    return cidrs


def _parse_extra_disk_paths(cli_paths: list[str] | None = None) -> list[str]:
    """Merge extra disk mount paths from CLI flags and INFRAMGT_DISK_PATHS."""
    out: list[str] = []
    seen: set[str] = set()
    env_raw = os.environ.get("INFRAMGT_DISK_PATHS", "")
    candidates: list[str] = []
    if env_raw:
        candidates.extend(env_raw.split(os.pathsep))
    if cli_paths:
        candidates.extend(cli_paths)
    for raw in candidates:
        path = raw.strip()
        if not path or path in seen:
            continue
        seen.add(path)
        out.append(path)
    return out


# --------------------------------------------------------------------------
# Pure parsers (unit-tested)
# --------------------------------------------------------------------------
def parse_nvidia_smi_csv(text: str, notes: list[str] | None = None) -> list[dict]:
    """Parse `nvidia-smi --query-gpu=... --format=csv,noheader,nounits` output.

    Non-numeric / '[N/A]' / '[Not Supported]' values become None. Units after
    numbers are ignored. Malformed lines are skipped (a note is appended when
    a notes list is supplied).
    """
    gpus: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 9:
            if notes is not None:
                notes.append("nvidia-smi: skipped malformed line")
            continue
        raw_index = _parse_scalar(parts[0])
        if raw_index is None:
            continue
        mem_total = _mib_to_bytes(_parse_scalar(parts[2]))
        mem_used = _mib_to_bytes(_parse_scalar(parts[3]))
        gpus.append(
            {
                "index": int(raw_index),
                "name": parts[1] or None,
                "vendor": "nvidia",
                "memory_total_bytes": mem_total,
                "memory_used_bytes": mem_used,
                "utilization_pct": _parse_scalar(parts[4]),
                "temperature_c": _parse_scalar(parts[5]),
                "power_w": _parse_scalar(parts[6]),
                "power_limit_w": _parse_scalar(parts[7]),
                "fan_pct": _parse_scalar(parts[8]),
            }
        )
    return gpus


def parse_proc_meminfo(text: str) -> dict[str, int]:
    """Parse /proc/meminfo; returns {field: bytes} for each 'Field: N kB' line."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        parts = rest.split()
        if not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        unit = parts[1].lower() if len(parts) > 1 else ""
        if unit not in ("kb", "kib"):
            continue  # only kB-sized fields are memory measurements
        out[name.strip()] = value * 1024
    return out


def parse_proc_stat_cpu(text: str) -> tuple[int, int] | None:
    """Parse the aggregate 'cpu' line of /proc/stat -> (idle, total).

    Sums only the first 8 columns (user, nice, system, idle, iowait, irq,
    softirq, steal) because Linux already includes guest (col 9) in user and
    guest_nice (col 10) in nice.
    """
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = line.split()[1:]
            try:
                values = [int(f) for f in fields]
            except ValueError:
                return None
            if len(values) < 4:
                return None
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            return idle, sum(values[:8])
    return None


def parse_proc_uptime(text: str) -> float | None:
    """Parse /proc/uptime -> uptime seconds (first token)."""
    try:
        return float(text.split()[0])
    except (IndexError, ValueError):
        return None


def parse_proc_cpuinfo_model(text: str) -> tuple[str | None, bool]:
    """Extract a CPU model string from /proc/cpuinfo.

    Returns (model, is_generic_arm_id). Prefers 'model name' (x86), then
    'Hardware' or non-numeric 'Model' (ARM boards such as Jetson / RPi), and
    falls back to 'CPU implementer' / 'CPU part' (marked generic so callers
    can prefer `lscpu` if available).
    """
    hardware: str | None = None
    board_model: str | None = None
    cpu_impl: str | None = None
    cpu_part: str | None = None
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if not val:
            continue
        if key == "model name":
            return val, False
        if key == "hardware" and hardware is None:
            hardware = val
        elif key == "model" and board_model is None and not val.isdigit():
            board_model = val
        elif key == "cpu implementer" and cpu_impl is None:
            cpu_impl = val
        elif key == "cpu part" and cpu_part is None:
            cpu_part = val
    if board_model:
        return board_model, False
    if hardware:
        return hardware, False
    if cpu_part:
        if cpu_impl:
            return f"ARM ({cpu_impl}:{cpu_part})", True
        return f"ARM ({cpu_part})", True
    return None, False


def parse_lscpu_model(text: str) -> str | None:
    """Parse 'Model name:' from `lscpu` output."""
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        if key.strip().lower() == "model name":
            val = val.strip()
            if val and val != "-":
                return val
    return None


def parse_macos_top_cpu(text: str) -> float | None:
    """Parse `top -l 2 -n 0` (or `-l 1`) output -> measured CPU busy %.

    Uses the LAST 'CPU usage: ... X% idle' sample so a two-sample `top -l 2`
    invocation returns the calibrated delta sample while remaining compatible
    with single-sample output. Clamped to 0..100.
    """
    result: float | None = None
    for line in text.splitlines():
        if "CPU usage" not in line:
            continue
        m = re.search(r"([\d.]+)%\s*idle", line)
        if not m:
            continue
        try:
            idle = float(m.group(1))
        except ValueError:
            continue
        result = round(min(100.0, max(0.0, 100.0 - idle)), 1)
    return result


def parse_macos_vm_stat(text: str, total_bytes: int | None = None) -> dict:
    """Parse macOS `vm_stat` output -> {used, available, available_measured}.

    Returns used=None when none of the expected used-page fields appear so
    unexpected vm_stat output never masquerades as 0 bytes measured.
    """
    if not text:
        return {"used": None, "available": None, "available_measured": False}
    m = re.search(r"page size of (\d+) bytes", text)
    page_size = int(m.group(1)) if m else 4096

    def _pages(label: str) -> int | None:
        mm = re.search(rf"{label}:\s*(\d+)", text)
        return int(mm.group(1)) if mm else None

    wired = _pages(r"Pages wired down")
    active = _pages(r"Pages active")
    compressor = _pages(r"Pages occupied by compressor")

    if wired is None and active is None and compressor is None:
        used = None
    else:
        used = ((wired or 0) + (active or 0) + (compressor or 0)) * page_size

    free = _pages(r"Pages free")
    inactive = _pages(r"Pages inactive")
    speculative = _pages(r"Pages speculative")

    available: int | None = None
    available_measured = False
    if free is not None or inactive is not None:
        avail_pages = (free or 0) + (inactive or 0) + (speculative or 0)
        available = avail_pages * page_size
        if total_bytes is not None:
            available = min(total_bytes, available)
        available_measured = True
    elif total_bytes is not None and used is not None:
        available = max(0, total_bytes - used)
        available_measured = False

    return {
        "used": used,
        "available": available,
        "available_measured": available_measured,
    }


def _ioreg_value(chunk: str, key: str) -> float | None:
    """Value of key="N" / key=N in an ioreg dict chunk, or None."""
    m = re.search(r'"' + re.escape(key) + r'"\s*=\s*"?(\d+(?:\.\d+)?)"?', chunk)
    return float(m.group(1)) if m else None


def _extract_braced_dict(text: str, brace_pos: int) -> tuple[str, int]:
    """Return the balanced '{...}' slice starting at brace_pos and its end index."""
    depth = 0
    in_str = False
    escaped = False
    for idx in range(brace_pos, len(text)):
        ch = text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_pos:idx + 1], idx + 1
    return text[brace_pos:], len(text)


def _infer_macos_gpu_vendor(model: str | None) -> str:
    """Infer GPU vendor ('apple', 'amd', 'intel', 'nvidia') from an ioreg model string."""
    if not model:
        return "apple"
    low = model.lower()
    if "amd" in low or "radeon" in low or low.startswith("ati") or " ati " in low:
        return "amd"
    if "intel" in low or "iris" in low or "uhd graphics" in low or "hd graphics" in low:
        return "intel"
    if "nvidia" in low or "geforce" in low or "quadro" in low:
        return "nvidia"
    return "apple"


_IOREG_STATS_RE = re.compile(r'"PerformanceStatistics"\s*=\s*\{')
_IOREG_MODEL_RE = re.compile(r'"model"\s*=\s*<?"([^"]+)"')
_IOREG_NODE_RE = re.compile(r"(?m)^[ \t|]*\+-o\b")
_IOREG_CLOSING_BRACE_RE = re.compile(r"(?m)^[ \t]*\}\s*$")


def parse_macos_ioreg_gpus(text: str) -> list[dict]:
    """Parse `ioreg -r -d 1 -c IOAccelerator -w 0` output into GPU dicts.

    Matches only the exact '"PerformanceStatistics" = {...}' key (excluding
    keys such as '"PerformanceStatisticsAccumulators"'), scopes '"model"'
    strictly to each GPU's own object block, and infers vendor from model.
    """
    if not text:
        return []

    gpus: list[dict] = []
    node_starts = [m.start() for m in _IOREG_NODE_RE.finditer(text)]

    def _make_gpu(stats_chunk: str, model: str | None) -> dict:
        used = _ioreg_value(stats_chunk, "In use system memory")
        return {
            "index": len(gpus),
            "name": model or "Apple GPU",
            "vendor": _infer_macos_gpu_vendor(model),
            "memory_total_bytes": None,
            "memory_used_bytes": int(used) if used is not None else None,
            "utilization_pct": _ioreg_value(stats_chunk, "Device Utilization %"),
            "temperature_c": None,
            "power_w": None,
            "power_limit_w": None,
            "fan_pct": None,
        }

    if node_starts:
        # Real ioreg tree output: each '+-o ...' block belongs to one object.
        blocks: list[str] = []
        if node_starts[0] > 0:
            blocks.append(text[:node_starts[0]])
        for i, b_start in enumerate(node_starts):
            b_end = node_starts[i + 1] if i + 1 < len(node_starts) else len(text)
            blocks.append(text[b_start:b_end])
        for block in blocks:
            m_stats = _IOREG_STATS_RE.search(block)
            if not m_stats:
                continue
            stats_chunk, _ = _extract_braced_dict(block, m_stats.end() - 1)
            m_model = _IOREG_MODEL_RE.search(block)
            model = m_model.group(1) if m_model else None
            gpus.append(_make_gpu(stats_chunk, model))
        return gpus

    # Headerless snippet fallback (e.g. partial ioreg excerpts in tests).
    matches = list(_IOREG_STATS_RE.finditer(text))
    entries: list[tuple[int, str, int]] = []
    for m in matches:
        stats_chunk, stats_end = _extract_braced_dict(text, m.end() - 1)
        entries.append((m.start(), stats_chunk, stats_end))

    for i, (start, stats_chunk, stats_end) in enumerate(entries):
        prev_end = entries[i - 1][2] if i > 0 else 0
        next_start = entries[i + 1][0] if i + 1 < len(entries) else len(text)

        # Prefer a model declared immediately before PerformanceStatistics in
        # the same block (after any closing brace of a previous object).
        before = text[max(prev_end, start - 2000):start]
        closing = list(_IOREG_CLOSING_BRACE_RE.finditer(before))
        if closing:
            before = before[closing[-1].end():]
        model: str | None = None
        before_models = list(_IOREG_MODEL_RE.finditer(before))
        if before_models:
            model = before_models[-1].group(1)
        else:
            after = text[stats_end:next_start]
            end_brace = _IOREG_CLOSING_BRACE_RE.search(after)
            if end_brace:
                after = after[:end_brace.start()]
            m_after = _IOREG_MODEL_RE.search(after)
            if m_after:
                model = m_after.group(1)

        gpus.append(_make_gpu(stats_chunk, model))
    return gpus


def parse_linux_amd_gpu_files(values: dict[str, str | int | None]) -> dict:
    """Convert raw amdgpu sysfs values into one GPU dict.

    Expected keys: mem_info_vram_total / mem_info_vram_used (bytes),
    gpu_busy_percent (0-100), temp1_input (millidegrees C), power1_average or
    power1_input (microwatts), power1_cap (microwatts), pwm1 / pwm1_max (fan
    PWM), and product_name / device (name text). Missing or unparseable values
    become None; 'index' is assigned by the caller.
    """
    def _int(raw) -> int | None:
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return None

    busy = _int(values.get("gpu_busy_percent"))
    if busy is not None:
        busy = min(100, max(0, busy))
    temp_mdeg = _int(values.get("temp1_input"))
    power_uw = _int(values.get("power1_average"))
    if power_uw is None:
        power_uw = _int(values.get("power1_input"))
    power_cap_uw = _int(values.get("power1_cap"))
    pwm1 = _int(values.get("pwm1"))
    pwm1_max = _int(values.get("pwm1_max"))
    fan_pct: float | None = None
    if pwm1 is not None and pwm1 >= 0:
        denom = pwm1_max if (pwm1_max is not None and pwm1_max > 0) else 255
        fan_pct = round(min(100.0, max(0.0, pwm1 / denom * 100.0)), 1)

    name = str(values.get("product_name") or values.get("device") or "").strip() or "AMD GPU"
    return {
        "name": name,
        "vendor": "amd",
        "memory_total_bytes": _int(values.get("mem_info_vram_total")),
        "memory_used_bytes": _int(values.get("mem_info_vram_used")),
        "utilization_pct": busy,
        "temperature_c": (temp_mdeg / 1000.0) if temp_mdeg is not None else None,
        "power_w": (power_uw / 1e6) if power_uw is not None else None,
        "power_limit_w": (
            (power_cap_uw / 1e6) if (power_cap_uw is not None and power_cap_uw > 0) else None
        ),
        "fan_pct": fan_pct,
    }


# --------------------------------------------------------------------------
# CPU sampling
# --------------------------------------------------------------------------
def _cpu_counters_windows() -> tuple[int, int] | None:
    """(idle, total) filetime ticks from kernel32.GetSystemTimes."""

    class _FT(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]

    idle, kernel, user = _FT(), _FT(), _FT()
    ok = ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    )
    if not ok:
        return None

    def _as_int(ft: "_FT") -> int:
        return (ft.hi << 32) | ft.lo

    return _as_int(idle), _as_int(kernel) + _as_int(user)


def _read_cpu_counters() -> tuple[int, int] | None:
    try:
        if os.name == "nt":
            return _cpu_counters_windows()
        if os.path.exists("/proc/stat"):
            with open("/proc/stat", "r", encoding="ascii", errors="replace") as fh:
                return parse_proc_stat_cpu(fh.read())
    except Exception:
        return None
    return None


def _cpu_usage_counters() -> float | None:
    """CPU usage % from counter deltas with minimum window & cached fallback.

    Avoids holding _cpu_lock across time.sleep() during cold start and keeps
    the last valid reading when back-to-back calls arrive within a kernel tick
    or faster than CPU_MIN_DELTA_S.
    """
    global _cpu_prev, _cpu_prev_ts, _cpu_last_pct
    try:
        now = time.monotonic()
        with _cpu_lock:
            prev = _cpu_prev
            prev_ts = _cpu_prev_ts
            last_pct = _cpu_last_pct
            if prev is not None and (now - prev_ts) < CPU_MIN_DELTA_S and last_pct is not None:
                return last_pct

        if prev is None:
            c1 = _read_cpu_counters()
            if c1 is None:
                return None
            time.sleep(CPU_SAMPLE_DELAY_S)
            c2 = _read_cpu_counters()
            if c2 is None:
                return None
            sample_ts = time.monotonic()
            d_idle = c2[0] - c1[0]
            d_total = c2[1] - c1[1]
            with _cpu_lock:
                if d_total > 0:
                    pct = round(min(100.0, max(0.0, (1.0 - d_idle / d_total) * 100.0)), 1)
                    _cpu_prev = c2
                    _cpu_prev_ts = sample_ts
                    _cpu_last_pct = pct
                    return pct
                _cpu_prev = c2
                _cpu_prev_ts = sample_ts
                return _cpu_last_pct

        cur = _read_cpu_counters()
        if cur is None:
            return last_pct
        sample_ts = time.monotonic()
        with _cpu_lock:
            base = _cpu_prev
            if base is None:
                _cpu_prev = cur
                _cpu_prev_ts = sample_ts
                return _cpu_last_pct
            if (sample_ts - _cpu_prev_ts) < CPU_MIN_DELTA_S and _cpu_last_pct is not None:
                return _cpu_last_pct
            d_idle = cur[0] - base[0]
            d_total = cur[1] - base[1]
            if d_total == 0:
                return _cpu_last_pct
            if d_total < 0:
                # Counter reset/wraparound: re-baseline without emitting bogus pct.
                _cpu_prev = cur
                _cpu_prev_ts = sample_ts
                return _cpu_last_pct
            pct = round(min(100.0, max(0.0, (1.0 - d_idle / d_total) * 100.0)), 1)
            _cpu_prev = cur
            _cpu_prev_ts = sample_ts
            _cpu_last_pct = pct
            return pct
    except Exception:
        return None


def _cpu_usage_macos(cores: int | None) -> float | None:
    try:
        load = os.getloadavg()[0]
        if not cores:
            return None
        return round(min(100.0, max(0.0, load / cores * 100.0)), 1)
    except Exception:
        return None


def _cpu_model(use_cache: bool = True) -> str | None:
    cache_key = ("cpu_model", os.name, sys.platform)
    if use_cache:
        with _static_lock:
            if cache_key in _static_cache:
                return _static_cache[cache_key]  # type: ignore[return-value]

    model: str | None = None
    try:
        if os.name == "nt":
            import winreg

            key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if value:
                    model = str(value).strip()
        elif sys.platform == "darwin":
            # Apple Silicon exposes no brand string; fall back to hw.model.
            for key in ("machdep.cpu.brand_string", "hw.model"):
                out = _run_cmd(["sysctl", "-n", key], timeout=1.5)
                if out is not None and out.returncode == 0 and out.stdout.strip():
                    model = out.stdout.strip()
                    break
        elif os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
                parsed, is_generic = parse_proc_cpuinfo_model(fh.read())
            if parsed and not is_generic:
                model = parsed
            else:
                # Linux ARM64 servers often omit 'model name' in /proc/cpuinfo;
                # prefer `lscpu` Model name before falling back to raw CPU part.
                lscpu_bin = shutil.which("lscpu")
                if lscpu_bin:
                    out = _run_cmd([lscpu_bin], timeout=1.5)
                    if out is not None and out.returncode == 0:
                        model = parse_lscpu_model(out.stdout)
                if not model and parsed:
                    model = parsed
    except Exception:
        pass
    if not model:
        try:
            model = platform.processor() or None
        except Exception:
            model = None

    if use_cache and model:
        with _static_lock:
            _static_cache[cache_key] = model
    return model


# --------------------------------------------------------------------------
# Memory sampling
# --------------------------------------------------------------------------
def _memory_windows() -> dict:
    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    stat = _MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(stat)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return {}
    return {
        "total": int(stat.ullTotalPhys),
        "available": int(stat.ullAvailPhys),
        "available_measured": True,
        "load_pct": float(stat.dwMemoryLoad),
    }


def _memory_linux() -> dict:
    with open("/proc/meminfo", "r", encoding="ascii", errors="replace") as fh:
        info = parse_proc_meminfo(fh.read())
    return {
        "total": info.get("MemTotal"),
        "available": info.get("MemAvailable"),
        "available_measured": info.get("MemAvailable") is not None,
        "load_pct": None,
    }


def _memory_macos(use_cache: bool = True) -> dict:
    cache_key = ("macos_memsize",)
    total: int | None = None
    if use_cache:
        with _static_lock:
            if cache_key in _static_cache:
                total = _static_cache[cache_key]  # type: ignore[assignment]
    if total is None:
        out = _run_cmd(["sysctl", "-n", "hw.memsize"], timeout=1.5)
        if out is not None and out.returncode == 0 and out.stdout.strip():
            try:
                total = int(out.stdout.strip())
            except ValueError:
                total = None
        if use_cache and total is not None:
            with _static_lock:
                _static_cache[cache_key] = total

    parsed = {"used": None, "available": None, "available_measured": False}
    out = _run_cmd(["vm_stat"], timeout=1.5)
    if out is not None and out.returncode == 0:
        try:
            parsed = parse_macos_vm_stat(out.stdout, total_bytes=total)
        except Exception:
            parsed = {"used": None, "available": None, "available_measured": False}
    return {
        "total": total,
        "available": parsed["available"],
        "available_measured": parsed["available_measured"],
        "used": parsed["used"],
        "load_pct": None,
    }


# --------------------------------------------------------------------------
# Uptime / GPU / disk
# --------------------------------------------------------------------------
def _uptime_s() -> int | None:
    try:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            kernel32.GetTickCount64.restype = ctypes.c_ulonglong
            return int(kernel32.GetTickCount64() // 1000)
        if os.path.exists("/proc/uptime"):
            with open("/proc/uptime", "r", encoding="ascii", errors="replace") as fh:
                up = parse_proc_uptime(fh.read())
                return int(up) if up is not None else None
        if sys.platform == "darwin":
            out = _run_cmd(["sysctl", "-n", "kern.boottime"], timeout=1.5)
            if out is not None:
                m = re.search(r"sec\s*=\s*(\d+)", out.stdout)
                if m:
                    return max(0, int(time.time()) - int(m.group(1)))
    except Exception:
        return None
    return None


def _macos_gpus(notes: list[str]) -> list[dict]:
    """macOS GPU telemetry via ioreg (best effort, fail soft)."""
    try:
        out = _run_cmd(
            ["ioreg", "-r", "-d", "1", "-c", "IOAccelerator", "-w", "0"],
            timeout=3.0,
        )
    except Exception:
        notes.append("ioreg command failed")
        return []
    if out is None or out.returncode != 0:
        notes.append("ioreg command failed")
        return []
    gpus = parse_macos_ioreg_gpus(out.stdout)
    if not gpus:
        notes.append("ioreg returned no GPU data")
    return gpus


def _linux_amd_gpus(
    notes: list[str],
    start_index: int,
    drm_root: str | None = None,
) -> list[dict]:
    """AMD GPU telemetry via amdgpu sysfs (Linux only, best effort).

    Traverses /sys/class/drm/card*/device/hwmon/hwmon* for temperature,
    power (power1_average with power1_input fallback, power1_cap), and
    fan PWM (pwm1 / pwm1_max).
    """
    if drm_root is None:
        if os.name == "nt" or not os.path.isdir("/sys/class/drm"):
            return []
        drm_root = "/sys/class/drm"
    elif not os.path.isdir(drm_root):
        return []

    gpus: list[dict] = []
    hwmon_files = (
        "temp1_input",
        "power1_average",
        "power1_input",
        "power1_cap",
        "pwm1",
        "pwm1_max",
    )
    try:
        for card in sorted(os.listdir(drm_root)):
            if not re.fullmatch(r"card\d+", card):
                continue
            dev = os.path.join(drm_root, card, "device")
            # mem_info_vram_total marks an amdgpu device; skip everything else.
            if not os.path.isfile(os.path.join(dev, "mem_info_vram_total")):
                continue
            values: dict[str, str | int | None] = {}
            for fname in (
                "mem_info_vram_total",
                "mem_info_vram_used",
                "gpu_busy_percent",
                "product_name",
                "device",
            ):
                try:
                    with open(
                        os.path.join(dev, fname),
                        "r",
                        encoding="ascii",
                        errors="replace",
                    ) as fh:
                        values[fname] = fh.read().strip()
                except Exception:
                    continue

            hwmon_root = os.path.join(dev, "hwmon")
            if os.path.isdir(hwmon_root):
                try:
                    for sub in sorted(os.listdir(hwmon_root)):
                        if not sub.startswith("hwmon"):
                            continue
                        hpath = os.path.join(hwmon_root, sub)
                        if not os.path.isdir(hpath):
                            continue
                        for fname in hwmon_files:
                            if fname in values:
                                continue
                            try:
                                with open(
                                    os.path.join(hpath, fname),
                                    "r",
                                    encoding="ascii",
                                    errors="replace",
                                ) as fh:
                                    raw = fh.read().strip()
                                    if raw:
                                        values[fname] = raw
                            except Exception:
                                continue
                except Exception:
                    pass

            gpu = parse_linux_amd_gpu_files(values)
            gpu["index"] = start_index + len(gpus)
            gpus.append(gpu)
    except Exception:
        return gpus
    return gpus


def _next_gpu_index(existing: list[dict]) -> int:
    """Return a non-colliding GPU index strictly above all existing indices."""
    valid = [
        g["index"]
        for g in existing
        if isinstance(g.get("index"), int) and g["index"] >= 0
    ]
    return max((max(valid) + 1) if valid else 0, len(existing))


def _gpus(notes: list[str]) -> list[dict]:
    if sys.platform == "darwin":
        # nvidia-smi never applies on macOS: go straight to ioreg telemetry.
        return _macos_gpus(notes)

    gpus: list[dict] = []
    smi_missing = False
    smi = _find_nvidia_smi()
    if smi is None:
        smi_missing = True
    else:
        try:
            out = _run_cmd(
                [
                    smi,
                    "--query-gpu=index,name,memory.total,memory.used,utilization.gpu,"
                    "temperature.gpu,power.draw,power.limit,fan.speed",
                    "--format=csv,noheader,nounits",
                ],
                timeout=SMI_TIMEOUT_S,
            )
        except Exception:
            out = None
        if out is None or out.returncode != 0:
            notes.append("nvidia-smi command failed")
        else:
            gpus = parse_nvidia_smi_csv(out.stdout, notes)
            if not gpus:
                notes.append("nvidia-smi returned no GPU data")

    if os.name != "nt":
        # Hybrid Linux systems can carry an AMD iGPU next to an NVIDIA dGPU.
        amd = _linux_amd_gpus(notes, _next_gpu_index(gpus))
        if amd:
            gpus.extend(amd)
        elif not gpus:
            if smi_missing:
                notes.append("nvidia-smi not available")
            notes.append("no AMD GPU sysfs data found")
    elif smi_missing:
        notes.append("nvidia-smi not available")

    return gpus


DRIVE_FIXED = 3  # GetDriveTypeW: local hard disk


def _disks_windows() -> list[dict]:
    """One entry per fixed local drive, via GetLogicalDriveStringsW."""
    try:
        kernel32 = ctypes.windll.kernel32
        buf = ctypes.create_unicode_buffer(1024)
        length = kernel32.GetLogicalDriveStringsW(len(buf) - 1, buf)
        if not length:
            return []
        disks: list[dict] = []
        for drive in ctypes.wstring_at(buf, length).split("\x00"):
            if not drive:
                continue
            if kernel32.GetDriveTypeW(drive) != DRIVE_FIXED:
                continue
            try:
                du = shutil.disk_usage(drive)
            except Exception:
                continue
            disks.append(
                {
                    "mount": drive,
                    "total_bytes": int(du.total),
                    "used_bytes": int(du.used),
                }
            )
        return disks
    except Exception:
        return []


def _disks(extra_paths: list[str] | None = None) -> list[dict]:
    disks: list[dict] = []
    seen: set[str] = set()
    try:
        if os.name == "nt":
            disks = _disks_windows()
            seen = {os.path.normcase(os.path.normpath(d["mount"])) for d in disks}
        else:
            du = shutil.disk_usage("/")
            disks = [
                {
                    "mount": "/",
                    "total_bytes": int(du.total),
                    "used_bytes": int(du.used),
                }
            ]
            seen = {os.path.normpath("/")}
    except Exception:
        disks = []
        seen = set()

    for path in _parse_extra_disk_paths(extra_paths):
        norm = os.path.normcase(os.path.normpath(path))
        if norm in seen:
            continue
        try:
            du = shutil.disk_usage(path)
        except Exception:
            continue
        seen.add(norm)
        disks.append(
            {
                "mount": path,
                "total_bytes": int(du.total),
                "used_bytes": int(du.used),
            }
        )
    return disks


# --------------------------------------------------------------------------
# Snapshot
# --------------------------------------------------------------------------
def snapshot(node_id: str | None = None, disk_paths: list[str] | None = None) -> dict:
    """Build the full telemetry snapshot. All platform paths fail soft to null."""
    if node_id is None:
        node_id = socket.gethostname()
    notes: list[str] = []
    quality: dict[str, str] = {}

    collected_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = None
    try:
        os_name = platform.system() or None
    except Exception:
        os_name = None
    try:
        os_version = platform.release() or None
    except Exception:
        os_version = None

    is_win = os.name == "nt"
    is_mac = sys.platform == "darwin"

    # ---- CPU ----
    cores = os.cpu_count()
    cpu_model = _cpu_model()

    if is_mac:
        # Prefer calibrated 2nd sample from `top -l 2 -n 0`; fall back safely
        # to single-sample `top -l 1 -n 0` (when `-l 2` fails quickly) and then
        # load-average estimation.
        usage = None
        timed_out = False
        try:
            out = _run_cmd(["top", "-l", "2", "-n", "0"], timeout=2.5)
            if out is not None and out.returncode == 0:
                usage = parse_macos_top_cpu(out.stdout)
        except subprocess.TimeoutExpired:
            timed_out = True
        except Exception:
            usage = None
        if usage is None and not timed_out:
            try:
                out = _run_cmd(["top", "-l", "1", "-n", "0"], timeout=1.5)
                if out is not None and out.returncode == 0:
                    usage = parse_macos_top_cpu(out.stdout)
            except Exception:
                usage = None
        if usage is not None:
            usage_q = "measured"
        else:
            usage = _cpu_usage_macos(cores)
            usage_q = "estimated" if usage is not None else "unavailable"
    else:
        usage = _cpu_usage_counters()
        usage_q = "measured" if usage is not None else "unavailable"
    quality["cpu.usage_pct"] = usage_q

    load_1m = None
    if hasattr(os, "getloadavg"):
        try:
            load_1m = float(os.getloadavg()[0])
        except Exception:
            load_1m = None
    quality["cpu.load_1m"] = "measured" if load_1m is not None else "unavailable"

    cpu = {
        "model": cpu_model,
        "cores": cores,
        "usage_pct": usage,
        "load_1m": load_1m,
    }

    # ---- Memory ----
    mem: dict = {}
    try:
        if is_win:
            mem = _memory_windows()
        elif is_mac:
            mem = _memory_macos()
        else:
            mem = _memory_linux()
    except Exception:
        mem = {}

    total = mem.get("total")
    available = mem.get("available")
    used = mem.get("used")
    available_measured = bool(mem.get("available_measured", available is not None))
    if used is None and total is not None and available is not None:
        used = max(0, total - available)
    if available is None and total is not None and used is not None:
        available = max(0, total - used)
        available_measured = False

    usage_pct = mem.get("load_pct")
    if usage_pct is None and used is not None and total:
        usage_pct = round(min(100.0, max(0.0, used / total * 100.0)), 1)
    elif usage_pct is not None:
        usage_pct = round(min(100.0, max(0.0, float(usage_pct))), 1)

    quality["memory.used_bytes"] = "measured" if used is not None else "unavailable"
    quality["memory.total_bytes"] = "measured" if total is not None else "unavailable"
    if available is None:
        quality["memory.available_bytes"] = "unavailable"
    else:
        quality["memory.available_bytes"] = "measured" if available_measured else "estimated"

    if usage_pct is None:
        quality["memory.usage_pct"] = "unavailable"
    elif mem.get("load_pct") is not None:
        quality["memory.usage_pct"] = "measured"
    else:
        quality["memory.usage_pct"] = "estimated"

    memory = {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": available,
        "usage_pct": usage_pct,
    }

    # ---- Uptime ----
    uptime = _uptime_s()
    quality["uptime_s"] = "measured" if uptime is not None else "unavailable"

    # ---- GPUs ----
    gpus = _gpus(notes)
    for i, gpu in enumerate(gpus):
        for field in GPU_FIELDS:
            quality[f"gpus.{i}.{field}"] = (
                "measured" if gpu.get(field) is not None else "unavailable"
            )

    # ---- Disks ----
    disks = _disks(disk_paths)
    for i, disk in enumerate(disks):
        quality[f"disks.{i}.total_bytes"] = "measured"
        quality[f"disks.{i}.used_bytes"] = "measured"

    return {
        "schema": SCHEMA,
        "node_id": node_id,
        "collected_at": collected_at,
        "hostname": hostname,
        "os": {"name": os_name, "version": os_version},
        "uptime_s": uptime,
        "cpu": cpu,
        "memory": memory,
        "gpus": gpus,
        "disks": disks,
        "quality": quality,
        "notes": notes,
    }


# --------------------------------------------------------------------------
# Snapshot TTL cache (single-flight)
# --------------------------------------------------------------------------
class _SnapshotCache:
    """Short-TTL single-flight cache so concurrent requests never stampede."""

    def __init__(self, ttl_s: float = SNAPSHOT_CACHE_TTL_S) -> None:
        self.ttl_s = max(0.0, float(ttl_s))
        self._lock = threading.Lock()
        self._cached: dict | None = None
        self._cached_at: float = 0.0

    def get(self, node_id: str, disk_paths: list[str] | None = None) -> dict:
        if self.ttl_s <= 0.0:
            return snapshot(node_id) if disk_paths is None else snapshot(node_id, disk_paths=disk_paths)
        with self._lock:
            now = time.monotonic()
            if self._cached is not None and (now - self._cached_at) < self.ttl_s:
                return self._cached
            snap = snapshot(node_id) if disk_paths is None else snapshot(node_id, disk_paths=disk_paths)
            self._cached = snap
            self._cached_at = time.monotonic()
            return snap


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
class SnapshotHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        address,
        handler,
        node_id: str,
        token: str | None = None,
        *,
        cache_ttl_s: float = SNAPSHOT_CACHE_TTL_S,
        allowed_cidrs: list[str] | None = None,
        disk_paths: list[str] | None = None,
        max_workers: int = MAX_CONCURRENT_REQUESTS,
        request_timeout_s: float = REQUEST_TIMEOUT_S,
        verbose: bool = False,
    ):
        host = address[0]
        if isinstance(host, str) and ":" in host:
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        super().__init__(address, handler)
        self.node_id = node_id
        self.token = token
        self.disk_paths = disk_paths
        self.request_timeout_s = max(0.5, float(request_timeout_s))
        self.verbose = bool(verbose)
        self.allowed_networks = [
            ipaddress.ip_network(c, strict=False) for c in (allowed_cidrs or [])
        ]
        self._snapshot_cache = _SnapshotCache(ttl_s=cache_ttl_s)
        self._conn_sem = threading.BoundedSemaphore(max(1, int(max_workers)))

    def get_snapshot(self) -> dict:
        return self._snapshot_cache.get(self.node_id, disk_paths=self.disk_paths)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def process_request(self, request, client_address) -> None:
        if not self._conn_sem.acquire(blocking=False):
            # Concurrency limit reached: fail fast with JSON 503 instead of
            # spawning unbounded threads. Follow RFC 7230 Section 6.6 graceful
            # teardown (bounded header drain -> 503 -> SHUT_WR -> bounded EOF
            # drain -> close) so closing with unread request bytes in the
            # kernel receive buffer does not trigger a TCP RST on Windows.
            try:
                req_buf = bytearray()
                header_deadline = time.monotonic() + 0.3
                while len(req_buf) < 8192:
                    remaining = header_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    request.settimeout(min(0.2, remaining))
                    try:
                        chunk = request.recv(min(4096, 8192 - len(req_buf)))
                    except (TimeoutError, socket.timeout):
                        break
                    if not chunk:
                        break
                    req_buf.extend(chunk)
                    if b"\r\n\r\n" in req_buf or b"\n\n" in req_buf:
                        break

                is_head = req_buf.lstrip(b"\r\n").startswith(b"HEAD ")
                body = b'{"error": "server busy"}'
                resp = (
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Retry-After: 1\r\n"
                    b"X-Content-Type-Options: nosniff\r\n"
                    b"Referrer-Policy: no-referrer\r\n"
                    b"Cache-Control: no-store\r\n"
                    b"Content-Security-Policy: default-src 'none'; frame-ancestors 'none'\r\n"
                    b"Connection: close\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + (b"" if is_head else body)
                )
                request.settimeout(0.5)
                request.sendall(resp)
                try:
                    request.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

                drain_deadline = time.monotonic() + 0.25
                drained = 0
                while drained < 4096:
                    remaining = drain_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    request.settimeout(remaining)
                    try:
                        chunk = request.recv(min(1024, 4096 - drained))
                    except (TimeoutError, socket.timeout):
                        break
                    if not chunk:
                        break
                    drained += len(chunk)
            except OSError:
                pass
            finally:
                self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def handle_error(self, request, client_address) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout, OSError)):
            if self.verbose:
                log.debug("client socket error from %s: %s", client_address, exc)
            return
        if self.verbose:
            log.exception("unhandled collector error for %s", client_address)


class SnapshotHandler(BaseHTTPRequestHandler):
    server_version = f"InfraMGT-Collector/{VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = REQUEST_TIMEOUT_S

    def version_string(self) -> str:
        return self.server_version

    def setup(self) -> None:
        self.timeout = getattr(self.server, "request_timeout_s", REQUEST_TIMEOUT_S)
        super().setup()

    # The access log never contains the Authorization header; stay silent by
    # default unless --verbose is enabled.
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        if getattr(self.server, "verbose", False):
            path = (getattr(self, "path", "") or "").split("?", 1)[0]
            log.info(
                "%s %s %s",
                self.address_string(),
                getattr(self, "command", "-"),
                path,
            )

    def _send_json(
        self,
        code: int,
        payload: dict,
        extra_headers: dict[str, str] | None = None,
        close: bool = False,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        if close:
            self.close_connection = True
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'",
            )
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Emit JSON with security headers instead of stdlib HTML error pages."""
        if getattr(self, "request_version", "HTTP/0.9") == "HTTP/0.9":
            self.request_version = self.protocol_version
        msg = (message or "error").lower()
        self._send_json(code, {"error": msg}, close=True)

    def _client_allowed(self) -> bool:
        networks = getattr(self.server, "allowed_networks", None) or []
        if not networks:
            return True
        raw_ip = (self.client_address[0] if self.client_address else "") or ""
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError:
            return False
        mapped = getattr(addr, "ipv4_mapped", None)
        if mapped is not None:
            addr = mapped
        return any(addr in net for net in networks)

    def _authorized(self) -> bool:
        token = getattr(self.server, "token", None)
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        if header[:7].lower() == "bearer ":
            got = header[7:].strip()
            return hmac.compare_digest(got.encode("utf-8"), token.encode("utf-8"))
        return False

    def do_GET(self) -> None:
        if not self._client_allowed():
            self._send_json(403, {"error": "forbidden"}, close=True)
            return
        if not self._authorized():
            self._send_json(
                401,
                {"error": "unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
                close=True,
            )
            return
        path = self.path.split("?", 1)[0]
        if path == "/v1/snapshot":
            try:
                self._send_json(200, self.server.get_snapshot())
            except Exception as exc:
                self._send_json(
                    500, {"error": f"snapshot failed: {type(exc).__name__}"}
                )
        elif path == "/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "node_id": self.server.node_id,
                    "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
        else:
            self._send_json(404, {"error": "not found"})

    def _reject_method(self) -> None:
        if not self._client_allowed():
            self._send_json(403, {"error": "forbidden"}, close=True)
            return
        if not self._authorized():
            self._send_json(
                401,
                {"error": "unauthorized"},
                extra_headers={"WWW-Authenticate": "Bearer"},
                close=True,
            )
            return
        self._send_json(
            405,
            {"error": "method not allowed"},
            extra_headers={"Allow": "GET"},
            close=True,
        )

    do_POST = _reject_method
    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_HEAD = _reject_method
    do_OPTIONS = _reject_method

    def __getattr__(self, name: str):
        # Catch every unimplemented HTTP verb (TRACE, PROPFIND, CONNECT, etc.)
        # so auth/CIDR checks and JSON 405 + security headers always run instead
        # of stdlib 501 HTML.
        if name.startswith("do_"):
            return self._reject_method
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )


def make_server(
    bind: str,
    port: int,
    node_id: str,
    token: str | None = None,
    *,
    cache_ttl_s: float = SNAPSHOT_CACHE_TTL_S,
    allowed_cidrs: list[str] | None = None,
    disk_paths: list[str] | None = None,
    max_workers: int = MAX_CONCURRENT_REQUESTS,
    request_timeout_s: float = REQUEST_TIMEOUT_S,
    verbose: bool = False,
) -> SnapshotHTTPServer:
    """Create the HTTP server (bind port 0 in tests to get an ephemeral port)."""
    return SnapshotHTTPServer(
        (bind, port),
        SnapshotHandler,
        node_id,
        token,
        cache_ttl_s=cache_ttl_s,
        allowed_cidrs=allowed_cidrs,
        disk_paths=disk_paths,
        max_workers=max_workers,
        request_timeout_s=request_timeout_s,
        verbose=verbose,
    )


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    default_node = socket.gethostname()
    parser = argparse.ArgumentParser(
        prog="collector.py",
        description="InfraMGT read-only hardware telemetry collector.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"inframgt-collector {VERSION}",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=False,
        help="enable verbose logging to stderr",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="serve snapshots over HTTP")
    p_serve.add_argument(
        "--bind",
        default=None,
        help="bind address (default 127.0.0.1; Tailscale IP or IPv6 allowed)",
    )
    p_serve.add_argument(
        "--tailscale",
        action="store_true",
        help="bind to this machine's Tailscale IPv4 address (exits non-zero if unavailable)",
    )
    p_serve.add_argument(
        "--tailscale-fallback",
        action="store_true",
        help="with --tailscale, fall back to 127.0.0.1 instead of exiting if unavailable",
    )
    p_serve.add_argument("--port", type=int, default=8788)
    p_serve.add_argument("--node-id", default=default_node)
    p_serve.add_argument(
        "--token-env",
        default=None,
        help="name of env var holding a bearer token (fails closed if unset/empty)",
    )
    p_serve.add_argument(
        "--allowed-cidrs",
        action="append",
        default=None,
        help="allowed client CIDR(s), comma-separated or repeatable (e.g. 100.64.0.0/10)",
    )
    p_serve.add_argument(
        "--disk-path",
        action="append",
        default=None,
        help="extra disk mount path to include (repeatable; also INFRAMGT_DISK_PATHS)",
    )
    p_serve.add_argument(
        "--cache-ttl",
        type=float,
        default=SNAPSHOT_CACHE_TTL_S,
        help=f"snapshot cache TTL in seconds (default {SNAPSHOT_CACHE_TTL_S}; 0 disables)",
    )
    p_serve.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="enable verbose logging to stderr",
    )

    p_once = sub.add_parser("once", help="print one snapshot JSON to stdout")
    p_once.add_argument("--node-id", default=default_node)
    p_once.add_argument(
        "--disk-path",
        action="append",
        default=None,
        help="extra disk mount path to include (repeatable; also INFRAMGT_DISK_PATHS)",
    )
    p_once.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="enable verbose logging to stderr",
    )
    return parser


def _configure_logging(verbose: bool) -> None:
    if verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            stream=sys.stderr,
        )


def cmd_serve(args: argparse.Namespace) -> None:
    verbose = bool(getattr(args, "verbose", False))
    _configure_logging(verbose)

    token: str | None = None
    if args.token_env is not None:
        env_name = args.token_env.strip()
        if not env_name:
            print(
                "error: --token-env requires a non-empty environment variable name",
                file=sys.stderr,
            )
            raise SystemExit(1)
        token = os.environ.get(env_name, "").strip()
        if not token:
            print(
                f"error: --token-env {env_name} was specified, but environment variable "
                f"{env_name!r} is unset or empty; refusing to start unauthenticated",
                file=sys.stderr,
            )
            raise SystemExit(1)

    if getattr(args, "tailscale_fallback", False) and not args.tailscale:
        print("error: --tailscale-fallback requires --tailscale", file=sys.stderr)
        raise SystemExit(1)

    if args.tailscale and args.bind is not None:
        print("error: use either --tailscale or --bind, not both", file=sys.stderr)
        raise SystemExit(1)

    if args.bind is not None and not args.bind.strip():
        print("error: --bind must be a non-empty address", file=sys.stderr)
        raise SystemExit(1)

    if not (0 <= args.port <= 65535):
        print("error: --port must be between 0 and 65535", file=sys.stderr)
        raise SystemExit(1)

    cache_ttl = getattr(args, "cache_ttl", SNAPSHOT_CACHE_TTL_S)
    if not math.isfinite(cache_ttl) or cache_ttl < 0:
        print("error: --cache-ttl must be a finite number >= 0", file=sys.stderr)
        raise SystemExit(1)

    try:
        allowed_cidrs = _parse_cidrs(getattr(args, "allowed_cidrs", None))
    except ValueError as exc:
        print(f"error: invalid --allowed-cidrs: {exc}", file=sys.stderr)
        raise SystemExit(1)

    if args.tailscale:
        bind = _tailscale_ip()
        if bind is None:
            if getattr(args, "tailscale_fallback", False):
                print(
                    "warning: could not determine Tailscale IP (is tailscaled running?); "
                    "falling back to 127.0.0.1",
                    file=sys.stderr,
                )
                bind = "127.0.0.1"
            else:
                print(
                    "error: could not determine Tailscale IP (is tailscaled running?); "
                    "pass --bind ADDR or --tailscale-fallback",
                    file=sys.stderr,
                )
                raise SystemExit(1)
    elif args.bind is None:
        bind = "127.0.0.1"
    else:
        bind = args.bind.strip()

    try:
        non_loopback = not ipaddress.ip_address(bind).is_loopback
    except ValueError:
        non_loopback = bind != "localhost"
    if non_loopback and token is None:
        print(
            "warning: binding to non-loopback address without token auth "
            "(set --token-env)",
            file=sys.stderr,
        )

    disk_paths = getattr(args, "disk_path", None)
    server = make_server(
        bind,
        args.port,
        args.node_id,
        token,
        cache_ttl_s=cache_ttl,
        allowed_cidrs=allowed_cidrs,
        disk_paths=disk_paths,
        verbose=verbose,
    )

    host_display = f"[{bind}]" if ":" in bind else bind
    print(
        f"inframgt collector {VERSION} serving on http://{host_display}:{server.server_port} "
        f"(node_id={args.node_id}, auth={'on' if token else 'off'})",
        file=sys.stderr,
    )

    prev_sigterm = None
    stopping = threading.Event()
    install_sigterm = (
        hasattr(signal, "SIGTERM")
        and threading.current_thread() is threading.main_thread()
    )
    if install_sigterm:
        def _on_sigterm(_signum, _frame):
            if not stopping.is_set():
                stopping.set()
                # Shutdown must run off the serve_forever thread to avoid deadlock.
                threading.Thread(target=server.shutdown, daemon=True).start()

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if install_sigterm and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        cmd_serve(args)
        return 0
    _configure_logging(bool(getattr(args, "verbose", False)))
    disk_paths = getattr(args, "disk_path", None)
    snap = (
        snapshot(args.node_id)
        if disk_paths is None
        else snapshot(args.node_id, disk_paths=disk_paths)
    )
    print(json.dumps(snap, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
