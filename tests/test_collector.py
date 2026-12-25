"""Unit tests for the InfraMGT node collector.

Run from the repo root:  python tests/test_collector.py -v
"""
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collector  # noqa: E402


def resolve_path(snapshot: dict, dotted: str):
    """Resolve a dotted quality path like 'gpus.0.power_w' in a snapshot."""
    cur = snapshot
    for part in dotted.split("."):
        cur = cur[int(part)] if part.isdigit() else cur[part]
    return cur


def http_request(
    url: str,
    token: str | None = None,
    method: str = "GET",
    auth_header: str | None = None,
):
    """Perform an HTTP request and always close responses/HTTPError cleanly."""
    req = urllib.request.Request(url, method=method)
    if auth_header is not None:
        req.add_header("Authorization", auth_header)
    elif token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read()
            body = json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, resp.headers, raw, body
    except urllib.error.HTTPError as err:
        try:
            raw = err.read()
            body = json.loads(raw.decode("utf-8")) if raw else None
            return err.code, err.headers, raw, body
        finally:
            err.close()


def http_get(url: str, token: str | None = None, method: str = "GET"):
    status, _headers, _raw, body = http_request(url, token=token, method=method)
    return status, body


class TestParseNvidiaSmiCsv(unittest.TestCase):
    def test_valid_multiline(self):
        text = (
            "0, NVIDIA GeForce RTX 4090, 24564, 1024, 5, 45, 120.50, 450, 30\n"
            "1, NVIDIA GeForce RTX 3080, 10240, 512, 0, 39, 100, 350, 25\n"
        )
        gpus = collector.parse_nvidia_smi_csv(text)
        self.assertEqual(len(gpus), 2)
        g0, g1 = gpus
        self.assertEqual(g0["index"], 0)
        self.assertEqual(g0["name"], "NVIDIA GeForce RTX 4090")
        self.assertEqual(g0["vendor"], "nvidia")
        self.assertEqual(g0["memory_total_bytes"], 24564 * 1024 * 1024)
        self.assertEqual(g0["memory_used_bytes"], 1024 * 1024 * 1024)
        self.assertEqual(g0["utilization_pct"], 5.0)
        self.assertEqual(g0["temperature_c"], 45.0)
        self.assertEqual(g0["power_w"], 120.5)
        self.assertEqual(g0["power_limit_w"], 450.0)
        self.assertEqual(g0["fan_pct"], 30.0)
        self.assertEqual(g1["index"], 1)
        self.assertEqual(g1["name"], "NVIDIA GeForce RTX 3080")

    def test_na_values(self):
        text = "0, Test GPU, 8192, [N/A], [N/A], [Not Supported], [N/A], 350, 40\n"
        gpus = collector.parse_nvidia_smi_csv(text)
        self.assertEqual(len(gpus), 1)
        g = gpus[0]
        self.assertEqual(g["memory_total_bytes"], 8192 * 1024 * 1024)
        self.assertIsNone(g["memory_used_bytes"])
        self.assertIsNone(g["utilization_pct"])
        self.assertIsNone(g["temperature_c"])
        self.assertIsNone(g["power_w"])
        self.assertEqual(g["power_limit_w"], 350.0)

    def test_units_are_stripped(self):
        text = "0, GPU, 24 MiB, 4 MiB, 5 %, 45 C, 120.5 W, 450.00 W, 30 %\n"
        gpus = collector.parse_nvidia_smi_csv(text)
        g = gpus[0]
        self.assertEqual(g["memory_total_bytes"], 24 * 1024 * 1024)
        self.assertEqual(g["memory_used_bytes"], 4 * 1024 * 1024)
        self.assertEqual(g["utilization_pct"], 5.0)
        self.assertEqual(g["temperature_c"], 45.0)
        self.assertEqual(g["power_w"], 120.5)
        self.assertEqual(g["power_limit_w"], 450.0)
        self.assertEqual(g["fan_pct"], 30.0)

    def test_garbage_and_empty(self):
        notes: list[str] = []
        gpus = collector.parse_nvidia_smi_csv(
            "\nnot a csv line at all\n, , , , , , , , \n", notes
        )
        self.assertEqual(gpus, [])
        self.assertTrue(all("malformed" in n for n in notes))

    def test_empty_text(self):
        self.assertEqual(collector.parse_nvidia_smi_csv(""), [])


