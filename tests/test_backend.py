"""Tests for the InfraMGT backend core package (stdlib only).

Runnable with: python tests/test_backend.py -v
Uses injected adapter_fetch so it passes even before inframgt/adapters.py exists.
"""

import contextlib
import io
import json
import os
import socket
import sys
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inframgt import __main__ as inframgt_main
from inframgt import config as config_mod
from inframgt import server as server_mod
from inframgt.config import load_config, sanitized_config
from inframgt.models import normalize_endpoint_quality
from inframgt.poller import Poller, build_overview
from inframgt.server import create_server
from inframgt.store import HistoryStore

# ---------------------------------------------------------------------------
# Mock collector (physical node)
# ---------------------------------------------------------------------------

MOCK_SNAPSHOT = {
    "schema": "inframgt.collector.v1",
    "node_id": "workstation",
    "collected_at": "2026-01-01T00:00:00+00:00",
    "hostname": "ws01",
    "os": {"name": "Windows", "version": "11"},
    "uptime_s": 12345.5,
    "cpu": {"model": "Ryzen 9", "cores": 16, "usage_pct": 12.5, "load_1m": 1.5},
    "memory": {"total_bytes": 34359738368, "used_bytes": 17179869184,
               "available_bytes": 17179869184, "usage_pct": 50.0},
    "gpus": [{"index": 0, "name": "RTX 4090", "vendor": "nvidia",
              "memory_total_bytes": 25769803776, "memory_used_bytes": 2147483648,
              "utilization_pct": 33.3, "temperature_c": 55.0, "power_w": 120.0,
              "power_limit_w": 450.0, "fan_pct": 40.0}],
    "disks": [{"mount": "C:\\", "total_bytes": 1000204886016, "used_bytes": 500102443008}],
    "quality": {"cpu.usage_pct": "measured", "gpus.0.utilization_pct": "estimated"},
    "notes": ["mock collector"],
}


class MockCollectorHandler(BaseHTTPRequestHandler):
    state = {"fail": False}

    def do_GET(self):
        if self.path != "/v1/snapshot":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if MockCollectorHandler.state["fail"]:
            body = b'{"error": "down"}'
            self.send_response(503)
        else:
            body = json.dumps(MOCK_SNAPSHOT).encode("utf-8")
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


# ---------------------------------------------------------------------------
# Fake adapter (logical endpoints) - no inframgt.adapters needed
# ---------------------------------------------------------------------------

FAKE_STATE = {"calls": 0, "fail_ids": set()}


def fake_adapter_fetch(endpoint, timeout):
    FAKE_STATE["calls"] += 1
    if endpoint["id"] in FAKE_STATE["fail_ids"]:
        return {"id": endpoint["id"], "reachable": False, "error": "connection refused"}
    total_gen = 1000.0 + FAKE_STATE["calls"] * 250.0
    total_prompt = 2000.0 + FAKE_STATE["calls"] * 500.0
    return {
        "id": endpoint["id"],
        "name": endpoint["name"],
        "engine": endpoint["engine"],
        "detected_engine": "vllm",
        "base_url": endpoint["base_url"],
        "nodes": endpoint["nodes"],
        "reachable": True,
        "error": None,
        "latency_ms": 12.3,
        "last_seen": None,
        "capabilities": ["chat", "completions"],
        "models_loaded": [{"id": "model-a", "quantization": "q4_K_M",
                           "context_length": 8192, "size_bytes": 4000000000,
                           "state": "loaded"}],
        "models_available": [{"id": "model-b", "quantization": None,
                              "context_length": 4096, "size_bytes": None}],
        "requests": {"active": 1, "queued": 0, "max_concurrency": 8,
                     "total_completed": 100, "failed": 0},
        "tokens": {"prompt_per_sec": None, "generation_per_sec": None,
                   "total_prompt": total_prompt, "total_generation": total_gen},
        "metrics": {"gpu_memory_used_bytes": 2147483648, "gpu_utilization_pct": 40.0,
                    "memory_used_bytes": 6000000000, "kv_cache_usage": 0.12},
        "quality": {"tokens.total_generation": "measured",
                    "metrics.gpu_utilization_pct": "estimated"},
        "notes": ["fake adapter"],
    }


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------

