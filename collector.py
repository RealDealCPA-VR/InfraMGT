#!/usr/bin/env python3
"""InfraMGT node collector.

A standalone, cross-platform (Windows / Linux / macOS) hardware telemetry
collector. Reports ONLY aggregate hardware metrics: it never reads user
files, prompts, process arguments, or secrets.

Usage:
    python collector.py serve [--tailscale] [--bind ADDR] [--port 8788]
                              [--node-id ID] [--token-env NAME]
    python collector.py once [--node-id ID]

Python 3.10+ standard library only; no third-party dependencies.
"""
from __future__ import annotations

import argparse
import ctypes
import hmac
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCHEMA = "inframgt.collector.v1"
SMI_TIMEOUT_S = 2.5
CPU_SAMPLE_DELAY_S = 0.15
CPU_FIELDS = (
    "memory_total_bytes",
    "memory_used_bytes",
    "utilization_pct",
    "temperature_c",
    "power_w",
    "power_limit_w",
    "fan_pct",
)

# Module-level cached CPU counters (lock-protected) so successive requests
# compute CPU usage over the elapsed time since the previous request.
_cpu_lock = threading.Lock()
_cpu_prev: tuple[int, int] | None = None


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
    """Parse the aggregate 'cpu' line of /proc/stat -> (idle, total)."""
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
            return idle, sum(values)
    return None


def parse_proc_uptime(text: str) -> float | None:
    """Parse /proc/uptime -> uptime seconds (first token)."""
    try:
        return float(text.split()[0])
    except (IndexError, ValueError):
        return None


def parse_macos_top_cpu(text: str) -> float | None:
    """Parse `top -l 1 -n 0` output -> measured CPU busy percentage.

    Looks for a line like 'CPU usage: 5.12% user, 3.45% sys, 91.43% idle' and
    returns round(100 - idle, 1), clamped to 0..100. Returns None when no
    usable line is found.
    """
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
        return round(min(100.0, max(0.0, 100.0 - idle)), 1)
    return None


def _ioreg_value(chunk: str, key: str) -> float | None:
    """Value of key="N" / key=N in an ioreg dict chunk, or None."""
    m = re.search(r'"' + re.escape(key) + r'"\s*=\s*"?(\d+(?:\.\d+)?)"?', chunk)
    return float(m.group(1)) if m else None


def parse_macos_ioreg_gpus(text: str) -> list[dict]:
    """Parse `ioreg -r -d 1 -c IOAccelerator -w 0` output into GPU dicts.

    One dict per PerformanceStatistics occurrence. Numbers may be quoted and
    'model' may appear as <"Apple M2 Max"> or "Apple M2 Max". Returns [] when
    no usable PerformanceStatistics data is present.
    """
    if not text:
        return []
    gpus: list[dict] = []
    starts = [m.start() for m in re.finditer("PerformanceStatistics", text)]
    for i, start in enumerate(starts):
        chunk = text[start:starts[i + 1]] if i + 1 < len(starts) else text[start:]
        # The model string may sit in this object's block or just before the
        # stats dict, so look in the chunk first, then a window behind it.
        model = None
        for scope in (chunk, text[max(0, start - 2000):start]):
            m = re.search(r'"model"\s*=\s*<?"([^"]+)"', scope)
            if m:
                model = m.group(1)
                break
        used = _ioreg_value(chunk, "In use system memory")
        gpus.append(
            {
                "index": len(gpus),
                "name": model or "Apple GPU",
                "vendor": "apple",
                "memory_total_bytes": None,
                "memory_used_bytes": int(used) if used is not None else None,
                "utilization_pct": _ioreg_value(chunk, "Device Utilization %"),
                "temperature_c": None,
                "power_w": None,
                "power_limit_w": None,
                "fan_pct": None,
            }
        )
    return gpus


