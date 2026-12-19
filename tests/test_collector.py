"""Unit tests for the InfraMGT node collector.

Run from the repo root:  python tests/test_collector.py -v
"""
import json
import sys
import threading
import unittest.mock
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import collector  # noqa: E402


def resolve_path(snapshot: dict, dotted: str):
    """Resolve a dotted quality path like 'gpus.0.power_w' in a snapshot."""
    cur = snapshot
    for part in dotted.split("."):
        cur = cur[int(part)] if part.isdigit() else cur[part]
    return cur


def http_get(url: str, token: str | None = None, method: str = "GET"):
    req = urllib.request.Request(url, method=method)
    if token is not None:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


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
        # The first line has no commas/fields -> skipped; the second has no
        # usable index -> skipped.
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
        self.assertNotIn("HugePages_Total", info)  # no unit -> not kB, ignored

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

    def test_parse_proc_uptime(self):
        self.assertAlmostEqual(collector.parse_proc_uptime("12345.67 23456.78\n"), 12345.67)

    def test_parse_proc_uptime_garbage(self):
        self.assertIsNone(collector.parse_proc_uptime("garbage"))
        self.assertIsNone(collector.parse_proc_uptime(""))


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
        self.assertEqual(gpus[0]["utilization_pct"], 7.0)
        self.assertEqual(gpus[0]["memory_used_bytes"], 999)

    def test_two_gpus_indexed(self):
        gpus = collector.parse_macos_ioreg_gpus(IOREG_SAMPLE + IOREG_SAMPLE)
        self.assertEqual([g["index"] for g in gpus], [0, 1])
        self.assertEqual([g["name"] for g in gpus], ["Apple M2 Max", "Apple M2 Max"])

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

    def test_missing_values_become_none(self):
        gpu = collector.parse_linux_amd_gpu_files({"mem_info_vram_total": "8589934592"})
        self.assertEqual(gpu["memory_total_bytes"], 8589934592)
        self.assertIsNone(gpu["memory_used_bytes"])
        self.assertIsNone(gpu["utilization_pct"])
        self.assertIsNone(gpu["temperature_c"])
        self.assertIsNone(gpu["power_w"])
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


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        self.snap = collector.snapshot("test-node")

    def test_top_level_schema(self):
        self.assertEqual(self.snap["schema"], "inframgt.collector.v1")
        self.assertEqual(self.snap["node_id"], "test-node")
        self.assertIsInstance(self.snap["collected_at"], str)
        self.assertTrue(self.snap["collected_at"].endswith("Z"))
        for key in ("hostname", "os", "uptime_s", "cpu", "memory",
                    "gpus", "disks", "quality", "notes"):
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

        # Required paths for present structures.
        required = [
            "cpu.usage_pct", "cpu.load_1m",
            "memory.used_bytes", "memory.total_bytes",
            "memory.available_bytes", "memory.usage_pct",
            "uptime_s",
        ]
        for i in range(len(snap["disks"])):
            required += [f"disks.{i}.total_bytes", f"disks.{i}.used_bytes"]
        for i in range(len(snap["gpus"])):
            required += [f"gpus.{i}.{f}" for f in (
                "memory_total_bytes", "memory_used_bytes", "utilization_pct",
                "temperature_c", "power_w", "power_limit_w", "fan_pct")]
        for path in required:
            self.assertIn(path, quality)

        # Every null numeric leaf must be marked unavailable; every
        # non-null one measured or estimated.
        for path, mark in quality.items():
            value = resolve_path(snap, path)
            if value is None:
                self.assertEqual(mark, "unavailable", path)
            else:
                self.assertIn(mark, {"measured", "estimated"}, path)

    def test_usage_pct_in_range(self):
        usage = self.snap["cpu"]["usage_pct"]
        if usage is not None:
            self.assertGreaterEqual(usage, 0.0)
            self.assertLessEqual(usage, 100.0)
        mem_pct = self.snap["memory"]["usage_pct"]
        if mem_pct is not None:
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
        with unittest.mock.patch.object(collector, "_run_cmd",
                                        side_effect=OSError("boom")):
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
    def test_darwin_uses_ioreg_when_no_smi(self):
        fake = unittest.mock.Mock(returncode=0, stdout=IOREG_SAMPLE)
        with unittest.mock.patch.object(collector.shutil, "which", return_value=None), \
                unittest.mock.patch.object(collector.sys, "platform", "darwin"), \
                unittest.mock.patch.object(collector, "_run_cmd", return_value=fake):
            notes: list[str] = []
            gpus = collector._gpus(notes)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["vendor"], "apple")
        self.assertIn("nvidia-smi not available", notes)


class TestServeArgs(unittest.TestCase):
    def test_serve_defaults(self):
        args = collector.build_parser().parse_args(["serve"])
        self.assertIsNone(args.bind)
        self.assertFalse(args.tailscale)

    def test_serve_tailscale_flag(self):
        args = collector.build_parser().parse_args(["serve", "--tailscale"])
        self.assertTrue(args.tailscale)

    def test_serve_bind_still_accepted(self):
        args = collector.build_parser().parse_args(["serve", "--bind", "0.0.0.0"])
        self.assertEqual(args.bind, "0.0.0.0")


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
        status, body = http_get(self.base("/health"))
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_health_with_token(self):
        status, body = http_get(self.base("/health"), token=self.TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["node_id"], "test-node")
        self.assertTrue(body["time"].endswith("Z"))

    def test_health_bad_token(self):
        status, body = http_get(self.base("/health"), token="wrong")
        self.assertEqual(status, 401)

    def test_snapshot_with_token(self):
        status, body = http_get(self.base("/v1/snapshot"), token=self.TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["schema"], "inframgt.collector.v1")
        self.assertEqual(body["node_id"], "test-node")

    def test_post_is_405(self):
        status, body = http_get(self.base("/v1/snapshot"), token=self.TOKEN, method="POST")
        self.assertEqual(status, 405)
        status, _ = http_get(self.base("/v1/snapshot"), method="POST")
        self.assertEqual(status, 401)  # auth checked before method

    def test_unknown_path_404(self):
        status, body = http_get(self.base("/nope"), token=self.TOKEN)
        self.assertEqual(status, 404)
        self.assertEqual(body, {"error": "not found"})

    def test_security_headers(self):
        req = urllib.request.Request(self.base("/health"))
        req.add_header("Authorization", f"Bearer {self.TOKEN}")
        with urllib.request.urlopen(req, timeout=10) as resp:
            headers = resp.headers
            self.assertEqual(resp.status, 200)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Content-Security-Policy"],
                         "default-src 'none'; frame-ancestors 'none'")


if __name__ == "__main__":
    unittest.main(verbosity=2)
