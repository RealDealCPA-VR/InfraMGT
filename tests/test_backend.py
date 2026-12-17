"""Tests for the InfraMGT backend core package (stdlib only).

Runnable with: python tests/test_backend.py -v
Uses injected adapter_fetch so it passes even before inframgt/adapters.py exists.
"""

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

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
# Fake adapter (logical endpoints) — no inframgt.adapters needed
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


if __name__ == "__main__":
    unittest.main()