class TestProcParsers(unittest.TestCase):
    def test_parse_proc_meminfo(self):
        text = (
            "MemTotal:       16384 kB\n"
            "MemFree:         2048 kB\n"
            "MemAvailable:    8192 kB\n"
            "Buffers:          256 kB\n"
            "HugePages_Total:       0\n"
        )
        info = collector.parse_proc_meminfo(text)
        self.assertEqual(info["MemTotal"], 16384 * 1024)
        self.assertEqual(info["MemAvailable"], 8192 * 1024)
        self.assertNotIn("HugePages_Total", info)

    def test_parse_proc_meminfo_missing_available(self):
        info = collector.parse_proc_meminfo("MemTotal: 1024 kB\n")
        self.assertEqual(info["MemTotal"], 1024 * 1024)
        self.assertNotIn("MemAvailable", info)

    def test_parse_proc_stat_cpu(self):
        text = (
            "cpu  100 0 50 800 100 0 10 0 0 0\n"
            "cpu0 10 0 5 80 10 0 1 0 0 0\n"
        )
        idle, total = collector.parse_proc_stat_cpu(text)
        self.assertEqual(idle, 800 + 100)
        self.assertEqual(total, 100 + 0 + 50 + 800 + 100 + 0 + 10)

    def test_parse_proc_stat_cpu_excludes_guest_double_count(self):
        # Fields 8 (guest=40) and 9 (guest_nice=15) are already counted in
        # user (100) and nice (20) on Linux KVM/QEMU hosts.
        text = "cpu  100 20 50 800 100 5 10 15 40 15\n"
        idle, total = collector.parse_proc_stat_cpu(text)
        self.assertEqual(idle, 900)
        self.assertEqual(total, 100 + 20 + 50 + 800 + 100 + 5 + 10 + 15)

    def test_parse_proc_uptime(self):
        self.assertAlmostEqual(
            collector.parse_proc_uptime("12345.67 23456.78\n"), 12345.67
        )

    def test_parse_proc_uptime_garbage(self):
        self.assertIsNone(collector.parse_proc_uptime("garbage"))
        self.assertIsNone(collector.parse_proc_uptime(""))

    def test_parse_proc_cpuinfo_x86_and_arm64(self):
        # x86_64 has numeric 'model : 158' before 'model name'; must pick 'model name'.
        x86 = (
            "processor\t: 0\n"
            "cpu family\t: 6\n"
            "model\t\t: 158\n"
            "model name\t: Intel(R) Core(TM) i9-9900K\n"
        )
        self.assertEqual(
            collector.parse_proc_cpuinfo_model(x86),
            ("Intel(R) Core(TM) i9-9900K", False),
        )

        # ARM board exposing Hardware / non-numeric Model.
        arm_board = (
            "processor\t: 0\n"
            "CPU implementer\t: 0x41\n"
            "CPU part\t: 0xd08\n"
            "Hardware\t: BCM2835\n"
            "Model\t\t: Raspberry Pi 4 Model B Rev 1.4\n"
        )
        self.assertEqual(
            collector.parse_proc_cpuinfo_model(arm_board),
            ("Raspberry Pi 4 Model B Rev 1.4", False),
        )

        # Cloud ARM64 without model name or Hardware -> generic CPU part flagged.
        arm_server = (
            "processor\t: 0\n"
            "CPU implementer\t: 0x41\n"
            "CPU part\t: 0xd0c\n"
        )
        self.assertEqual(
            collector.parse_proc_cpuinfo_model(arm_server),
            ("ARM (0x41:0xd0c)", True),
        )

    def test_cpu_model_linux_arm64_lscpu_fallback_and_cache(self):
        arm_cpuinfo = "processor\t: 0\nCPU implementer\t: 0x41\nCPU part\t: 0xd0c\n"
        lscpu_out = "Architecture:        aarch64\nModel name:          Neoverse-N1\n"
        fake_lscpu = unittest.mock.Mock(returncode=0, stdout=lscpu_out)

        collector._clear_static_caches()
        try:
            with unittest.mock.patch.object(collector.os, "name", "posix"), \
                    unittest.mock.patch.object(collector.sys, "platform", "linux"), \
                    unittest.mock.patch.object(collector.os.path, "exists", return_value=True), \
                    unittest.mock.patch("builtins.open", unittest.mock.mock_open(read_data=arm_cpuinfo)), \
                    unittest.mock.patch.object(collector.shutil, "which", return_value="/usr/bin/lscpu"), \
                    unittest.mock.patch.object(collector, "_run_cmd", return_value=fake_lscpu) as m_run:
                self.assertEqual(collector._cpu_model(), "Neoverse-N1")
                # Second call served from static cache without re-running lscpu.
                self.assertEqual(collector._cpu_model(), "Neoverse-N1")
                self.assertEqual(m_run.call_count, 1)
        finally:
            collector._clear_static_caches()


IOREG_SAMPLE = (
    "+-o AppleM2Max  <class IOAccelerator, id 0x100000abc, registered, matched, active, busy 0 (0 ms), retain 8>\n"
    "    {\n"
    '      "PerformanceStatistics" = {"Device Utilization %"=12,"In use system memory"=123456789,'
    '"Renderer Utilization %"=5,"Tiler Utilization %"=3}\n'
    '      "model" = <"Apple M2 Max">\n'
    "    }\n"
)


class TestParseMacosTopCpu(unittest.TestCase):
    def test_valid_line(self):
        text = (
            "Processes: 512 total, 2 running, 510 sleeping, 0 threads\n"
            "CPU usage: 5.12% user, 3.45% sys, 91.43% idle\n"
        )
        self.assertEqual(collector.parse_macos_top_cpu(text), 8.6)

    def test_two_samples_uses_second_sample(self):
        text = (
            "Processes: 400 total, 3 running\n"
            "CPU usage: 50.00% user, 25.00% sys, 25.00% idle\n"
            "Processes: 400 total, 2 running\n"
            "CPU usage: 10.00% user, 5.00% sys, 85.00% idle\n"
        )
        self.assertEqual(collector.parse_macos_top_cpu(text), 15.0)

    def test_clamped(self):
        self.assertEqual(
            collector.parse_macos_top_cpu("CPU usage: 0.00% user, 0.00% sys, 0.00% idle\n"),
            100.0,
        )
        self.assertEqual(
            collector.parse_macos_top_cpu("CPU usage: 0.00% user, 0.00% sys, 150.00% idle\n"),
            0.0,
        )

    def test_garbage_and_empty(self):
        self.assertIsNone(collector.parse_macos_top_cpu(""))
        self.assertIsNone(collector.parse_macos_top_cpu("no cpu line here"))
        self.assertIsNone(collector.parse_macos_top_cpu("CPU usage: broken"))


class TestParseMacosVmStat(unittest.TestCase):
    def test_valid_vm_stat_computes_used_and_available(self):
        text = (
            "Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
            "Pages free:                               1000.\n"
            "Pages active:                             2000.\n"
            "Pages inactive:                            500.\n"
            "Pages speculative:                         100.\n"
            "Pages wired down:                         1500.\n"
            "Pages occupied by compressor:              500.\n"
        )
        total = 16 * 1024 * 1024 * 1024
        res = collector.parse_macos_vm_stat(text, total_bytes=total)
        self.assertEqual(res["used"], (1500 + 2000 + 500) * 16384)
        self.assertEqual(res["available"], (1000 + 500 + 100) * 16384)
        self.assertTrue(res["available_measured"])

    def test_unexpected_output_returns_none_not_zero(self):
        res = collector.parse_macos_vm_stat("unexpected vm_stat output", total_bytes=1024)
        self.assertIsNone(res["used"])
        self.assertIsNone(res["available"])

    def test_available_fallback_from_total_minus_used(self):
        text = (
            "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
            "Pages active: 100.\n"
            "Pages wired down: 50.\n"
        )
        res = collector.parse_macos_vm_stat(text, total_bytes=1000 * 4096)
        self.assertEqual(res["used"], 150 * 4096)
        self.assertEqual(res["available"], 850 * 4096)
        self.assertFalse(res["available_measured"])

    def test_snapshot_clamps_macos_memory_usage_pct_and_handles_vmstat_failure(self):
        # Case 1: vm_stat overlap where used > total must clamp usage_pct to 100.0
        over_text = (
            "Mach Virtual Memory Statistics: (page size of 4096 bytes)\n"
            "Pages active: 2000.\n"
            "Pages wired down: 2000.\n"
        )
        def _fake_cmd(cmd, timeout=1.5):
            if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
                return unittest.mock.Mock(returncode=0, stdout=str(1000 * 4096) + "\n")
            if cmd == ["vm_stat"]:
                return unittest.mock.Mock(returncode=0, stdout=over_text)
            if cmd[0] == "top":
                return unittest.mock.Mock(returncode=0, stdout="CPU usage: 10% user, 5% sys, 85% idle\n")
            if cmd[0] == "ioreg":
                return unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
            return unittest.mock.Mock(returncode=0, stdout="Apple M2 Max\n")

        collector._clear_static_caches()
        try:
            with unittest.mock.patch.object(collector.os, "name", "posix"), \
                    unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                    unittest.mock.patch.object(collector, "_run_cmd", side_effect=_fake_cmd):
                snap = collector.snapshot("mac-clamp")
            self.assertEqual(snap["memory"]["usage_pct"], 100.0)
            self.assertEqual(snap["memory"]["available_bytes"], 0)
            self.assertEqual(snap["quality"]["memory.usage_pct"], "estimated")
        finally:
            collector._clear_static_caches()

        # Case 2: vm_stat returns unexpected output -> used_bytes is None / unavailable
        def _fake_cmd_bad_vmstat(cmd, timeout=1.5):
            if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
                return unittest.mock.Mock(returncode=0, stdout=str(8 * 1024**3) + "\n")
            if cmd == ["vm_stat"]:
                return unittest.mock.Mock(returncode=0, stdout="garbage output")
            if cmd[0] == "top":
                return unittest.mock.Mock(returncode=0, stdout="CPU usage: 5% user, 5% sys, 90% idle\n")
            if cmd[0] == "ioreg":
                return unittest.mock.Mock(returncode=0, stdout="")
            return unittest.mock.Mock(returncode=0, stdout="Apple M2\n")

        collector._clear_static_caches()
        try:
            with unittest.mock.patch.object(collector.os, "name", "posix"), \
                    unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                    unittest.mock.patch.object(collector, "_run_cmd", side_effect=_fake_cmd_bad_vmstat):
                snap = collector.snapshot("mac-bad-vmstat")
            self.assertIsNone(snap["memory"]["used_bytes"])
            self.assertEqual(snap["quality"]["memory.used_bytes"], "unavailable")
            self.assertIsNone(snap["memory"]["usage_pct"])
            self.assertEqual(snap["quality"]["memory.usage_pct"], "unavailable")
        finally:
            collector._clear_static_caches()