def parse_linux_amd_gpu_files(values: dict[str, str | int | None]) -> dict:
    """Convert raw amdgpu sysfs values into one GPU dict.

    Expected keys: mem_info_vram_total / mem_info_vram_used (bytes),
    gpu_busy_percent (0-100), temp1_input (millidegrees C), power1_average
    (microwatts) and product_name / device (name text). Missing or
    unparseable values become None; 'index' is assigned by the caller.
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
    name = str(values.get("product_name") or values.get("device") or "").strip() or "AMD GPU"
    return {
        "name": name,
        "vendor": "amd",
        "memory_total_bytes": _int(values.get("mem_info_vram_total")),
        "memory_used_bytes": _int(values.get("mem_info_vram_used")),
        "utilization_pct": busy,
        "temperature_c": (temp_mdeg / 1000.0) if temp_mdeg is not None else None,
        "power_w": (power_uw / 1e6) if power_uw is not None else None,
        "power_limit_w": None,
        "fan_pct": None,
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
    """CPU usage % from counter deltas, cached between requests."""
    global _cpu_prev
    with _cpu_lock:
        try:
            cur = _read_cpu_counters()
            if cur is None:
                return None
            prev = _cpu_prev
            if prev is None:
                time.sleep(CPU_SAMPLE_DELAY_S)
                cur2 = _read_cpu_counters()
                if cur2 is None:
                    return None
                prev, cur = cur, cur2
            _cpu_prev = cur
            d_idle = cur[0] - prev[0]
            d_total = cur[1] - prev[1]
            if d_total <= 0:
                return None
            pct = (1.0 - d_idle / d_total) * 100.0
            return round(min(100.0, max(0.0, pct)), 1)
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


def _cpu_model() -> str | None:
    try:
        if os.name == "nt":
            import winreg

            key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if value:
                    return str(value).strip()
        elif sys.platform == "darwin":
            # Apple Silicon exposes no brand string; fall back to hw.model.
            for key in ("machdep.cpu.brand_string", "hw.model"):
                out = _run_cmd(["sysctl", "-n", key], timeout=1.5)
                if out.returncode == 0 and out.stdout.strip():
                    return out.stdout.strip()
        elif os.path.exists("/proc/cpuinfo"):
            with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.lower().startswith("model name"):
                        return line.split(":", 1)[1].strip()
    except Exception:
        pass
    try:
        return platform.processor() or None
    except Exception:
        return None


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
        "load_pct": float(stat.dwMemoryLoad),
    }


def _memory_linux() -> dict:
    with open("/proc/meminfo", "r", encoding="ascii", errors="replace") as fh:
        info = parse_proc_meminfo(fh.read())
    return {
        "total": info.get("MemTotal"),
        "available": info.get("MemAvailable"),
        "load_pct": None,
    }


def _memory_macos() -> dict:
    total = None
    out = _run_cmd(["sysctl", "-n", "hw.memsize"], timeout=1.5)
    if out.returncode == 0 and out.stdout.strip():
        try:
            total = int(out.stdout.strip())
        except ValueError:
            total = None

    used = None
    out = _run_cmd(["vm_stat"], timeout=1.5)
    if out.returncode == 0:
        try:
            m = re.search(r"page size of (\d+) bytes", out.stdout)
            page_size = int(m.group(1)) if m else 4096
            wired = active = compressor = 0
            for pattern, store in (
                (r"Pages wired down:\s*(\d+)", "wired"),
                (r"Pages active:\s*(\d+)", "active"),
                (r"Pages occupied by compressor:\s*(\d+)", "compressor"),
            ):
                mm = re.search(pattern, out.stdout)
                if mm:
                    if store == "wired":
                        wired = int(mm.group(1))
                    elif store == "active":
                        active = int(mm.group(1))
                    else:
                        compressor = int(mm.group(1))
            used = (wired + active + compressor) * page_size
        except Exception:
            used = None
    return {"total": total, "available": None, "used": used, "load_pct": None}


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
            m = re.search(r"sec\s*=\s*(\d+)", out.stdout)
            if m:
                return max(0, int(time.time()) - int(m.group(1)))
    except Exception:
        return None
    return None


def _macos_gpus(notes: list[str]) -> list[dict]:
    """Apple Silicon GPU telemetry via ioreg (best effort, fail soft)."""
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


def _linux_amd_gpus(notes: list[str], start_index: int) -> list[dict]:
    """AMD GPU telemetry via amdgpu sysfs (Linux only, best effort)."""
    if os.name == "nt" or not os.path.isdir("/sys/class/drm"):
        return []
    gpus: list[dict] = []
    try:
        for card in sorted(os.listdir("/sys/class/drm")):
            if not re.fullmatch(r"card\d+", card):
                continue
            dev = os.path.join("/sys/class/drm", card, "device")
            # mem_info_vram_total marks an amdgpu device; skip everything else.
            if not os.path.isfile(os.path.join(dev, "mem_info_vram_total")):
                continue
            values: dict[str, str | int | None] = {}
            for fname in ("mem_info_vram_total", "mem_info_vram_used",
                          "gpu_busy_percent", "product_name", "device"):
                try:
                    with open(os.path.join(dev, fname), "r",
                              encoding="ascii", errors="replace") as fh:
                        values[fname] = fh.read().strip()
                except Exception:
                    continue
            try:
                for hdir in sorted(os.listdir(dev)):
                    if not hdir.startswith("hwmon"):
                        continue
                    for fname in ("temp1_input", "power1_average"):
                        if fname in values:
                            continue
                        try:
                            with open(os.path.join(dev, hdir, fname), "r",
                                      encoding="ascii", errors="replace") as fh:
                                values[fname] = fh.read().strip()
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


def _gpus(notes: list[str]) -> list[dict]:
    gpus: list[dict] = []
    smi = shutil.which("nvidia-smi")
    if smi is None:
        notes.append("nvidia-smi not available")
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
        if out is None:
            notes.append("nvidia-smi command failed")
        elif out.returncode != 0:
            notes.append("nvidia-smi command failed")
        else:
            gpus = parse_nvidia_smi_csv(out.stdout, notes)
            if not gpus:
                notes.append("nvidia-smi returned no GPU data")
    if sys.platform == "darwin":
        # nvidia-smi never applies on macOS: use Apple Silicon telemetry.
        if not gpus:
            return _macos_gpus(notes)
        return gpus
    if os.name != "nt":
        # Hybrid systems can carry an AMD iGPU next to an NVIDIA dGPU.
        amd = _linux_amd_gpus(notes, len(gpus))
        if amd:
            gpus.extend(amd)
        elif not gpus:
            notes.append("no AMD GPU sysfs data found")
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


def _disks() -> list[dict]:
    try:
        if os.name == "nt":
            return _disks_windows()
        du = shutil.disk_usage("/")
        return [
            {
                "mount": "/",
                "total_bytes": int(du.total),
                "used_bytes": int(du.used),
            }
        ]
    except Exception:
        return []


# --------------------------------------------------------------------------
# Snapshot
# --------------------------------------------------------------------------
def snapshot(node_id: str | None = None) -> dict:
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
        # Prefer measured `top` usage; keep the load-average estimate as the
        # fallback (top's first sample needs no warm-up).
        usage = None
        try:
            out = _run_cmd(["top", "-l", "1", "-n", "0"], timeout=2.5)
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
    if used is None and total is not None and available is not None:
        used = total - available
    usage_pct = mem.get("load_pct")
    if usage_pct is None and used is not None and total:
        usage_pct = round(used / total * 100.0, 1)

    quality["memory.used_bytes"] = "measured" if used is not None else "unavailable"
    quality["memory.total_bytes"] = "measured" if total is not None else "unavailable"
    quality["memory.available_bytes"] = (
        "measured" if available is not None else "unavailable"
    )
    if usage_pct is None:
        quality["memory.usage_pct"] = "unavailable"
    elif usage_pct == mem.get("load_pct") and mem.get("load_pct") is not None:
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
        for field in CPU_FIELDS:
            quality[f"gpus.{i}.{field}"] = (
                "measured" if gpu.get(field) is not None else "unavailable"
            )

    # ---- Disks ----
    disks = _disks()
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
# HTTP server
# --------------------------------------------------------------------------
class SnapshotHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, node_id: str, token: str | None = None):
        super().__init__(address, handler)
        self.node_id = node_id
        self.token = token


class SnapshotHandler(BaseHTTPRequestHandler):
    server_version = "InfraMGT-Collector/1.0"

    # The access log never contains the Authorization header, but silence it
    # anyway to keep tokens (and noise) out of any redirected output.
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = getattr(self.server, "token", None)
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return hmac.compare_digest(header[7:], token)
        return False

    def do_GET(self) -> None:
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        path = self.path.split("?", 1)[0]
        if path == "/v1/snapshot":
            try:
                self._send_json(200, snapshot(self.server.node_id))
            except Exception as exc:
                self._send_json(500, {"error": f"snapshot failed: {type(exc).__name__}"})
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
        if not self._authorized():
            self._send_json(401, {"error": "unauthorized"})
            return
        self._send_json(405, {"error": "method not allowed"})

    do_POST = _reject_method
    do_PUT = _reject_method
    do_DELETE = _reject_method
    do_PATCH = _reject_method
    do_HEAD = _reject_method


def make_server(bind: str, port: int, node_id: str, token: str | None = None) -> SnapshotHTTPServer:
    """Create the HTTP server (bind port 0 in tests to get an ephemeral port)."""
    return SnapshotHTTPServer((bind, port), SnapshotHandler, node_id, token)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    default_node = socket.gethostname()
    parser = argparse.ArgumentParser(
        prog="collector.py",
        description="InfraMGT read-only hardware telemetry collector.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="serve snapshots over HTTP")
    p_serve.add_argument("--bind", default=None,
                         help="bind address (default 127.0.0.1; Tailscale IP or 0.0.0.0 allowed)")
    p_serve.add_argument("--tailscale", action="store_true",
                         help="bind to this machine's Tailscale IP (auto-detected via tailscale ip -4)")
    p_serve.add_argument("--port", type=int, default=8788)
    p_serve.add_argument("--node-id", default=default_node)
    p_serve.add_argument("--token-env", default=None,
                         help="name of env var holding a bearer token (empty/unset disables auth)")

    p_once = sub.add_parser("once", help="print one snapshot JSON to stdout")
    p_once.add_argument("--node-id", default=default_node)
    return parser


def cmd_serve(args: argparse.Namespace) -> None:
    token = None
    if args.token_env:
        token = os.environ.get(args.token_env) or None  # empty/unset -> no auth

    if args.tailscale and args.bind is not None:
        raise SystemExit("use either --tailscale or --bind, not both")

    if args.tailscale:
        bind = _tailscale_ip()
        if bind is None:
            print("could not determine Tailscale IP (is the tailscale CLI "
                  "installed?); falling back to 127.0.0.1",
                  file=sys.stderr)
            bind = "127.0.0.1"
    elif args.bind is None:
        bind = "127.0.0.1"
    else:
        bind = args.bind

    try:
        non_loopback = not ipaddress.ip_address(bind).is_loopback
    except ValueError:
        non_loopback = bind != "localhost"
    if non_loopback and token is None:
        print("warning: binding to non-loopback address without token auth "
              "(set --token-env)", file=sys.stderr)

    server = make_server(bind, args.port, args.node_id, token)
    print(
        f"inframgt collector serving on http://{bind}:{server.server_port} "
        f"(node_id={args.node_id}, auth={'on' if token else 'off'})",
        file=sys.stderr,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.command == "serve":
        cmd_serve(args)
    else:
        print(json.dumps(snapshot(args.node_id), indent=2))


if __name__ == "__main__":
    main()