class TestConfig(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def test_defaults_created_when_missing(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "newconfig.json"
            cfg = load_config(str(p))
            self.assertTrue(p.exists())
            self.assertEqual(cfg["server"]["host"], "127.0.0.1")
            self.assertEqual(cfg["server"]["port"], 8787)
            self.assertEqual(cfg["server"]["allowed_cidrs"], [])
            self.assertEqual(cfg["poll"]["interval_s"], 10)
            self.assertEqual(cfg["poll"]["timeout_s"], 4)
            self.assertTrue(cfg["history"]["enabled"])
            self.assertEqual(cfg["history"]["retention_days"], 14)
            self.assertEqual(cfg["nodes"], [])
            self.assertEqual(cfg["endpoints"], [])

    def test_normalization_node_to_nodes_and_db_path(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "nodes": [{"id": "n1", "url": "http://127.0.0.1:1", "token_env": "T"}],
                "endpoints": [{"id": "e1", "base_url": "http://127.0.0.1:2",
                               "node": "n1", "api_key_env": "K"}],
                "history": {"db_path": "data/x.db"},
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            self.assertEqual(loaded["endpoints"][0]["nodes"], ["n1"])
            self.assertNotIn("node", loaded["endpoints"][0])
            self.assertTrue(os.path.isabs(loaded["history"]["db_path"]))
            self.assertTrue(loaded["history"]["db_path"].startswith(str(Path(tmp).resolve())))

    def test_sanitized_strips_internal_and_secret_keys(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "nodes": [{"id": "n1", "url": "http://127.0.0.1:1", "token_env": "T",
                           "_internal": "x"}],
                "endpoints": [{"id": "e1", "base_url": "http://127.0.0.1:2",
                               "api_key_env": "K", "api_key": "sk-literal-should-not-exist"}],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            san = sanitized_config(loaded)
            self.assertNotIn("_config_path", san)
            self.assertNotIn("_internal", san["nodes"][0])
            self.assertNotIn("api_key", san["endpoints"][0])
            self.assertNotIn("sk-literal-should-not-exist", json.dumps(san))
            self.assertEqual(san["endpoints"][0]["api_key_env"], "K")
            self.assertEqual(san["nodes"][0]["token_env"], "T")

    def test_invalid_json_raises_valueerror(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.json"
            p.write_text("{oops")
            with self.assertRaises(ValueError):
                load_config(str(p))

    def test_node_without_id_raises(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps({"nodes": [{"url": "http://x"}]}))
            with self.assertRaises(ValueError):
                load_config(str(p))


class TestModelsQuality(unittest.TestCase):
    def test_normalize_endpoint_quality_rules(self):
        snap = {"requests": {"active": None}, "tokens": {"total_generation": 5},
                "metrics": {"kv_cache_usage": 0.5},
                "models_loaded": [{"id": "m", "quantization": "q8"}],
                "quality": {"metrics.kv_cache_usage": "estimated",
                            "requests.active": "estimated"}}
        normalize_endpoint_quality(snap)
        self.assertEqual(snap["quality"]["requests.active"], "unavailable")
        # explicit estimated is kept when the value is non-null
        self.assertEqual(snap["quality"]["metrics.kv_cache_usage"], "estimated")
        # ...but a null value is ALWAYS unavailable, even if source said estimated
        self.assertEqual(snap["quality"]["requests.active"], "unavailable")
        self.assertEqual(snap["quality"]["metrics.gpu_memory_used_bytes"], "unavailable")
        self.assertEqual(snap["quality"]["tokens.prompt_per_sec"], "unavailable")
        self.assertEqual(snap["quality"]["models.quantization"], "measured")

    def test_nonfinite_treated_as_null(self):
        snap = {"tokens": {"total_generation": float("nan")}, "requests": {},
                "metrics": {}, "quality": {}}
        normalize_endpoint_quality(snap)
        self.assertEqual(snap["quality"]["tokens.total_generation"], "unavailable")


# ---------------------------------------------------------------------------
# Store tests
# ---------------------------------------------------------------------------

class TestStore(unittest.TestCase):
    def test_roundtrip_bucketing_events_prune(self):
        with TemporaryDirectory() as tmp:
            store = HistoryStore(str(Path(tmp) / "s.db"), enabled=True)
            rows = [("node", "n1", "cpu.usage_pct", 1000 + i, float(i), "measured")
                    for i in range(50)]
            store.record_samples_bulk(rows)
            pts = store.query_history("node", "n1", "cpu.usage_pct", 1000, 1049)
            self.assertEqual(len(pts), 50)
            self.assertEqual(pts[0]["ts"], 1000)
            bucketed = store.query_history("node", "n1", "cpu.usage_pct", 1000, 1049,
                                           max_points=10)
            self.assertLessEqual(len(bucketed), 10)
            self.assertGreater(bucketed[0]["v"], 0)
            store.add_event(1500, "node.offline", "error", "node", "n1", "x")
            store.add_event(1600, "node.online", "info", "node", "n1", "y")
            self.assertEqual(store.count_events_since(1400), 2)
            self.assertEqual(store.count_events_since(1550), 1)
            events = store.list_events(limit=10)
            self.assertEqual(events[-1]["kind"], "node.online")
            self.assertEqual(store.list_events(since_ts=1550)[0]["kind"], "node.online")
            store.prune(1, now_ts=10 ** 9)
            self.assertEqual(store.query_history("node", "n1", "cpu.usage_pct", 0, 10 ** 9), [])
            self.assertEqual(store.count_events_since(0), 0)
            store.close()

    def test_disabled_is_noop(self):
            store = HistoryStore(None, enabled=False)
            store.record_sample("node", "n", "m", 1, 1.0, "measured")
            self.assertEqual(store.query_history("node", "n", "m", 0, 10), [])
            self.assertEqual(store.list_events(), [])
            self.assertEqual(store.count_events_since(0), 0)
            store.prune(1)
            store.close()


# ---------------------------------------------------------------------------
# Main integration tests
# ---------------------------------------------------------------------------

class TestBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        os.environ["FAKE_API_KEY"] = "sk-test-123"
        os.environ["FAKE_TOKEN"] = "tok-123"

        cls.collector = ThreadingHTTPServer(("127.0.0.1", 0), MockCollectorHandler)
        threading.Thread(target=cls.collector.serve_forever, daemon=True).start()
        port = cls.collector.server_address[1]

        config = {
            "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": []},
            "poll": {"interval_s": 1, "timeout_s": 2},
            "history": {"enabled": True, "db_path": str(tmp / "data" / "test.db"),
                        "retention_days": 14},
            "nodes": [{"id": "workstation", "name": "RTX Workstation",
                       "url": "http://127.0.0.1:%d" % port,
                       "token_env": "FAKE_TOKEN", "role": "primary"}],
            "endpoints": [
                {"id": "vllm-main", "name": "vLLM Main", "engine": "auto",
                 "base_url": "http://100.64.0.10:8000", "api_key_env": "FAKE_API_KEY",
                 "node": "workstation"},
                {"id": "ollama-spare", "name": "Ollama Spare", "engine": "auto",
                 "base_url": "http://100.64.0.11:8000"},
            ],
            "_internal": {"note": "stripped by sanitized_config"},
        }
        cls.config_path = tmp / "config.json"
        cls.config_path.write_text(json.dumps(config), encoding="utf-8")
        cls.config = load_config(str(cls.config_path))
        cls.store = HistoryStore(cls.config["history"]["db_path"], enabled=True)
        cls.poller = Poller(cls.config, cls.store, adapter_fetch=fake_adapter_fetch)
        cls.poller.poll_once()
        time.sleep(0.1)
        cls.poller.poll_once()

        cls.server = create_server(cls.config, cls.poller, cls.store,
                                   host="127.0.0.1", port=0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.poller.stop()
        cls.store.close()
        cls.collector.shutdown()
        cls.collector.server_close()
        os.environ.pop("FAKE_API_KEY", None)
        os.environ.pop("FAKE_TOKEN", None)
        cls._tmp.cleanup()

    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.port, path)

    def _fetch(self, path, method="GET"):
        req = urllib.request.Request(self._url(path), method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, body

    # -- poller behaviour ------------------------------------------------------
    def test_delta_estimation(self):
        snap = self.poller.get_state()["endpoints"]["vllm-main"]
        self.assertTrue(snap["reachable"])
        self.assertIsNotNone(snap["tokens"]["generation_per_sec"])
        self.assertEqual(snap["quality"]["tokens.generation_per_sec"], "estimated")
        self.assertIsNotNone(snap["tokens"]["prompt_per_sec"])
        self.assertEqual(snap["quality"]["tokens.prompt_per_sec"], "estimated")
        # measured totals keep their source quality
        self.assertEqual(snap["quality"]["tokens.total_generation"], "measured")

    def test_node_snapshot_normalized(self):
        node = self.poller.get_state()["nodes"]["workstation"]
        self.assertTrue(node["online"])
        self.assertEqual(node["endpoints"], ["vllm-main"])
        self.assertEqual(node["gpus"][0]["name"], "RTX 4090")
        self.assertEqual(node["quality"]["gpus.0.temperature_c"], "measured")
        self.assertEqual(node["quality"]["gpus.0.utilization_pct"], "estimated")
        self.assertEqual(node["quality"]["cpu.usage_pct"], "measured")
        self.assertEqual(node["hostname"], "ws01")
        self.assertIsNotNone(node["latency_ms"])

    def test_endpoint_binding_and_unbound(self):
        state = self.poller.get_state()
        self.assertEqual(state["endpoints"]["vllm-main"]["nodes"], ["workstation"])
        self.assertEqual(state["endpoints"]["ollama-spare"]["nodes"], [])

    # -- server routes ----------------------------------------------------------
    def test_health(self):
        status, data = self._fetch("/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["version"], "0.1.0")
        self.assertIsInstance(data["uptime_s"], (int, float))

    def test_overview(self):
        status, data = self._fetch("/api/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "nominal")
        self.assertEqual(data["summary"]["nodes"], {"total": 1, "online": 1})
        self.assertEqual(data["summary"]["endpoints"], {"total": 2, "healthy": 2})
        self.assertEqual(data["summary"]["models"]["loaded"], 1)
        self.assertEqual(data["summary"]["models"]["available"], 2)
        self.assertEqual(data["summary"]["requests"]["active"], 2)
        self.assertIsNotNone(data["summary"]["tokens"]["generation_per_sec"])
        eps = {e["id"]: e for e in data["endpoints"]}
        self.assertNotIn("models_available", eps["vllm-main"])
        self.assertEqual(eps["vllm-main"]["models_available_count"], 1)
        self.assertIn("requests", eps["vllm-main"])
        self.assertIn("models_loaded", eps["vllm-main"])
        self.assertIsInstance(data["events"], list)

    def test_nodes_routes(self):
        status, data = self._fetch("/api/v1/nodes")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["nodes"]), 1)
        self.assertEqual(data["nodes"][0]["id"], "workstation")
        status, data = self._fetch("/api/v1/nodes/workstation")
        self.assertEqual(status, 200)
        self.assertEqual(data["node"]["id"], "workstation")
        self.assertEqual([e["id"] for e in data["endpoints"]], ["vllm-main"])
        status, _ = self._fetch("/api/v1/nodes/unknown")
        self.assertEqual(status, 404)

    def test_endpoints_routes(self):
        status, data = self._fetch("/api/v1/endpoints")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["endpoints"]), 2)
        self.assertIn("models_available", data["endpoints"][0])
        status, data = self._fetch("/api/v1/endpoints/vllm-main")
        self.assertEqual(status, 200)
        self.assertEqual(data["endpoint"]["id"], "vllm-main")
        self.assertEqual(data["endpoint"]["detected_engine"], "vllm")
        self.assertEqual([m["id"] for m in data["endpoint"]["models_available"]], ["model-b"])
        status, _ = self._fetch("/api/v1/endpoints/unknown")
        self.assertEqual(status, 404)

    def test_models_aggregation(self):
        status, data = self._fetch("/api/v1/models")
        self.assertEqual(status, 200)
        models = {m["id"]: m for m in data["models"]}
        self.assertEqual([m["id"] for m in data["models"]], sorted(models))
        a = models["model-a"]
        self.assertEqual(sorted(l["endpoint_id"] for l in a["loaded"]),
                         ["ollama-spare", "vllm-main"])
        self.assertEqual(a["quantization"], "q4_K_M")
        b = models["model-b"]
        self.assertEqual(sorted(b["available"]), ["ollama-spare", "vllm-main"])
        self.assertEqual(b["loaded"], [])

    def test_history_routes(self):
        status, data = self._fetch(
            "/api/v1/history?target=node:workstation&metric=memory.usage_pct&window=3600")
        self.assertEqual(status, 200)
        self.assertEqual(data["target"], "node:workstation")
        self.assertEqual(data["metric"], "memory.usage_pct")
        self.assertGreater(len(data["points"]), 0)
        self.assertIn("q", data["points"][0])

        status, data = self._fetch(
            "/api/v1/history?target=endpoint:vllm-main&metric=tokens.generation_per_sec")
        self.assertEqual(status, 200)
        self.assertGreater(len(data["points"]), 0)
        self.assertEqual(data["points"][0]["q"], "estimated")

        status, data = self._fetch(
            "/api/v1/history?target=node:workstation&metric=gpus.0.temperature_c")
        self.assertEqual(status, 200)
        self.assertGreater(len(data["points"]), 0)

        for bad in ["target=node:nope&metric=cpu.usage_pct",
                    "target=endpoint:vllm-main&metric=cpu.usage_pct",
                    "target=bogus&metric=cpu.usage_pct",
                    "target=node:workstation&metric=window=abc"]:
            status, _ = self._fetch("/api/v1/history?" + bad)
            self.assertEqual(status, 400, bad)

    def test_events_route(self):
        status, data = self._fetch("/api/v1/events?limit=50")
        self.assertEqual(status, 200)
        self.assertIsInstance(data["events"], list)

    def test_config_route_sanitized(self):
        status, data = self._fetch("/api/v1/config")
        self.assertEqual(status, 200)
        raw = json.dumps(data)
        self.assertNotIn("sk-test-123", raw)
        self.assertNotIn("tok-123", raw)
        self.assertNotIn("_internal", raw)
        self.assertNotIn("_config_path", raw)
        self.assertEqual(data["config"]["endpoints"][0]["api_key_env"], "FAKE_API_KEY")
        self.assertEqual(data["config"]["nodes"][0]["token_env"], "FAKE_TOKEN")

    def test_post_is_read_only_405(self):
        status, data = self._fetch("/api/v1/overview", method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(data, {"error": "read-only"})

    def test_unknown_api_404(self):
        status, data = self._fetch("/api/v1/bogus")
        self.assertEqual(status, 404)
        self.assertEqual(data, {"error": "not found"})

    def test_static_missing_web_ui(self):
        # web/ now exists at the repo root (the default web_dir), so serve
        # from a nonexistent directory to exercise the "not installed" path.
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-web"
            srv = create_server(self.config, self.poller, self.store,
                                web_dir=missing, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request("http://127.0.0.1:%d/" % port)
                with urllib.request.urlopen(req, timeout=10) as r:
                    status, body = r.status, r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                status, body = e.code, e.read().decode("utf-8")
            finally:
                srv.shutdown()
                srv.server_close()
        self.assertEqual(status, 404)
        self.assertEqual(body, "web UI not installed")

    def test_favicon_204(self):
        req = urllib.request.Request(self._url("/favicon.ico"))
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 204)
            self.assertEqual(r.read(), b"")

    def test_sse_stream(self):
        req = urllib.request.Request(self._url("/api/v1/stream"))
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.headers.get("Content-Type"), "text/event-stream")
            line1 = r.readline().decode("utf-8").strip()
            line2 = r.readline().decode("utf-8").strip()
        self.assertEqual(line1, "event: state")
        self.assertTrue(line2.startswith("data: "))
        payload = json.loads(line2[len("data: "):])
        self.assertIn("summary", payload)
        self.assertIn("nodes", payload)

    # -- transitions --------------------------------------------------------------
    def test_offline_transition_events_and_recovery(self):
        try:
            MockCollectorHandler.state["fail"] = True
            FAKE_STATE["fail_ids"].add("vllm-main")
            self.poller.poll_once()
            overview = build_overview(self.poller.get_state(), self.store)
            self.assertEqual(overview["status"], "degraded")
            events = self.poller.get_state()["events"]
            offs = [e for e in events if e["kind"] == "node.offline"]
            unreach = [e for e in events if e["kind"] == "endpoint.unreachable"]
            self.assertEqual(len(offs), 1)
            self.assertEqual(len(unreach), 1)
            self.assertIn("RTX Workstation", offs[0]["message"])
            self.assertEqual(offs[0]["severity"], "error")
            self.assertEqual(unreach[0]["target_id"], "vllm-main")

            # Repeated failing poll: no duplicate events.
            self.poller.poll_once()
            events = self.poller.get_state()["events"]
            self.assertEqual(len([e for e in events if e["kind"] == "node.offline"]), 1)
            self.assertEqual(
                len([e for e in events if e["kind"] == "endpoint.unreachable"]), 1)

            # Recovery.
            MockCollectorHandler.state["fail"] = False
            FAKE_STATE["fail_ids"].clear()
            self.poller.poll_once()
            kinds = [e["kind"] for e in self.poller.get_state()["events"]]
            self.assertIn("node.online", kinds)
            self.assertIn("endpoint.online", kinds)
            overview = build_overview(self.poller.get_state(), self.store)
            self.assertEqual(overview["status"], "nominal")
            # transitions were persisted to the history store too
            stored = self.store.list_events(limit=500)
            self.assertTrue(any(e["kind"] == "node.offline" for e in stored))
            self.assertTrue(any(e["kind"] == "endpoint.unreachable" for e in stored))
            self.assertTrue(any(e["kind"] == "node.online" for e in stored))
        finally:
            MockCollectorHandler.state["fail"] = False
            FAKE_STATE["fail_ids"].clear()
            self.poller.poll_once()

    def test_outage_when_all_targets_down(self):
        MockCollectorHandler.state["fail"] = True
        FAKE_STATE["fail_ids"].update({"vllm-main", "ollama-spare"})
        try:
            self.poller.poll_once()
            overview = build_overview(self.poller.get_state(), self.store)
            self.assertEqual(overview["status"], "outage")
        finally:
            MockCollectorHandler.state["fail"] = False
            FAKE_STATE["fail_ids"].clear()
            self.poller.poll_once()

    def test_store_events_shape(self):
        events = self.store.list_events(limit=500)
        for e in events:
            self.assertEqual(
                set(e.keys()),
                {"ts", "kind", "severity", "target_type", "target_id", "message"})

    def test_history_samples_recorded(self):
        pts = self.store.query_history("node", "workstation", "gpus.0.temperature_c",
                                       0, int(time.time()) + 10)
        self.assertGreater(len(pts), 0)
        self.assertEqual(pts[0]["q"], "measured")


# ---------------------------------------------------------------------------
# allowed_cidrs enforcement
# ---------------------------------------------------------------------------

class TestAllowedCidrs(unittest.TestCase):
    def setUp(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"

    def tearDown(self):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def test_cidr_filter_forbidden_then_empty_allows(self):
        with TemporaryDirectory() as tmp:
            config = {
                "server": {"host": "127.0.0.1", "port": 8787,
                           "allowed_cidrs": ["100.64.0.0/10"]},
                "poll": {"interval_s": 1, "timeout_s": 2},
                "history": {"enabled": False},
                "nodes": [],
                "endpoints": [],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(config))
            config = load_config(str(p))
            store = HistoryStore(config["history"]["db_path"], enabled=False)
            poller = Poller(config, store, adapter_fetch=fake_adapter_fetch)
            server = create_server(config, poller, store, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request("http://127.0.0.1:%d/api/v1/health" % port)
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        status, body = r.status, r.read().decode()
                except urllib.error.HTTPError as e:
                    status, body = e.code, e.read().decode()
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body), {"error": "forbidden"})
            finally:
                server.shutdown()
                server.server_close()
                store.close()


# ---------------------------------------------------------------------------
# Auto-discovery (probe_local / apply_auto_discovery / load_config wiring)
# ---------------------------------------------------------------------------

DISCOVERY_FAKE = {
    "nodes": [{"id": "local", "name": "Local node", "url": "http://127.0.0.1:8788",
               "token_env": "", "role": "local"}],
    "endpoints": [{"id": "ollama-local", "name": "Ollama (local)", "engine": "ollama",
                   "base_url": "http://127.0.0.1:11434", "api_key_env": "",
                   "nodes": ["local"]}],
}


class DiscoveryStubHandler(BaseHTTPRequestHandler):
    """Serves one collector snapshot for the probe_local test."""

    def do_GET(self):
        if self.path != "/v1/snapshot":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(MOCK_SNAPSHOT).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class TestAutoDiscovery(unittest.TestCase):
    """All tests here pop INFRAMGT_NO_DISCOVERY and restore prior state."""

    def setUp(self):
        self._prior = os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def tearDown(self):
        if self._prior is not None:
            os.environ["INFRAMGT_NO_DISCOVERY"] = self._prior

    def _restore_probe_local(self, test):
        test.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)

    # -- apply_auto_discovery --------------------------------------------------
    def test_apply_adds_nodes_and_endpoints_when_empty(self):
        cfg = {"server": {"auto_discover": True}, "nodes": [], "endpoints": []}
        counts = config_mod.apply_auto_discovery(cfg, DISCOVERY_FAKE)
        self.assertEqual(counts, {"nodes": 1, "endpoints": 1})
        self.assertEqual(cfg["nodes"], [{"id": "local", "name": "Local node",
                                         "url": "http://127.0.0.1:8788",
                                         "token_env": "", "role": "local"}])
        self.assertEqual(cfg["endpoints"], [{"id": "ollama-local",
                                             "name": "Ollama (local)",
                                             "engine": "ollama",
                                             "base_url": "http://127.0.0.1:11434",
                                             "api_key_env": "", "nodes": ["local"]}])

    def test_apply_skips_when_existing_entries_present(self):
        cfg = {"server": {"auto_discover": True},
               "nodes": [{"id": "mine", "url": "http://10.0.0.1:8788"}],
               "endpoints": []}
        counts = config_mod.apply_auto_discovery(cfg, DISCOVERY_FAKE)
        self.assertEqual(counts, {"nodes": 0, "endpoints": 0})
        self.assertEqual([n["id"] for n in cfg["nodes"]], ["mine"])
        self.assertEqual(cfg["endpoints"], [])

    def test_apply_skips_when_auto_discover_false(self):
        cfg = {"server": {"auto_discover": False}, "nodes": [], "endpoints": []}
        counts = config_mod.apply_auto_discovery(cfg, DISCOVERY_FAKE)
        self.assertEqual(counts, {"nodes": 0, "endpoints": 0})
        self.assertEqual(cfg["nodes"], [])
        self.assertEqual(cfg["endpoints"], [])

    def test_apply_dedupes_by_id_and_url(self):
        cfg = {"server": {"auto_discover": True}, "nodes": [], "endpoints": []}
        dup = {
            "nodes": [{"id": "local", "url": "http://127.0.0.1:8788"},          # same id
                      {"id": "other", "url": "http://127.0.0.1:8788"}],          # same url
            "endpoints": [{"id": "ollama-local", "base_url": "http://127.0.0.1:11434"},
                          {"id": "vllm-local", "base_url": "http://127.0.0.1:8000"},
                          {"id": "vllm-local", "base_url": "http://127.0.0.1:9999"},  # same id
                          {"id": "dup-url", "base_url": "http://127.0.0.1:8000"}],    # same url
        }
        counts = config_mod.apply_auto_discovery(cfg, dup)
        # "other" duplicates the url of the just-added "local" node; the third
        # endpoint duplicates vllm-local's id and the fourth duplicates its url.
        self.assertEqual(counts, {"nodes": 1, "endpoints": 2})
        self.assertEqual([n["id"] for n in cfg["nodes"]], ["local"])
        self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local", "vllm-local"])

    def test_apply_does_not_touch_other_sections(self):
        cfg = {"server": {"auto_discover": True, "host": "127.0.0.1", "port": 8787},
               "poll": {"interval_s": 10, "timeout_s": 4},
               "nodes": [], "endpoints": [], "_config_path": "/x/c.json"}
        snapshot = {"server": dict(cfg["server"]), "poll": dict(cfg["poll"]),
                    "_config_path": cfg["_config_path"]}
        config_mod.apply_auto_discovery(cfg, DISCOVERY_FAKE)
        self.assertEqual(cfg["server"], snapshot["server"])
        self.assertEqual(cfg["poll"], snapshot["poll"])
        self.assertEqual(cfg["_config_path"], snapshot["_config_path"])

    # -- probe_local ------------------------------------------------------------
    def test_probe_local_finds_stub_collector(self):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", 8788), DiscoveryStubHandler)
        except OSError:
            self.skipTest("port 8788 already in use")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            found = config_mod.probe_local(http_timeout=1.0, ports=[8788])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(found["nodes"], [{"id": "local", "name": "Local node",
                                           "url": "http://127.0.0.1:8788",
                                           "token_env": "", "role": "local"}])
        self.assertEqual(found["endpoints"], [])
        # The default port set must never crash, even with nothing listening.
        config_mod.probe_local(http_timeout=0.2)

    def test_probe_local_ports_none_uses_defaults(self):
        # ports=None must fall back to DEFAULT_PROBE_PORTS without raising.
        found = config_mod.probe_local(http_timeout=0.2, ports=None)
        self.assertIn("nodes", found)
        self.assertIn("endpoints", found)

    def test_probe_local_renames_duplicate_ids(self):
        def fake_probe_one(port, timeout):
            return (None, {"id": "openai-local", "name": "OpenAI-compatible (local)",
                           "engine": "auto", "base_url": "http://127.0.0.1:%d" % port,
                           "api_key_env": ""})
        self.addCleanup(setattr, config_mod, "_probe_one", config_mod._probe_one)
        config_mod._probe_one = fake_probe_one
        found = config_mod.probe_local(http_timeout=0.1, ports=[8000, 8001])
        self.assertEqual([e["id"] for e in found["endpoints"]],
                         ["openai-local", "openai-local-8001"])
        # First occurrence keeps its name; the rename mentions the port.
        self.assertEqual(found["endpoints"][0]["name"], "OpenAI-compatible (local)")
        self.assertEqual(found["endpoints"][1]["name"],
                         "OpenAI-compatible (local) (port 8001)")

    def test_probe_local_binds_endpoint_to_local_node(self):
        # Collector detection without a real socket: _probe_one is patched, so
        # this runs even when port 8788 is busy. The skipped stub-collector
        # test above is then just a smoke test.
        def fake_probe_one(port, timeout):
            if port == 8788:
                return ({"id": "local", "name": "Local node",
                         "url": "http://127.0.0.1:8788",
                         "token_env": "", "role": "local"}, None)
            if port == 11434:
                return (None, {"id": "ollama-local", "name": "Ollama (local)",
                               "engine": "ollama",
                               "base_url": "http://127.0.0.1:11434",
                               "api_key_env": ""})
            return (None, None)

        self.addCleanup(setattr, config_mod, "_probe_one", config_mod._probe_one)
        config_mod._probe_one = fake_probe_one
        found = config_mod.probe_local(http_timeout=0.1, ports=[8788, 11434])
        self.assertEqual([n["id"] for n in found["nodes"]], ["local"])
        self.assertEqual(len(found["endpoints"]), 1)
        self.assertEqual(found["endpoints"][0]["id"], "ollama-local")
        # The endpoint is bound to the node discovered from the collector.
        self.assertEqual(found["endpoints"][0]["nodes"], ["local"])

    # -- load_config wiring -------------------------------------------------------
    def test_load_config_uses_probe_local_when_env_unset(self):
        fake = {"nodes": [], "endpoints": [{"id": "ollama-local",
                                            "base_url": "http://127.0.0.1:11434",
                                            "engine": "ollama", "nodes": []}]}
        calls = []

        def fake_probe(http_timeout=0.4, ports=None):
            calls.append((http_timeout, ports))
            return json.loads(json.dumps(fake))

        self._restore_probe_local(self)
        config_mod.probe_local = fake_probe
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            cfg = load_config(str(p))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], (0.4, None))
        self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])
        self.assertEqual(cfg["nodes"], [])

    def test_load_config_writes_discovery_to_new_file(self):
        self._restore_probe_local(self)
        config_mod.probe_local = lambda http_timeout=0.4, ports=None: json.loads(
            json.dumps(DISCOVERY_FAKE))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "new" / "c.json"
            cfg = load_config(str(p))
            self.assertTrue(p.exists())
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual([n["id"] for n in written["nodes"]], ["local"])
            self.assertEqual([e["id"] for e in written["endpoints"]], ["ollama-local"])
            self.assertNotIn("_config_path", written)
            self.assertEqual(written["server"]["port"], 8787)
            # In-memory dict and file agree on the discovered entries.
            self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])

    def test_load_config_does_not_rewrite_existing_file(self):
        self._restore_probe_local(self)
        config_mod.probe_local = lambda http_timeout=0.4, ports=None: json.loads(
            json.dumps(DISCOVERY_FAKE))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            original = "{}"
            p.write_text(original, encoding="utf-8")
            before = p.stat().st_mtime_ns
            cfg = load_config(str(p))
            self.assertEqual(p.read_text(encoding="utf-8"), original)
            self.assertEqual(p.stat().st_mtime_ns, before)
            # Discovery still applies in memory; the file is left alone.
            self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])

    def test_load_config_skips_probe_when_env_set(self):
        calls = []

        def fake_probe(http_timeout=0.4, ports=None):
            calls.append((http_timeout, ports))
            return json.loads(json.dumps(DISCOVERY_FAKE))

        self._restore_probe_local(self)
        config_mod.probe_local = fake_probe
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        try:
            with TemporaryDirectory() as tmp:
                p = Path(tmp) / "c.json"
                cfg = load_config(str(p))
        finally:
            os.environ.pop("INFRAMGT_NO_DISCOVERY", None)
        self.assertEqual(calls, [])
        self.assertEqual(cfg["nodes"], [])
        self.assertEqual(cfg["endpoints"], [])