class TestParseMacosIoregGpus(unittest.TestCase):
    def test_valid_sample(self):
        gpus = collector.parse_macos_ioreg_gpus(IOREG_SAMPLE)
        self.assertEqual(len(gpus), 1)
        g = gpus[0]
        self.assertEqual(g["index"], 0)
        self.assertEqual(g["name"], "Apple M2 Max")
        self.assertEqual(g["vendor"], "apple")
        self.assertIsNone(g["memory_total_bytes"])
        self.assertEqual(g["memory_used_bytes"], 123456789)
        self.assertEqual(g["utilization_pct"], 12.0)
        self.assertIsNone(g["temperature_c"])
        self.assertIsNone(g["power_w"])
        self.assertIsNone(g["power_limit_w"])
        self.assertIsNone(g["fan_pct"])

    def test_quoted_numbers_and_plain_model(self):
        text = (
            '  "PerformanceStatistics" = {"Device Utilization %"="7","In use system memory"="999"}\n'
            '  "model" = "Apple M1"\n'
        )
        gpus = collector.parse_macos_ioreg_gpus(text)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "Apple M1")
        self.assertEqual(gpus[0]["vendor"], "apple")
        self.assertEqual(gpus[0]["utilization_pct"], 7.0)
        self.assertEqual(gpus[0]["memory_used_bytes"], 999)

    def test_two_gpus_indexed(self):
        gpus = collector.parse_macos_ioreg_gpus(IOREG_SAMPLE + IOREG_SAMPLE)
        self.assertEqual([g["index"] for g in gpus], [0, 1])
        self.assertEqual([g["name"] for g in gpus], ["Apple M2 Max", "Apple M2 Max"])

    def test_excludes_performance_statistics_accumulators(self):
        text = (
            "+-o AGXAccelerator  <class IOAccelerator, id 0x1>\n"
            "    {\n"
            '      "PerformanceStatisticsAccumulators" = {"foo"=1}\n'
            '      "model" = <"Apple M3 Max">\n'
            '      "PerformanceStatistics" = {"Device Utilization %"=25,"In use system memory"=4096}\n'
            "    }\n"
            "+-o GhostObj  <class IOAccelerator, id 0x2>\n"
            "    {\n"
            '      "PerformanceStatisticsAccumulators" = {"bar"=2}\n'
            "    }\n"
        )
        gpus = collector.parse_macos_ioreg_gpus(text)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "Apple M3 Max")
        self.assertEqual(gpus[0]["utilization_pct"], 25.0)
        self.assertEqual(gpus[0]["memory_used_bytes"], 4096)

    def test_multi_gpu_model_scoping_and_vendor_inference(self):
        # Model precedes PerformanceStatistics in each GPU block; GPU 0 must NOT
        # pull GPU 1's model, and vendors must reflect intel / amd.
        text = (
            "+-o IntelAccelerator  <class IOAccelerator, id 0x1>\n"
            "    {\n"
            '      "model" = <"Intel UHD Graphics 630">\n'
            '      "PerformanceStatistics" = {"Device Utilization %"=4,"In use system memory"=1000}\n'
            "    }\n"
            "+-o AMDRadeonX6000  <class IOAccelerator, id 0x2>\n"
            "    {\n"
            '      "model" = <"AMD Radeon Pro 5500M">\n'
            '      "PerformanceStatistics" = {"Device Utilization %"=68,"In use system memory"=2000000}\n'
            "    }\n"
        )
        gpus = collector.parse_macos_ioreg_gpus(text)
        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[0]["name"], "Intel UHD Graphics 630")
        self.assertEqual(gpus[0]["vendor"], "intel")
        self.assertEqual(gpus[0]["utilization_pct"], 4.0)
        self.assertEqual(gpus[1]["name"], "AMD Radeon Pro 5500M")
        self.assertEqual(gpus[1]["vendor"], "amd")
        self.assertEqual(gpus[1]["utilization_pct"], 68.0)

    def test_multi_gpu_missing_model_does_not_steal_next_gpu_model(self):
        text = (
            "+-o Accel0  <class IOAccelerator, id 0x1>\n"
            "    {\n"
            '      "PerformanceStatistics" = {"Device Utilization %"=10}\n'
            "    }\n"
            "+-o Accel1  <class IOAccelerator, id 0x2>\n"
            "    {\n"
            '      "model" = <"AMD Radeon Pro W6800X">\n'
            '      "PerformanceStatistics" = {"Device Utilization %"=50}\n'
            "    }\n"
        )
        gpus = collector.parse_macos_ioreg_gpus(text)
        self.assertEqual(len(gpus), 2)
        self.assertEqual(gpus[0]["name"], "Apple GPU")
        self.assertEqual(gpus[0]["vendor"], "apple")
        self.assertEqual(gpus[1]["name"], "AMD Radeon Pro W6800X")
        self.assertEqual(gpus[1]["vendor"], "amd")

    def test_missing_model_falls_back(self):
        text = '  "PerformanceStatistics" = {"Device Utilization %"=1}\n'
        gpus = collector.parse_macos_ioreg_gpus(text)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "Apple GPU")
        self.assertIsNone(gpus[0]["memory_used_bytes"])

    def test_empty_and_garbage(self):
        self.assertEqual(collector.parse_macos_ioreg_gpus(""), [])
        self.assertEqual(collector.parse_macos_ioreg_gpus(None), [])
        self.assertEqual(collector.parse_macos_ioreg_gpus("no stats here"), [])


class TestParseLinuxAmdGpuFiles(unittest.TestCase):
    def test_full_values(self):
        gpu = collector.parse_linux_amd_gpu_files({
            "mem_info_vram_total": "17163096064",
            "mem_info_vram_used": "209715200",
            "gpu_busy_percent": "37",
            "temp1_input": "45250",
            "power1_average": "32500000",
            "product_name": "AMD Radeon RX 7900 XTX",
        })
        self.assertEqual(gpu["vendor"], "amd")
        self.assertEqual(gpu["name"], "AMD Radeon RX 7900 XTX")
        self.assertEqual(gpu["memory_total_bytes"], 17163096064)
        self.assertEqual(gpu["memory_used_bytes"], 209715200)
        self.assertEqual(gpu["utilization_pct"], 37)
        self.assertAlmostEqual(gpu["temperature_c"], 45.25)
        self.assertAlmostEqual(gpu["power_w"], 32.5)
        self.assertIsNone(gpu["power_limit_w"])
        self.assertIsNone(gpu["fan_pct"])

    def test_power1_input_fallback_power_cap_and_fan_pwm(self):
        gpu = collector.parse_linux_amd_gpu_files({
            "mem_info_vram_total": "25769803776",
            "power1_input": "142000000",
            "power1_cap": "355000000",
            "pwm1": "128",
            "pwm1_max": "255",
            "product_name": "AMD Radeon RX 7900 XTX",
        })
        self.assertAlmostEqual(gpu["power_w"], 142.0)
        self.assertAlmostEqual(gpu["power_limit_w"], 355.0)
        self.assertAlmostEqual(gpu["fan_pct"], 50.2)

    def test_missing_values_become_none(self):
        gpu = collector.parse_linux_amd_gpu_files({"mem_info_vram_total": "8589934592"})
        self.assertEqual(gpu["memory_total_bytes"], 8589934592)
        self.assertIsNone(gpu["memory_used_bytes"])
        self.assertIsNone(gpu["utilization_pct"])
        self.assertIsNone(gpu["temperature_c"])
        self.assertIsNone(gpu["power_w"])
        self.assertIsNone(gpu["power_limit_w"])
        self.assertIsNone(gpu["fan_pct"])
        self.assertEqual(gpu["name"], "AMD GPU")
        self.assertEqual(gpu["vendor"], "amd")

    def test_device_name_fallback_and_garbage(self):
        gpu = collector.parse_linux_amd_gpu_files(
            {"device": "1002 744C", "gpu_busy_percent": "not-a-number"}
        )
        self.assertEqual(gpu["name"], "1002 744C")
        self.assertIsNone(gpu["utilization_pct"])

    def test_busy_percent_clamped(self):
        self.assertEqual(
            collector.parse_linux_amd_gpu_files({"gpu_busy_percent": "150"})["utilization_pct"],
            100,
        )
        self.assertEqual(
            collector.parse_linux_amd_gpu_files({"gpu_busy_percent": "-5"})["utilization_pct"],
            0,
        )