# ---------------------------------------------------------------------------
# Token auth (server.auth_token_env)
# ---------------------------------------------------------------------------

class TestTokenAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        os.environ["TEST_AUTH_TOKEN"] = "s3cret"

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)
        os.environ.pop("TEST_AUTH_TOKEN", None)

    def _make_server(self, auth_token_env=""):
        with TemporaryDirectory() as tmp:
            config = {
                "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": [],
                           "auth_token_env": auth_token_env},
                "poll": {"interval_s": 1, "timeout_s": 2},
                "history": {"enabled": False},
                "nodes": [],
                "endpoints": [],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(config))
            config = load_config(str(p))
            store = HistoryStore(config["history"]["db_path"], enabled=False)
            poller = Poller(config, store, adapter_fetch=fake_adapter_fetch)
            server = create_server(config, poller, store, host="127.0.0.1", port=0)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.addCleanup(store.close)
            return port

    def _fetch(self, port, path, headers=None):
        kwargs = {"headers": headers} if headers else {}
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), **kwargs)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8")
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, body

    def test_token_required_returns_401_without_header(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/overview")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_token_bearer_header_allows(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/overview",
                                   headers={"Authorization": "Bearer s3cret"})
        self.assertEqual(status, 200)
        self.assertIn("nodes", body)

    def test_token_query_param_allows(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/overview?token=s3cret")
        self.assertEqual(status, 200)
        self.assertIn("nodes", body)

    def test_health_stays_open(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_empty_auth_token_env_allows_all(self):
        port = self._make_server(auth_token_env="")
        status, body = self._fetch(port, "/api/v1/overview")
        self.assertEqual(status, 200)
        self.assertIn("nodes", body)

    def test_wrong_token_returns_401(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/overview",
                                   headers={"Authorization": "Bearer wrong"})
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_stream_requires_token_returns_401(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/stream")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_stream_allows_bearer_header(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        req = urllib.request.Request(
            "http://127.0.0.1:%d/api/v1/stream" % port,
            headers={"Authorization": "Bearer s3cret"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(resp.headers.get("Content-Type", "").startswith("text/event-stream"))
            chunk = resp.read(128)
        self.assertIn(b"event: state", chunk)

    def test_stream_allows_query_token(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        url = "http://127.0.0.1:%d/api/v1/stream?token=s3cret" % port
        with urllib.request.urlopen(url, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(resp.headers.get("Content-Type", "").startswith("text/event-stream"))
            chunk = resp.read(128)
        self.assertIn(b"event: state", chunk)


# ---------------------------------------------------------------------------
# CLI flags (--init / --tailscale / --check)
# ---------------------------------------------------------------------------

class TestCliFlags(unittest.TestCase):
    """Unit tests for inframgt.__main__ flags. No HTTP server is started.

    INFRAMGT_NO_DISCOVERY is unset for --init (so probe_local runs and can
    be monkeypatched) and set for --tailscale/--check (so load_config does
    not probe the machine)."""

    def setUp(self):
        self._prior = os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def tearDown(self):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)
        if self._prior is not None:
            os.environ["INFRAMGT_NO_DISCOVERY"] = self._prior

    def _write_empty_config(self, tmp):
        """Minimal valid config file (no nodes, no endpoints)."""
        p = Path(tmp) / "c.json"
        cfg = {
            "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": []},
            "poll": {"interval_s": 10, "timeout_s": 4},
            "history": {"enabled": False, "db_path": str(Path(tmp) / "h.db")},
            "nodes": [],
            "endpoints": [],
        }
        p.write_text(json.dumps(cfg))
        return str(p)

    # -- init -----------------------------------------------------------------
    def test_init_writes_fake_node_and_endpoint(self):
        fake = {"nodes": [{"id": "local", "name": "Local node",
                           "url": "http://127.0.0.1:8788", "token_env": "",
                           "role": "local"}],
                "endpoints": [{"id": "ollama-local", "name": "Ollama (local)",
                               "engine": "ollama", "base_url": "http://127.0.0.1:11434",
                               "api_key_env": "", "nodes": ["local"]}]}
        self.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)
        config_mod.probe_local = lambda http_timeout=0.4, ports=None: json.loads(json.dumps(fake))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "starter.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--config", str(p)])
            self.assertEqual(rc, 0)
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual([n["id"] for n in written["nodes"]], ["local"])
            self.assertEqual([e["id"] for e in written["endpoints"]], ["ollama-local"])
            self.assertIn("wrote starter config", out.getvalue())

    def test_init_existing_file_prints_already_exists(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "starter.json"
            p.write_text("{}")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--config", str(p)])
            self.assertEqual(rc, 0)
            self.assertIn("config already exists at", out.getvalue())
            self.assertEqual(p.read_text(encoding="utf-8"), "{}")

    # -- tailscale -------------------------------------------------------------
    def test_init_tailscale_sets_host(self):
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        self.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)
        config_mod.tailscale_ip = lambda: "100.64.0.10"
        config_mod.probe_local = lambda http_timeout=0.4, ports=None: {"nodes": [],
                                                                      "endpoints": []}
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "ts.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--tailscale", "--config", str(p)])
            self.assertEqual(rc, 0)
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(written["server"]["host"], "100.64.0.10")

    def test_init_tailscale_missing_returns_1_and_writes_nothing(self):
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.tailscale_ip = lambda: None
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "ts.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--tailscale", "--config", str(p)])
            self.assertEqual(rc, 1)
            self.assertFalse(p.exists())
            self.assertIn("Tailscale not detected", out.getvalue())

    def test_tailscale_missing_exits(self):
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.tailscale_ip = lambda: None
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                inframgt_main.main(["--tailscale", "--config", path])
            self.assertEqual(cm.exception.code, 1)
            self.assertIn("Tailscale not detected", out.getvalue())

    # -- check ------------------------------------------------------------------
    def test_check_empty_config_no_server(self):
        created = []
        self.addCleanup(setattr, server_mod, "create_server", server_mod.create_server)
        def fail(*a, **kw):
            created.append(a)
            raise AssertionError("create_server must not be called for --check")
        server_mod.create_server = fail
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--check", "--config", path])
            text = out.getvalue()
        self.assertEqual(created, [])
        self.assertEqual(rc, 0)
        self.assertIn("config OK", text)
        self.assertIn("nodes: 0/0 online", text)
        self.assertIn("endpoints: 0/0 healthy", text)
        self.assertIn("errors: none", text)


# ---------------------------------------------------------------------------
# config._tailscale_bin (cross-platform tailscale CLI discovery)
# ---------------------------------------------------------------------------

class TestTailscaleBin(unittest.TestCase):
    def test_which_result_wins(self):
        with unittest.mock.patch.object(config_mod.shutil, "which",
                                        return_value="C:/ts/tailscale.exe"):
            self.assertEqual(config_mod._tailscale_bin(), "C:/ts/tailscale.exe")

    def test_none_when_nothing_found(self):
        with unittest.mock.patch.object(config_mod.shutil, "which", return_value=None), \
                unittest.mock.patch.object(config_mod.os.path, "isfile", return_value=False):
            self.assertIsNone(config_mod._tailscale_bin())

    def test_candidate_found_when_which_fails(self):
        with unittest.mock.patch.object(config_mod.shutil, "which", return_value=None), \
                unittest.mock.patch.object(config_mod.os.path, "isfile", return_value=True):
            result = config_mod._tailscale_bin()
        self.assertIsNotNone(result)
        self.assertIn("tailscale", result.lower())


if __name__ == "__main__":
    unittest.main()