class TestLinuxAmdGpusSysfs(unittest.TestCase):
    def test_nested_hwmon_traversal_and_power1_input(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Real Linux amdgpu sysfs layout: card0/device/hwmon/hwmon0/*
            dev0 = Path(tmp) / "card0" / "device"
            hwmon0 = dev0 / "hwmon" / "hwmon0"
            hwmon0.mkdir(parents=True)
            (dev0 / "mem_info_vram_total").write_text("25769803776\n", encoding="ascii")
            (dev0 / "mem_info_vram_used").write_text("1073741824\n", encoding="ascii")
            (dev0 / "gpu_busy_percent").write_text("42\n", encoding="ascii")
            (dev0 / "product_name").write_text("AMD Radeon RX 7900 XTX\n", encoding="ascii")
            (hwmon0 / "temp1_input").write_text("61500\n", encoding="ascii")
            (hwmon0 / "power1_input").write_text("185000000\n", encoding="ascii")
            (hwmon0 / "power1_cap").write_text("355000000\n", encoding="ascii")
            (hwmon0 / "pwm1").write_text("204\n", encoding="ascii")
            (hwmon0 / "pwm1_max").write_text("255\n", encoding="ascii")

            # Non-amdgpu card (no mem_info_vram_total) & renderD128 must be skipped.
            (Path(tmp) / "card1" / "device").mkdir(parents=True)
            (Path(tmp) / "renderD128").mkdir(parents=True)

            gpus = collector._linux_amd_gpus([], start_index=0, drm_root=tmp)
            self.assertEqual(len(gpus), 1)
            g = gpus[0]
            self.assertEqual(g["index"], 0)
            self.assertEqual(g["name"], "AMD Radeon RX 7900 XTX")
            self.assertEqual(g["vendor"], "amd")
            self.assertEqual(g["memory_total_bytes"], 25769803776)
            self.assertEqual(g["memory_used_bytes"], 1073741824)
            self.assertEqual(g["utilization_pct"], 42)
            self.assertAlmostEqual(g["temperature_c"], 61.5)
            self.assertAlmostEqual(g["power_w"], 185.0)
            self.assertAlmostEqual(g["power_limit_w"], 355.0)
            self.assertAlmostEqual(g["fan_pct"], 80.0)

    def test_hybrid_gpu_index_no_collision_and_no_spurious_nvidia_note(self):
        # Case 1: nvidia-smi skips malformed row 0 and keeps index 1; AMD GPU must get index 2.
        fake_smi = unittest.mock.Mock(
            returncode=0,
            stdout="bad-line\n1, NVIDIA RTX 4090, 24564, 1000, 10, 45, 120, 450, 30\n",
        )
        fake_amd = [{"index": 2, "name": "AMD iGPU", "vendor": "amd"}]

        def _fake_amd_fn(notes, start_index):
            return [{**fake_amd[0], "index": start_index}]

        with unittest.mock.patch.object(collector.sys, "platform", "linux"), \
                unittest.mock.patch.object(collector.os, "name", "posix"), \
                unittest.mock.patch.object(collector, "_find_nvidia_smi", return_value="/usr/bin/nvidia-smi"), \
                unittest.mock.patch.object(collector, "_run_cmd", return_value=fake_smi), \
                unittest.mock.patch.object(collector, "_linux_amd_gpus", side_effect=_fake_amd_fn):
            notes: list[str] = []
            gpus = collector._gpus(notes)
        self.assertEqual([g["index"] for g in gpus], [1, 2])

        # Case 2: AMD-only Linux host must NOT emit spurious 'nvidia-smi not available'.
        with unittest.mock.patch.object(collector.sys, "platform", "linux"), \
                unittest.mock.patch.object(collector.os, "name", "posix"), \
                unittest.mock.patch.object(collector, "_find_nvidia_smi", return_value=None), \
                unittest.mock.patch.object(collector, "_linux_amd_gpus", side_effect=_fake_amd_fn):
            notes = []
            gpus = collector._gpus(notes)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["index"], 0)
        self.assertNotIn("nvidia-smi not available", notes)


class TestCpuCountersAndFallbacks(unittest.TestCase):
    def setUp(self):
        collector._reset_cpu_state()

    def tearDown(self):
        collector._reset_cpu_state()

    def test_rapid_requests_return_cached_pct_not_none(self):
        # Cold start measures (100, 200) -> (140, 300): d_idle=40, d_total=100 -> 60.0%
        samples = iter([(100, 200), (140, 300), (140, 300), (180, 400)])
        clock = [10.0]

        def _fake_monotonic():
            return clock[0]

        def _fake_sleep(_s):
            # Lock must NOT be held across time.sleep on cold start!
            acquired = collector._cpu_lock.acquire(blocking=False)
            self.assertTrue(acquired, "_cpu_lock must not be held during sleep")
            collector._cpu_lock.release()
            clock[0] += 0.15

        with unittest.mock.patch.object(collector, "_read_cpu_counters", side_effect=samples), \
                unittest.mock.patch.object(collector.time, "monotonic", side_effect=_fake_monotonic), \
                unittest.mock.patch.object(collector.time, "sleep", side_effect=_fake_sleep):
            first = collector._cpu_usage_counters()
            self.assertEqual(first, 60.0)

            # Rapid call 10ms later (< CPU_MIN_DELTA_S) returns cached 60.0 without consuming sample.
            clock[0] += 0.01
            rapid = collector._cpu_usage_counters()
            self.assertEqual(rapid, 60.0)

            # After min delta window, identical counters (d_total==0) STILL return 60.0 (not None).
            clock[0] += 0.2
            zero_delta = collector._cpu_usage_counters()
            self.assertEqual(zero_delta, 60.0)

            # Next sample after min delta updates cleanly: (140,300)->(180,400) => d_idle=40, d_total=100 => 60.0
            clock[0] += 0.2
            updated = collector._cpu_usage_counters()
            self.assertEqual(updated, 60.0)

    def test_windows_nvsmi_fallback_path(self):
        expected = r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"
        with unittest.mock.patch.object(collector.os, "name", "nt"), \
                unittest.mock.patch.object(collector.shutil, "which", return_value=None), \
                unittest.mock.patch.object(
                    collector.os.path, "isfile", side_effect=lambda p: p == expected
                ):
            self.assertEqual(collector._find_nvidia_smi(), expected)

    def test_extra_disk_paths_cli_and_env(self):
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            old_env = os.environ.get("INFRAMGT_DISK_PATHS")
            os.environ["INFRAMGT_DISK_PATHS"] = tmp1
            try:
                disks = collector._disks(extra_paths=[tmp2, "/nonexistent/inframgt/path"])
            finally:
                if old_env is None:
                    os.environ.pop("INFRAMGT_DISK_PATHS", None)
                else:
                    os.environ["INFRAMGT_DISK_PATHS"] = old_env
            mounts = [d["mount"] for d in disks]
            self.assertIn(tmp1, mounts)
            self.assertIn(tmp2, mounts)
            self.assertNotIn("/nonexistent/inframgt/path", mounts)
            for d in disks:
                self.assertIn("total_bytes", d)
                self.assertIn("used_bytes", d)
                self.assertGreaterEqual(d["total_bytes"], 0)


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        self.snap = collector.snapshot("test-node")

    def test_top_level_schema(self):
        self.assertEqual(self.snap["schema"], "inframgt.collector.v1")
        self.assertEqual(self.snap["node_id"], "test-node")
        self.assertIsInstance(self.snap["collected_at"], str)
        self.assertTrue(self.snap["collected_at"].endswith("Z"))
        for key in (
            "hostname", "os", "uptime_s", "cpu", "memory",
            "gpus", "disks", "quality", "notes",
        ):
            self.assertIn(key, self.snap)
        self.assertIsInstance(self.snap["gpus"], list)
        self.assertIsInstance(self.snap["disks"], list)
        self.assertIsInstance(self.snap["notes"], list)
        self.assertIsInstance(self.snap["quality"], dict)

    def test_numeric_types(self):
        cores = self.snap["cpu"]["cores"]
        self.assertIsNone(cores) if cores is None else self.assertIsInstance(cores, int)
        for value in (self.snap["cpu"]["usage_pct"], self.snap["cpu"]["load_1m"]):
            self.assertTrue(value is None or isinstance(value, (int, float)))
        for value in self.snap["memory"].values():
            self.assertTrue(value is None or isinstance(value, (int, float)))

    def test_quality_covers_all_metric_leaves(self):
        snap = self.snap
        quality = snap["quality"]
        allowed = {"measured", "estimated", "unavailable"}
        for value in quality.values():
            self.assertIn(value, allowed)

        required = [
            "cpu.usage_pct", "cpu.load_1m",
            "memory.used_bytes", "memory.total_bytes",
            "memory.available_bytes", "memory.usage_pct",
            "uptime_s",
        ]
        for i in range(len(snap["disks"])):
            required += [f"disks.{i}.total_bytes", f"disks.{i}.used_bytes"]
        for i in range(len(snap["gpus"])):
            required += [
                f"gpus.{i}.{f}"
                for f in (
                    "memory_total_bytes", "memory_used_bytes", "utilization_pct",
                    "temperature_c", "power_w", "power_limit_w", "fan_pct",
                )
            ]
        for path in required:
            self.assertIn(path, quality)

        for path, mark in quality.items():
            value = resolve_path(snap, path)
            if value is None:
                self.assertEqual(mark, "unavailable", path)
            else:
                self.assertIn(mark, {"measured", "estimated"}, path)

    def test_usage_pct_in_range(self):
        # Must not vacuously pass when CPU or memory metrics are None.
        usage = self.snap["cpu"]["usage_pct"]
        self.assertIsNotNone(usage)
        self.assertGreaterEqual(usage, 0.0)
        self.assertLessEqual(usage, 100.0)

        mem_pct = self.snap["memory"]["usage_pct"]
        self.assertIsNotNone(mem_pct)
        self.assertGreaterEqual(mem_pct, 0.0)
        self.assertLessEqual(mem_pct, 100.0)


class TestTailscaleIp(unittest.TestCase):
    def test_success(self):
        fake = unittest.mock.Mock(returncode=0, stdout="100.64.0.10\n")
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            self.assertEqual(collector._tailscale_ip(), "100.64.0.10")

    def test_command_failure_returns_none(self):
        fake = unittest.mock.Mock(returncode=1, stdout="")
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            self.assertIsNone(collector._tailscale_ip())

    def test_unparsable_output_returns_none(self):
        fake = unittest.mock.Mock(returncode=0, stdout="not-an-ip\nfd7a::1\n")
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            self.assertIsNone(collector._tailscale_ip())

    def test_exception_returns_none(self):
        with unittest.mock.patch.object(
            collector, "_run_cmd", side_effect=OSError("boom")
        ):
            self.assertIsNone(collector._tailscale_ip())


class TestTailscaleBin(unittest.TestCase):
    def test_which_result_wins(self):
        with unittest.mock.patch.object(collector.shutil, "which", return_value="/opt/ts"):
            self.assertEqual(collector._tailscale_bin(), "/opt/ts")

    def test_candidate_found_when_which_fails(self):
        with unittest.mock.patch.object(collector.shutil, "which", return_value=None), \
                unittest.mock.patch.object(collector.os.path, "isfile", return_value=True):
            result = collector._tailscale_bin()
        self.assertIsNotNone(result)
        self.assertIn("tailscale", result.lower())

    def test_none_when_nothing_exists(self):
        with unittest.mock.patch.object(collector.shutil, "which", return_value=None), \
                unittest.mock.patch.object(collector.os.path, "isfile", return_value=False):
            self.assertIsNone(collector._tailscale_bin())


class TestMacosGpus(unittest.TestCase):
    def test_parses_ioreg_output(self):
        fake = unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            gpus = collector._macos_gpus([])
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["vendor"], "apple")

    def test_command_failure_note(self):
        fake = unittest.mock.Mock(returncode=1, stdout="")
        notes: list[str] = []
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            self.assertEqual(collector._macos_gpus(notes), [])
        self.assertIn("ioreg command failed", notes)

    def test_no_data_note(self):
        fake = unittest.mock.Mock(returncode=0, stdout="nothing useful\n")
        notes: list[str] = []
        with unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            self.assertEqual(collector._macos_gpus(notes), [])
        self.assertIn("ioreg returned no GPU data", notes)

    def test_command_raises_note(self):
        notes: list[str] = []
        with unittest.mock.patch.object(collector, "_run_cmd", side_effect=OSError("boom")):
            self.assertEqual(collector._macos_gpus(notes), [])
        self.assertIn("ioreg command failed", notes)


class TestGpusDarwinFallback(unittest.TestCase):
    def test_darwin_skips_nvidia_smi_and_omits_spurious_note(self):
        fake = unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
        with unittest.mock.patch.object(collector.shutil, "which") as mock_which, \
                unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            notes: list[str] = []
            gpus = collector._gpus(notes)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["vendor"], "apple")
        mock_which.assert_not_called()
        self.assertNotIn("nvidia-smi not available", notes)

    def test_darwin_top_l2_fallback_to_l1(self):
        calls: list[list[str]] = []

        def _fake_cmd(cmd, timeout=2.5):
            calls.append(list(cmd))
            if cmd == ["top", "-l", "2", "-n", "0"]:
                return unittest.mock.Mock(returncode=1, stdout="")
            if cmd == ["top", "-l", "1", "-n", "0"]:
                return unittest.mock.Mock(
                    returncode=0,
                    stdout="CPU usage: 12.0% user, 8.0% sys, 80.0% idle\n",
                )
            if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
                return unittest.mock.Mock(returncode=0, stdout="17179869184\n")
            if cmd == ["vm_stat"]:
                return unittest.mock.Mock(
                    returncode=0,
                    stdout="page size of 4096 bytes\nPages active: 100.\nPages free: 200.\n",
                )
            if cmd[0] == "ioreg":
                return unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
            return unittest.mock.Mock(returncode=0, stdout="Apple M2 Max\n")

        collector._clear_static_caches()
        try:
            with unittest.mock.patch.object(collector.os, "name", "posix"), \
                    unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                    unittest.mock.patch.object(collector, "_run_cmd", side_effect=_fake_cmd):
                snap = collector.snapshot("mac-fallback")
            self.assertEqual(snap["cpu"]["usage_pct"], 20.0)
            self.assertEqual(snap["quality"]["cpu.usage_pct"], "measured")
            self.assertIn(["top", "-l", "2", "-n", "0"], calls)
            self.assertIn(["top", "-l", "1", "-n", "0"], calls)
        finally:
            collector._clear_static_caches()

    def test_darwin_top_timeout_falls_back_to_loadavg(self):
        def _fake_cmd(cmd, timeout=2.5):
            if cmd[0] == "top":
                raise subprocess.TimeoutExpired(cmd, timeout)
            if cmd[:2] == ["sysctl", "-n"] and cmd[2] == "hw.memsize":
                return unittest.mock.Mock(returncode=0, stdout="17179869184\n")
            if cmd == ["vm_stat"]:
                return unittest.mock.Mock(
                    returncode=0,
                    stdout="page size of 4096 bytes\nPages active: 100.\nPages free: 200.\n",
                )
            if cmd[0] == "ioreg":
                return unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
            return unittest.mock.Mock(returncode=0, stdout="Apple M2 Max\n")

        collector._clear_static_caches()
        try:
            with unittest.mock.patch.object(collector.os, "name", "posix"), \
                    unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                    unittest.mock.patch.object(collector, "_run_cmd", side_effect=_fake_cmd), \
                    unittest.mock.patch.object(collector, "_cpu_usage_macos", return_value=33.3):
                snap = collector.snapshot("mac-timeout")
            self.assertEqual(snap["cpu"]["usage_pct"], 33.3)
            self.assertEqual(snap["quality"]["cpu.usage_pct"], "estimated")
        finally:
            collector._clear_static_caches()


class TestServeArgsAndCLI(unittest.TestCase):
    def test_serve_defaults(self):
        args = collector.build_parser().parse_args(["serve"])
        self.assertIsNone(args.bind)
        self.assertFalse(args.tailscale)
        self.assertFalse(args.tailscale_fallback)
        self.assertFalse(args.verbose)

    def test_serve_tailscale_flag(self):
        args = collector.build_parser().parse_args(["serve", "--tailscale"])
        self.assertTrue(args.tailscale)

    def test_serve_bind_still_accepted(self):
        args = collector.build_parser().parse_args(["serve", "--bind", "0.0.0.0"])
        self.assertEqual(args.bind, "0.0.0.0")

    def test_version_flag(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                collector.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn(collector.VERSION, buf.getvalue())

    def test_once_command(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = collector.main(["once", "--node-id", "cli-once"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["schema"], "inframgt.collector.v1")
        self.assertEqual(data["node_id"], "cli-once")

    def test_cmd_serve_fail_closed_token_env_unset_and_whitespace(self):
        env_var = "INFRAMGT_TEST_MISSING_TOKEN_999"
        os.environ.pop(env_var, None)
        args = collector.build_parser().parse_args(["serve", "--token-env", env_var])
        err = io.StringIO()
        with redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                collector.cmd_serve(args)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("refusing to start unauthenticated", err.getvalue())

        os.environ[env_var] = "   \t  "
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                with self.assertRaises(SystemExit) as ctx:
                    collector.cmd_serve(args)
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("unset or empty", err.getvalue())
        finally:
            os.environ.pop(env_var, None)

    def test_cmd_serve_tailscale_fails_fast_without_fallback(self):
        args = collector.build_parser().parse_args(["serve", "--tailscale"])
        err = io.StringIO()
        with unittest.mock.patch.object(collector, "_tailscale_ip", return_value=None), \
                redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                collector.cmd_serve(args)
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("could not determine Tailscale IP", err.getvalue())

    def test_cmd_serve_tailscale_fallback_binds_loopback(self):
        args = collector.build_parser().parse_args(
            ["serve", "--tailscale", "--tailscale-fallback", "--port", "0"]
        )
        fake_srv = unittest.mock.Mock()
        fake_srv.server_port = 12345
        fake_srv.serve_forever.side_effect = KeyboardInterrupt()
        err = io.StringIO()
        with unittest.mock.patch.object(collector, "_tailscale_ip", return_value=None), \
                unittest.mock.patch.object(collector, "make_server", return_value=fake_srv) as m_srv, \
                redirect_stderr(err):
            collector.cmd_serve(args)
        self.assertEqual(m_srv.call_args[0][0], "127.0.0.1")
        self.assertIn("falling back to 127.0.0.1", err.getvalue())
        fake_srv.server_close.assert_called_once()

    def test_cmd_serve_rejects_bind_and_tailscale_or_bad_cidr(self):
        args = collector.build_parser().parse_args(
            ["serve", "--tailscale", "--bind", "127.0.0.1"]
        )
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                collector.cmd_serve(args)
        self.assertEqual(ctx.exception.code, 1)

        args_bad_cidr = collector.build_parser().parse_args(
            ["serve", "--allowed-cidrs", "not-a-cidr"]
        )
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                collector.cmd_serve(args_bad_cidr)
        self.assertEqual(ctx.exception.code, 1)

    def test_cmd_serve_installs_and_restores_sigterm(self):
        args = collector.build_parser().parse_args(["serve", "--port", "0"])
        fake_srv = unittest.mock.Mock()
        fake_srv.server_port = 12345
        fake_srv.serve_forever.side_effect = KeyboardInterrupt()
        orig = signal.getsignal(signal.SIGTERM)
        with unittest.mock.patch.object(collector, "make_server", return_value=fake_srv), \
                redirect_stderr(io.StringIO()):
            collector.cmd_serve(args)
        self.assertEqual(signal.getsignal(signal.SIGTERM), orig)


class TestHTTP(unittest.TestCase):
    TOKEN = "secret"

    @classmethod
    def setUpClass(cls):
        cls.server = collector.make_server("127.0.0.1", 0, "test-node", token=cls.TOKEN)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def base(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_health_requires_token(self):
        status, headers, _raw, body = http_request(self.base("/health"))
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")

    def test_health_with_token(self):
        status, headers, _raw, body = http_request(self.base("/health"), token=self.TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["node_id"], "test-node")
        self.assertTrue(body["time"].endswith("Z"))
        self.assertEqual(headers.get("Content-Type"), "application/json; charset=utf-8")
        # Server header must not leak Python version.
        server_hdr = headers.get("Server", "")
        self.assertNotIn("Python", server_hdr)
        self.assertIn("InfraMGT-Collector/", server_hdr)

    def test_lowercase_bearer_and_whitespace_strip(self):
        status, _h, _r, body = http_request(
            self.base("/health"), auth_header=f"bearer   {self.TOKEN}   "
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_health_bad_token(self):
        status, body = http_get(self.base("/health"), token="wrong")
        self.assertEqual(status, 401)

    def test_snapshot_with_token(self):
        status, body = http_get(self.base("/v1/snapshot"), token=self.TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["schema"], "inframgt.collector.v1")
        self.assertEqual(body["node_id"], "test-node")

    def test_post_is_405(self):
        status, headers, _raw, body = http_request(
            self.base("/v1/snapshot"), token=self.TOKEN, method="POST"
        )
        self.assertEqual(status, 405)
        self.assertEqual(body, {"error": "method not allowed"})
        self.assertEqual(headers.get("Allow"), "GET")
        status, headers, _raw, _body = http_request(
            self.base("/v1/snapshot"), method="POST"
        )
        self.assertEqual(status, 401)  # auth checked before method
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")

    def test_options_and_trace_and_propfind_are_json_405_auth_first(self):
        for verb in ("OPTIONS", "TRACE", "PROPFIND"):
            # Unauthorized first -> 401 JSON + security headers + WWW-Authenticate
            status, headers, _raw, body = http_request(
                self.base("/health"), method=verb
            )
            self.assertEqual(status, 401, verb)
            self.assertEqual(body, {"error": "unauthorized"}, verb)
            self.assertEqual(headers.get("WWW-Authenticate"), "Bearer", verb)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", verb)

            # Authorized -> 405 JSON + Allow: GET + security headers + Connection: close
            status, headers, _raw, body = http_request(
                self.base("/health"), token=self.TOKEN, method=verb
            )
            self.assertEqual(status, 405, verb)
            self.assertEqual(body, {"error": "method not allowed"}, verb)
            self.assertEqual(headers.get("Allow"), "GET", verb)
            self.assertEqual(headers.get("Connection"), "close", verb)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", verb)
            self.assertEqual(
                headers.get("Content-Type"), "application/json; charset=utf-8", verb
            )

    def test_unknown_path_404(self):
        status, body = http_get(self.base("/nope"), token=self.TOKEN)
        self.assertEqual(status, 404)
        self.assertEqual(body, {"error": "not found"})

    def test_security_headers_and_http11(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/health", headers={"Authorization": f"Bearer {self.TOKEN}"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.version, 11)
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertEqual(
                resp.getheader("Content-Security-Policy"),
                "default-src 'none'; frame-ancestors 'none'",
            )
        finally:
            conn.close()

    def test_non_ascii_bearer_header_is_401(self):
        req = urllib.request.Request(self.base("/health"), method="GET")
        req.add_header("Authorization", "Bearer \u00fcnicode")
        try:
            with urllib.request.urlopen(req, timeout=10):
                self.fail("expected 401")
        except urllib.error.HTTPError as err:
            try:
                self.assertEqual(err.code, 401)
                self.assertEqual(
                    json.loads(err.read().decode("utf-8")), {"error": "unauthorized"}
                )
            finally:
                err.close()

    def test_head_has_no_body(self):
        req = urllib.request.Request(self.base("/health"), method="HEAD")
        req.add_header("Authorization", f"Bearer {self.TOKEN}")
        try:
            with urllib.request.urlopen(req, timeout=10):
                self.fail("expected 405")
        except urllib.error.HTTPError as err:
            try:
                self.assertEqual(err.code, 405)
                self.assertEqual(err.read(), b"")
                self.assertEqual(err.headers.get("Allow"), "GET")
                self.assertEqual(err.headers.get("X-Content-Type-Options"), "nosniff")
            finally:
                err.close()


class TestHTTPCacheCIDRAndHardening(unittest.TestCase):
    def test_ttl_cache_single_flight_and_expiry(self):
        calls = 0
        barrier_started = threading.Event()
        release = threading.Event()

        def _slow_snap(node_id):
            nonlocal calls
            calls += 1
            barrier_started.set()
            release.wait(timeout=2.0)
            return {"schema": collector.SCHEMA, "node_id": node_id, "call": calls}

        srv = collector.make_server("127.0.0.1", 0, "cache-node", cache_ttl_s=0.35)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/v1/snapshot"
            results: list[dict] = []

            def _worker():
                status, body = http_get(url)
                self.assertEqual(status, 200)
                results.append(body)

            with unittest.mock.patch.object(collector, "snapshot", side_effect=_slow_snap):
                t1 = threading.Thread(target=_worker)
                t2 = threading.Thread(target=_worker)
                t1.start()
                self.assertTrue(barrier_started.wait(timeout=2.0))
                t2.start()
                time.sleep(0.05)
                release.set()
                t1.join(timeout=5)
                t2.join(timeout=5)

                # Both concurrent callers shared the single-flight snapshot.
                self.assertEqual(calls, 1)
                self.assertEqual([r["call"] for r in results], [1, 1])

                # Immediate follow-up hits cache.
                status, body = http_get(url)
                self.assertEqual(status, 200)
                self.assertEqual(body["call"], 1)
                self.assertEqual(calls, 1)

                # After TTL expires, snapshot runs again.
                time.sleep(0.4)
                status, body = http_get(url)
                self.assertEqual(status, 200)
                self.assertEqual(body["call"], 2)
                self.assertEqual(calls, 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_allowed_cidrs_denies_and_allows(self):
        srv_deny = collector.make_server(
            "127.0.0.1", 0, "cidr-node", token="tok", allowed_cidrs=["100.64.0.0/10"]
        )
        t_deny = threading.Thread(target=srv_deny.serve_forever, daemon=True)
        t_deny.start()
        try:
            # Denied even with valid token and even on TRACE (CIDR checked first).
            for verb in ("GET", "TRACE"):
                status, _h, _r, body = http_request(
                    f"http://127.0.0.1:{srv_deny.server_port}/health",
                    token="tok",
                    method=verb,
                )
                self.assertEqual(status, 403, verb)
                self.assertEqual(body, {"error": "forbidden"}, verb)
        finally:
            srv_deny.shutdown()
            srv_deny.server_close()
            t_deny.join(timeout=5)

        srv_allow = collector.make_server(
            "127.0.0.1", 0, "cidr-node", allowed_cidrs=["127.0.0.1/32"]
        )
        t_allow = threading.Thread(target=srv_allow.serve_forever, daemon=True)
        t_allow.start()
        try:
            status, body = http_get(f"http://127.0.0.1:{srv_allow.server_port}/health")
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "ok")
        finally:
            srv_allow.shutdown()
            srv_allow.server_close()
            t_allow.join(timeout=5)

    def test_bounded_concurrency_returns_503_when_saturated(self):
        entered = threading.Event()
        release = threading.Event()

        def _blocking_snap(node_id):
            entered.set()
            release.wait(timeout=3.0)
            return {"schema": collector.SCHEMA, "node_id": node_id}

        srv = collector.make_server(
            "127.0.0.1", 0, "cap-node", max_workers=1, cache_ttl_s=0.0
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/v1/snapshot"
            holder_status: list[int] = []

            def _hold():
                st, _ = http_get(url)
                holder_status.append(st)

            with unittest.mock.patch.object(collector, "snapshot", side_effect=_blocking_snap):
                t1 = threading.Thread(target=_hold)
                t1.start()
                self.assertTrue(entered.wait(timeout=2.0))
                status, headers, _raw, body = http_request(
                    f"http://127.0.0.1:{srv.server_port}/health"
                )
                self.assertEqual(status, 503)
                self.assertEqual(body, {"error": "server busy"})
                self.assertEqual(headers.get("Retry-After"), "1")
                release.set()
                t1.join(timeout=5)
                self.assertEqual(holder_status, [200])
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=5)

    def test_allow_reuse_address_and_ipv6_family(self):
        self.assertEqual(
            collector.SnapshotHTTPServer.allow_reuse_address, os.name != "nt"
        )
        # Verify IPv6 selection without failing on hosts with IPv6 disabled.
        with unittest.mock.patch.object(collector.ThreadingHTTPServer, "__init__", return_value=None):
            srv = collector.SnapshotHTTPServer(
                ("::1", 0), collector.SnapshotHandler, "v6-node"
            )
            self.assertEqual(srv.address_family, socket.AF_INET6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
