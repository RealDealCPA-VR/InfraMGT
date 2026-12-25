"""Tests for the InfraMGT backend core package (stdlib only).

Runnable with: python tests/test_backend.py -v
"""

import contextlib
import http.client
import io
import json
import logging
import os
import socket
import sqlite3
import subprocess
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
from inframgt import poller as poller_mod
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
    "collected_at": "2026-01-01T00:00:00Z",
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
# Fake adapter (logical endpoints)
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


def _http_fetch(url, method="GET", headers=None):
    """Fetch helper that always closes HTTPError sockets (0 ResourceWarnings)."""
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read().decode("utf-8")
            try:
                return r.status, r.headers, json.loads(body)
            except ValueError:
                return r.status, r.headers, body
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8")
            try:
                return e.code, e.headers, json.loads(body)
            except ValueError:
                return e.code, e.headers, body
        finally:
            e.close()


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

    def test_endpoint_node_null_preserves_nodes_and_deduplicates(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "nodes": [{"id": "n1", "url": "http://127.0.0.1:1"},
                          {"id": "n2", "url": "http://127.0.0.1:2"}],
                "endpoints": [
                    {"id": "e1", "base_url": "http://127.0.0.1:8000",
                     "node": None, "nodes": ["n1", "", "n1", "n2"]},
                    {"id": "e2", "base_url": "http://127.0.0.1:8001",
                     "node": "n1", "nodes": ["n1", "n2", ""]},
                ],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            self.assertEqual(loaded["endpoints"][0]["nodes"], ["n1", "n2"])
            self.assertEqual(loaded["endpoints"][1]["nodes"], ["n1", "n2"])

    def test_endpoint_engine_normalized_to_canonical_or_auto(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "endpoints": [
                    {"id": "e1", "base_url": "http://127.0.0.1:8000", "engine": "vLLM"},
                    {"id": "e2", "base_url": "http://127.0.0.1:8001", "engine": "bogus-engine"},
                    {"id": "e3", "base_url": "http://127.0.0.1:8002", "engine": None},
                ],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            self.assertEqual(loaded["endpoints"][0]["engine"], "vllm")
            self.assertEqual(loaded["endpoints"][1]["engine"], "auto")
            self.assertEqual(loaded["endpoints"][2]["engine"], "auto")

    def test_nan_and_infinity_rejected(self):
        for raw_json in (
            '{"poll": {"interval_s": NaN}}',
            '{"poll": {"timeout_s": Infinity}}',
            '{"history": {"retention_days": Infinity}}',
            '{"history": {"retention_days": NaN}}',
            '{"poll": {"interval_s": 0.05}}',
        ):
            with TemporaryDirectory() as tmp:
                p = Path(tmp) / "c.json"
                p.write_text(raw_json)
                with self.assertRaises(ValueError, msg=raw_json):
                    load_config(str(p))

    def test_url_scheme_validation(self):
        for bad_url in ("file:///etc/passwd", "ftp://10.0.0.1/x", "http://", "not-a-url"):
            with TemporaryDirectory() as tmp:
                p = Path(tmp) / "c.json"
                p.write_text(json.dumps({"nodes": [{"id": "n1", "url": bad_url}]}))
                with self.assertRaises(ValueError, msg=bad_url):
                    load_config(str(p))
                p.write_text(json.dumps({"endpoints": [{"id": "e1", "base_url": bad_url}]}))
                with self.assertRaises(ValueError, msg=bad_url):
                    load_config(str(p))

    def test_non_string_token_env_api_key_env_and_bad_db_path_rejected(self):
        bad_configs = [
            {"nodes": [{"id": "n1", "url": "http://127.0.0.1:1", "token_env": 123}]},
            {"nodes": [{"id": "n1", "url": "http://127.0.0.1:1", "token_env": ["ENV"]}]},
            {"nodes": [{"id": "n1", "url": "http://127.0.0.1:1", "role": True}]},
            {"endpoints": [{"id": "e1", "base_url": "http://127.0.0.1:2", "api_key_env": 456}]},
            {"history": {"db_path": None}},
            {"history": {"db_path": ""}},
            {"history": {"db_path": 123}},
            {"server": {"port": 70000}},
            {"server": {"port": True}},
            {"server": {"allowed_cidrs": ["not-a-cidr"]}},
            {"nodes": [{"id": "n1", "url": "http://127.0.0.1:1"},
                       {"id": "n1", "url": "http://127.0.0.1:2"}]},
        ]
        for cfg in bad_configs:
            with TemporaryDirectory() as tmp:
                p = Path(tmp) / "c.json"
                p.write_text(json.dumps(cfg))
                with self.assertRaises(ValueError, msg=repr(cfg)):
                    load_config(str(p))

    def test_sanitized_strips_internal_secret_keys_and_scrubs_urls(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "server": {"auth_token": "secret1", "access_token": "secret2"},
                "nodes": [{"id": "n1", "url": "http://user:nodepass99@127.0.0.1:1/x?token=tokabc99",
                           "token_env": "T", "_internal": "x"}],
                "endpoints": [{"id": "e1",
                               "base_url": "http://admin:eppass99@127.0.0.1:2/v1?api_key=sk999",
                               "api_key_env": "K",
                               "api_key": "sk-literal-should-not-exist",
                               "x_api_key": "secret3"}],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            san = sanitized_config(loaded)
            dumped = json.dumps(san)
            self.assertNotIn("_config_path", san)
            self.assertNotIn("_internal", san["nodes"][0])
            self.assertNotIn("api_key", san["endpoints"][0])
            for leaked in ("sk-literal-should-not-exist", "secret1", "secret2", "secret3",
                           "nodepass99", "eppass99", "sk999", "tokabc99"):
                self.assertNotIn(leaked, dumped)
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

    def test_history_enabled_must_be_boolean(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps({"history": {"enabled": "false"}}))
            with self.assertRaises(ValueError):
                load_config(str(p))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps({"history": {"enabled": None}}))
            with self.assertRaises(ValueError):
                load_config(str(p))

    def test_null_optional_fields_normalize(self):
        with TemporaryDirectory() as tmp:
            cfg = {
                "nodes": [{"id": "n1", "url": "http://127.0.0.1:1",
                           "name": None, "role": None, "token_env": None}],
                "endpoints": [{"id": "e1", "base_url": "http://127.0.0.1:2",
                               "name": None, "api_key_env": None}],
            }
            p = Path(tmp) / "c.json"
            p.write_text(json.dumps(cfg))
            loaded = load_config(str(p))
            self.assertEqual(loaded["nodes"][0]["name"], "n1")
            self.assertEqual(loaded["nodes"][0]["role"], "")
            self.assertEqual(loaded["nodes"][0]["token_env"], "")
            self.assertEqual(loaded["endpoints"][0]["name"], "e1")
            self.assertEqual(loaded["endpoints"][0]["api_key_env"], "")


class TestModelsQuality(unittest.TestCase):
    def test_normalize_endpoint_quality_rules(self):
        snap = {"requests": {"active": None}, "tokens": {"total_generation": 5},
                "metrics": {"kv_cache_usage": 0.5},
                "models_loaded": [{"id": "m", "quantization": "q8"}],
                "quality": {"metrics.kv_cache_usage": "estimated",
                            "requests.active": "estimated"}}
        normalize_endpoint_quality(snap)
        self.assertEqual(snap["quality"]["requests.active"], "unavailable")
        self.assertEqual(snap["quality"]["metrics.kv_cache_usage"], "estimated")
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
            db = str(Path(tmp) / "s.db")
            store = HistoryStore(db, enabled=True)
            # Verify schema version and idx_samples_ts index.
            with contextlib.closing(sqlite3.connect(db)) as check_conn:
                ver = check_conn.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(ver, 1)
                idx = [r[0] for r in check_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'").fetchall()]
                self.assertIn("idx_samples_ts", idx)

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

    def test_sql_bucketing_quality_rollup_boundary_and_null_guards(self):
        with TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "q.db")
            store = HistoryStore(db, enabled=True)
            # Non-finite values in record_samples_bulk are silently skipped.
            store.record_samples_bulk([
                ("node", "n1", "m", 1000, float("nan"), "measured"),
                ("node", "n1", "m", 1001, float("inf"), "measured"),
                ("node", "n1", "m", 1002, None, "unavailable"),
                ("node", "n1", "m", 1003, True, "measured"),
                ("node", "n1", "m", 1000, 10.0, "measured"),
                ("node", "n1", "m", 1001, 20.0, "estimated"),
                ("node", "n1", "m", 1005, 30.0, "measured"),
                ("node", "n1", "m", 1006, 50.0, "measured"),
            ])
            # Inject a pre-existing NULL value row directly to verify NULL resilience.
            with contextlib.closing(sqlite3.connect(db)) as raw:
                raw.execute(
                    "INSERT INTO samples VALUES ('node', 'n1', 'm', 1002, NULL, 'unavailable')")
                raw.commit()

            pts = store.query_history("node", "n1", "m", 1000, 1010, bucket_s=5)
            self.assertEqual(len(pts), 2)
            self.assertEqual(pts[0]["ts"], 1000)
            self.assertAlmostEqual(pts[0]["v"], 15.0, places=6)
            self.assertEqual(pts[0]["q"], "estimated")  # estimated overrides measured
            self.assertEqual(pts[1]["ts"], 1005)
            self.assertAlmostEqual(pts[1]["v"], 40.0, places=6)
            self.assertEqual(pts[1]["q"], "measured")

            # Unaligned [1001, 1050] with max_points=10 must never return 11 points.
            store.record_samples_bulk([
                ("node", "n2", "m", 1001 + i, float(i), "measured") for i in range(50)
            ])
            capped = store.query_history("node", "n2", "m", 1001, 1050, max_points=10)
            self.assertLessEqual(len(capped), 10)

            # Invalid bucket_s <= 0 raises ValueError (never ZeroDivisionError).
            with self.assertRaises(ValueError):
                store.query_history("node", "n1", "m", 1000, 1010, bucket_s=0)
            with self.assertRaises(ValueError):
                store.query_history("node", "n1", "m", 1000, 1010, bucket_s=-5)
            store.close()

    def test_close_is_idempotent_and_post_close_calls_do_not_crash(self):
        with TemporaryDirectory() as tmp:
            store = HistoryStore(str(Path(tmp) / "c.db"), enabled=True)
            store.record_sample("node", "n1", "cpu.usage_pct", 1000, 5.0, "measured")
            store.close()
            self.assertFalse(store.enabled)
            # Double close + every operation post-close must be a safe no-op.
            store.close()
            store.record_sample("node", "n1", "cpu.usage_pct", 1001, 6.0, "measured")
            store.add_event(1001, "node.offline", "error", "node", "n1", "down")
            self.assertEqual(store.query_history("node", "n1", "cpu.usage_pct", 0, 2000), [])
            self.assertEqual(store.list_events(), [])
            self.assertEqual(store.count_events_since(0), 0)
            self.assertEqual(store.prune(1), (0, 0))

    def test_disabled_is_noop(self):
        store = HistoryStore(None, enabled=False)
        store.record_sample("node", "n", "m", 1, 1.0, "measured")
        self.assertEqual(store.query_history("node", "n", "m", 0, 10), [])
        self.assertEqual(store.list_events(), [])
        self.assertEqual(store.count_events_since(0), 0)
        store.prune(1)
        store.close()


# ---------------------------------------------------------------------------
# Poller resilience tests
# ---------------------------------------------------------------------------

class TestPollerResilience(unittest.TestCase):
    def setUp(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"

    def tearDown(self):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def _base_cfg(self, nodes=None, endpoints=None):
        return {
            "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": []},
            "poll": {"interval_s": 1, "timeout_s": 2},
            "history": {"enabled": False, "db_path": None, "retention_days": 14},
            "nodes": nodes or [],
            "endpoints": endpoints or [],
        }

    def test_non_utf8_collector_and_malformed_payload(self):
        mode = {"kind": "non_utf8"}

        class WeirdCollector(BaseHTTPRequestHandler):
            def do_GET(self):
                if mode["kind"] == "non_utf8":
                    body = b"\xff\xfe\x00notjson"
                else:
                    body = json.dumps({
                        "schema": "inframgt.collector.v1",
                        "node_id": "n1",
                        "gpus": 123,
                        "disks": "bad",
                        "notes": "single-note-string",
                    }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), WeirdCollector)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]

        cfg = self._base_cfg(nodes=[{"id": "n1", "name": "N1",
                                     "url": "http://127.0.0.1:%d" % port,
                                     "token_env": "", "role": ""}])
        poller = Poller(cfg, HistoryStore(None, enabled=False))
        self.addCleanup(poller.stop)

        state = poller.poll_once()
        self.assertFalse(state["nodes"]["n1"]["online"])
        self.assertEqual(state["nodes"]["n1"]["error"], "invalid JSON")

        mode["kind"] = "malformed"
        state = poller.poll_once()
        self.assertTrue(state["nodes"]["n1"]["online"])
        self.assertEqual(state["nodes"]["n1"]["gpus"], [])
        self.assertEqual(state["nodes"]["n1"]["disks"], [])
        self.assertEqual(state["nodes"]["n1"]["notes"], ["single-note-string"])

    def test_sqlite_failure_does_not_abort_poll_or_freeze_sse(self):
        class FailingStore:
            enabled = True

            def add_event(self, *a, **kw):
                raise sqlite3.OperationalError("database is locked")

            def record_samples_bulk(self, *a, **kw):
                raise sqlite3.OperationalError("database is locked")

            def count_events_since(self, *a, **kw):
                raise sqlite3.OperationalError("database is locked")

            def list_events(self, *a, **kw):
                return []

            def prune(self, *a, **kw):
                raise sqlite3.OperationalError("database is locked")

        cfg = self._base_cfg(endpoints=[{
            "id": "ep1", "name": "EP1", "engine": "openai",
            "base_url": "http://127.0.0.1:9999", "api_key_env": "", "nodes": [],
        }])
        fail_flag = {"down": True}

        def fetch(ep, timeout):
            if fail_flag["down"]:
                return {"reachable": False, "error": "connection refused"}
            return {"reachable": True, "detected_engine": "openai",
                    "requests": {"active": 2, "queued": 0},
                    "tokens": {"total_generation": 100.0}}

        poller = Poller(cfg, FailingStore(), adapter_fetch=fetch)
        self.addCleanup(poller.stop)
        import queue as _q
        sub = _q.Queue(maxsize=5)
        poller.add_subscriber(sub)

        state1 = poller.poll_once()
        self.assertFalse(state1["endpoints"]["ep1"]["reachable"])
        self.assertEqual(len(state1["events"]), 1)
        self.assertEqual(state1["events"][0]["kind"], "endpoint.unreachable")
        # SSE subscriber still got updated despite SQLite error!
        self.assertFalse(sub.empty())
        payload = json.loads(sub.get_nowait())
        self.assertEqual(payload["status"], "outage")

        fail_flag["down"] = False
        state2 = poller.poll_once()
        self.assertTrue(state2["endpoints"]["ep1"]["reachable"])
        self.assertEqual([e["kind"] for e in state2["events"]],
                         ["endpoint.unreachable", "endpoint.online"])

    def test_counter_reset_suppression_and_cross_outage_reset(self):
        cfg = self._base_cfg(endpoints=[{
            "id": "ep1", "name": "EP1", "engine": "vllm",
            "base_url": "http://127.0.0.1:8000", "api_key_env": "", "nodes": [],
        }])
        seq = [
            {"reachable": True, "tokens": {"total_generation": 1000.0, "total_prompt": 2000.0}},
            # Counter reset (engine restarted): totals went backwards!
            {"reachable": True, "tokens": {"total_generation": 100.0, "total_prompt": 200.0}},
            # Normal increment after reset -> positive estimated rate
            {"reachable": True, "tokens": {"total_generation": 200.0, "total_prompt": 400.0}},
            # Outage!
            {"reachable": False, "error": "connection refused"},
            # First poll after outage -> _prev_tokens was cleared, so rate MUST be None!
            {"reachable": True, "tokens": {"total_generation": 5000.0, "total_prompt": 9000.0}},
            # Second poll after outage -> positive estimated rate again!
            {"reachable": True, "tokens": {"total_generation": 5100.0, "total_prompt": 9200.0}},
        ]
        idx = {"i": 0}

        def fetch(ep, timeout):
            res = seq[idx["i"]]
            idx["i"] += 1
            return res

        poller = Poller(cfg, HistoryStore(None, enabled=False), adapter_fetch=fetch)
        self.addCleanup(poller.stop)

        s0 = poller.poll_once()["endpoints"]["ep1"]
        self.assertIsNone(s0["tokens"]["generation_per_sec"])
        time.sleep(0.02)
        s1 = poller.poll_once()["endpoints"]["ep1"]
        # Counter reset suppressed!
        self.assertIsNone(s1["tokens"]["generation_per_sec"])
        self.assertEqual(s1["quality"]["tokens.generation_per_sec"], "unavailable")
        time.sleep(0.02)
        s2 = poller.poll_once()["endpoints"]["ep1"]
        self.assertGreater(s2["tokens"]["generation_per_sec"], 0.0)
        self.assertEqual(s2["quality"]["tokens.generation_per_sec"], "estimated")

        # Outage clears _prev_tokens.
        s3 = poller.poll_once()["endpoints"]["ep1"]
        self.assertFalse(s3["reachable"])
        time.sleep(0.02)
        s4 = poller.poll_once()["endpoints"]["ep1"]
        self.assertTrue(s4["reachable"])
        self.assertIsNone(s4["tokens"]["generation_per_sec"])
        time.sleep(0.02)
        s5 = poller.poll_once()["endpoints"]["ep1"]
        self.assertGreater(s5["tokens"]["generation_per_sec"], 0.0)

    def test_auto_detect_reprobes_after_consecutive_failures(self):
        cfg = self._base_cfg(endpoints=[{
            "id": "ep1", "name": "EP1", "engine": "auto",
            "base_url": "http://127.0.0.1:8000", "api_key_env": "", "nodes": [],
        }])
        seen_detected = []
        plan = [
            {"reachable": True, "detected_engine": "ollama"},
            {"reachable": False, "error": "HTTP 404"},
            {"reachable": False, "error": "HTTP 404"},
            {"reachable": True, "detected_engine": "vllm"},
        ]

        def fetch(ep, timeout):
            seen_detected.append(ep["detected_engine"])
            return plan[len(seen_detected) - 1]

        poller = Poller(cfg, HistoryStore(None, enabled=False), adapter_fetch=fetch)
        self.addCleanup(poller.stop)

        poller.poll_once()  # detects ollama
        poller.poll_once()  # failure 1 (still passes "ollama")
        poller.poll_once()  # failure 2 (clears cache after failure)
        s4 = poller.poll_once()  # re-probes with detected_engine=None -> detects vllm!
        self.assertEqual(seen_detected, [None, "ollama", "ollama", None])
        self.assertEqual(s4["endpoints"]["ep1"]["detected_engine"], "vllm")

    def test_missing_env_warns_once_and_persisted_events_loaded_on_restart(self):
        with TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "h.db")
            store = HistoryStore(db, enabled=True)
            poller = None
            try:
                store.add_event(int(time.time()), "node.offline", "error", "node", "n1", "past event")

                os.environ.pop("MISSING_EP_KEY_TEST", None)
                cfg = self._base_cfg(endpoints=[{
                    "id": "ep1", "name": "EP1", "engine": "openai",
                    "base_url": "http://user:pw@127.0.0.1:8000?api_key=leak",
                    "api_key_env": "MISSING_EP_KEY_TEST", "nodes": [],
                }])
                poller = Poller(
                    cfg, store,
                    adapter_fetch=lambda ep, t: {"reachable": True, "detected_engine": "openai"},
                )

                # Before poll 1: persisted events already present & pre-seeded endpoint exists.
                ov0 = build_overview(poller.get_state(), store)
                self.assertEqual(ov0["status"], "idle")
                self.assertEqual(len(ov0["events"]), 1)
                self.assertEqual(ov0["events"][0]["message"], "past event")
                self.assertNotIn("pw", ov0["endpoints"][0]["base_url"])
                self.assertNotIn("leak", ov0["endpoints"][0]["base_url"])

                with self.assertLogs("inframgt.poller", level="WARNING") as cm:
                    poller.poll_once()
                    poller.poll_once()
                # Warned ONCE, not on every poll!
                env_warns = [m for m in cm.output if "MISSING_EP_KEY_TEST" in m]
                self.assertEqual(len(env_warns), 1)
            finally:
                if poller is not None:
                    poller.stop()
                store.close()

    def test_poller_start_stop_and_preserves_explicit_engine_rates(self):
        cfg = self._base_cfg(endpoints=[{
            "id": "ep1", "name": "EP1", "engine": "llamacpp",
            "base_url": "http://127.0.0.1:8080", "api_key_env": "", "nodes": [],
        }])
        cfg["poll"]["interval_s"] = 0.1
        done = threading.Event()
        calls = {"n": 0}

        def fetch(ep, timeout):
            calls["n"] += 1
            if calls["n"] >= 2:
                done.set()
            return {
                "reachable": True,
                "detected_engine": "llamacpp",
                "tokens": {
                    "generation_per_sec": 42.5,
                    "prompt_per_sec": 120.0,
                    "total_generation": 100.0 * calls["n"],
                    "total_prompt": 200.0 * calls["n"],
                },
                "quality": {
                    "tokens.generation_per_sec": "measured",
                    "tokens.prompt_per_sec": "measured",
                },
            }

        poller = Poller(cfg, HistoryStore(None, enabled=False), adapter_fetch=fetch)
        poller.start()
        try:
            self.assertTrue(done.wait(timeout=3.0))
        finally:
            poller.stop()
        snap = poller.get_state()["endpoints"]["ep1"]
        # Explicit measured rates from llama.cpp must never be overwritten by delta estimator.
        self.assertEqual(snap["tokens"]["generation_per_sec"], 42.5)
        self.assertEqual(snap["quality"]["tokens.generation_per_sec"], "measured")
        self.assertEqual(snap["tokens"]["prompt_per_sec"], 120.0)
        self.assertEqual(snap["quality"]["tokens.prompt_per_sec"], "measured")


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

    def _fetch(self, path, method="GET", headers=None):
        status, _hdrs, body = _http_fetch(self._url(path), method=method, headers=headers)
        return status, body

    def _fetch_with_headers(self, path, method="GET", headers=None):
        return _http_fetch(self._url(path), method=method, headers=headers)

    # -- poller behaviour ------------------------------------------------------
    def test_delta_estimation(self):
        snap = self.poller.get_state()["endpoints"]["vllm-main"]
        self.assertTrue(snap["reachable"])
        self.assertIsNotNone(snap["tokens"]["generation_per_sec"])
        self.assertEqual(snap["quality"]["tokens.generation_per_sec"], "estimated")
        self.assertIsNotNone(snap["tokens"]["prompt_per_sec"])
        self.assertEqual(snap["quality"]["tokens.prompt_per_sec"], "estimated")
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
        status, headers, data = self._fetch_with_headers("/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["version"], "0.1.0")
        self.assertIsInstance(data["uptime_s"], (int, float))
        self.assertTrue(data["history_enabled"])
        self.assertIsInstance(data["last_poll_age_s"], (int, float))
        # No Python version leak in Server header.
        self.assertNotIn("Python/", headers.get("Server", ""))

    def test_overview(self):
        status, data = self._fetch("/api/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "nominal")
        self.assertEqual(data["summary"]["nodes"], {"total": 1, "online": 1})
        self.assertEqual(data["summary"]["endpoints"], {"total": 2, "healthy": 2})
        self.assertEqual(data["summary"]["models"]["loaded"], 1)
        self.assertEqual(data["summary"]["models"]["available"], 2)
        self.assertEqual(data["summary"]["requests"]["active"], 2)
        self.assertIs(type(data["summary"]["requests"]["active"]), int)
        self.assertIs(type(data["summary"]["requests"]["queued"]), int)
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

        # Deduplication check when a single endpoint reports the same model twice.
        agg = server_mod._Handler._aggregate_models({
            "endpoints": {
                "ep1": {
                    "id": "ep1", "reachable": True,
                    "models_loaded": [{"id": "dup", "state": "loaded"},
                                      {"id": "dup", "state": "loaded"}],
                    "models_available": [{"id": "dup"}, {"id": "dup"}],
                }
            }
        })
        self.assertEqual(len(agg), 1)
        self.assertEqual(len(agg[0]["loaded"]), 1)
        self.assertEqual(agg[0]["available"], ["ep1"])

    def test_history_routes_validation_and_max_points_cap(self):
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

        # Hard max_points=300 cap even when explicit small step=5 is requested on 7d window.
        now = int(time.time())
        bulk = [("node", "workstation", "cpu.load_1m", now - 600000 + i * 600, 1.0, "measured")
                for i in range(900)]
        self.store.record_samples_bulk(bulk)
        status, capped = self._fetch(
            "/api/v1/history?target=node:workstation&metric=cpu.load_1m&window=604800&step=5")
        self.assertEqual(status, 200)
        self.assertLessEqual(len(capped["points"]), 300)
        self.assertGreaterEqual(capped["step_s"], 2016)

        for bad in ["target=node:nope&metric=cpu.usage_pct",
                    "target=endpoint:vllm-main&metric=cpu.usage_pct",
                    "target=bogus&metric=cpu.usage_pct",
                    "target=node:workstation&metric=cpu.usage_pct%0A",
                    "target=node:workstation&metric=cpu.usage_pct&window=59",
                    "target=node:workstation&metric=cpu.usage_pct&window=604801",
                    "target=node:workstation&metric=cpu.usage_pct&step=4",
                    "target=node:workstation&metric=cpu.usage_pct&step=abc",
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

    def test_post_and_unknown_verbs_are_read_only_405(self):
        for verb in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE", "PROPFIND"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                conn.request(verb, "/api/v1/overview")
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 405, verb)
                self.assertEqual(body, {"error": "read-only"}, verb)
                self.assertEqual(resp.getheader("Allow"), "GET, HEAD", verb)
                self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff", verb)
                self.assertEqual(resp.getheader("Connection"), "close", verb)
            finally:
                conn.close()

        # Malformed HTTP request returns JSON 400 with security headers (not stdlib HTML).
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(b"BADREQUEST\r\n\r\n")
            raw = sock.recv(4096).decode("utf-8", "replace")
        self.assertIn("400 ", raw)
        self.assertIn("application/json", raw)
        self.assertIn("X-Content-Type-Options: nosniff", raw)

    def test_unknown_api_404(self):
        status, data = self._fetch("/api/v1/bogus")
        self.assertEqual(status, 404)
        self.assertEqual(data, {"error": "not found"})

    def test_static_missing_web_ui(self):
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "no-such-web"
            srv = create_server(self.config, self.poller, self.store,
                                web_dir=missing, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                status, _hdrs, body = _http_fetch("http://127.0.0.1:%d/" % port)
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

    def test_sse_stream_headers_head_and_live_broadcast(self):
        # HEAD /api/v1/stream returns 200 headers-only with security headers.
        status, headers, body = self._fetch_with_headers("/api/v1/stream", method="HEAD")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/event-stream")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(headers.get("Content-Security-Policy"))
        self.assertEqual(body, "")

        # GET /api/v1/stream delivers initial state + live poll broadcast + security headers.
        req = urllib.request.Request(self._url("/api/v1/stream"))
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.headers.get("Content-Type"), "text/event-stream")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
            self.assertTrue(r.headers.get("Content-Security-Policy"))
            self.assertEqual(r.headers.get("Connection"), "close")
            line1 = r.readline().decode("utf-8").strip()
            line2 = r.readline().decode("utf-8").strip()
            _blank = r.readline()
            self.assertEqual(line1, "event: state")
            self.assertTrue(line2.startswith("data: "))
            payload = json.loads(line2[len("data: "):])
            self.assertIn("summary", payload)
            self.assertIn("nodes", payload)

            # Trigger a live poll and assert a second state event arrives over SSE.
            threading.Thread(target=self.poller.poll_once, daemon=True).start()
            line3 = r.readline().decode("utf-8").strip()
            line4 = r.readline().decode("utf-8").strip()
            self.assertEqual(line3, "event: state")
            self.assertTrue(line4.startswith("data: "))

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
            stored = self.store.list_events(limit=500)
            self.assertTrue(any(e["kind"] == "node.offline" for e in stored))
            self.assertTrue(any(e["kind"] == "endpoint.unreachable" for e in stored))
            self.assertTrue(any(e["kind"] == "node.online" for e in stored))
        finally:
            MockCollectorHandler.state["fail"] = False
            FAKE_STATE["fail_ids"].clear()
            self.poller.poll_once()
            time.sleep(0.05)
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
            time.sleep(0.05)
            self.poller.poll_once()

    def test_store_events_shape(self):
        # Standalone-independent: record an event in an isolated store so this
        # test verifies event keys even when run by itself.
        with TemporaryDirectory() as tmp:
            st = HistoryStore(str(Path(tmp) / "ev.db"), enabled=True)
            try:
                st.add_event(int(time.time()), "node.offline", "error", "node", "n1", "down")
                events = st.list_events(limit=500)
                self.assertEqual(len(events), 1)
                self.assertEqual(
                    set(events[0].keys()),
                    {"ts", "kind", "severity", "target_type", "target_id", "message"})
            finally:
                st.close()

    def test_history_samples_recorded(self):
        pts = self.store.query_history("node", "workstation", "gpus.0.temperature_c",
                                       0, int(time.time()) + 10)
        self.assertGreater(len(pts), 0)
        self.assertEqual(pts[0]["q"], "measured")


# ---------------------------------------------------------------------------
# Server hardening: CIDR, SSE shutdown/cap, events without history, IPv6
# ---------------------------------------------------------------------------

class TestAllowedCidrs(unittest.TestCase):
    def setUp(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"

    def tearDown(self):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def _start_with_cidrs(self, cidrs):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = {
            "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": cidrs},
            "poll": {"interval_s": 1, "timeout_s": 2},
            "history": {"enabled": False},
            "nodes": [],
            "endpoints": [],
        }
        p = Path(tmp.name) / "c.json"
        p.write_text(json.dumps(config))
        cfg = load_config(str(p))
        store = HistoryStore(cfg["history"]["db_path"], enabled=False)
        poller = Poller(cfg, store, adapter_fetch=fake_adapter_fetch)
        srv = create_server(cfg, poller, store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(store.close)
        self.addCleanup(poller.stop)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return port, srv

    def test_cidr_filter_forbidden_then_empty_allows(self):
        # 1. Disallowed CIDR -> 403 on GET and on non-GET (CIDR precedes 405).
        port, _ = self._start_with_cidrs(["100.64.0.0/10"])
        status, _, body = _http_fetch("http://127.0.0.1:%d/api/v1/health" % port)
        self.assertEqual(status, 403)
        self.assertEqual(body, {"error": "forbidden"})

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("TRACE", "/api/v1/overview")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            self.assertEqual(json.loads(resp.read().decode("utf-8")), {"error": "forbidden"})
        finally:
            conn.close()

        # 2. Matching CIDR -> 200 allowed.
        port2, srv2 = self._start_with_cidrs(["127.0.0.0/8"])
        status, _, body = _http_fetch("http://127.0.0.1:%d/api/v1/health" % port2)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

        # 3. IPv4-mapped IPv6 ::ffff:127.0.0.1 matches 127.0.0.0/8.
        fake_handler = server_mod._Handler.__new__(server_mod._Handler)
        fake_handler.server = srv2
        fake_handler.client_address = ("::ffff:127.0.0.1", 12345)
        self.assertTrue(fake_handler._client_allowed())
        fake_handler.client_address = ("::ffff:10.0.0.1", 12345)
        self.assertFalse(fake_handler._client_allowed())

        # 4. Empty allowed_cidrs -> 200 allowed.
        port3, _ = self._start_with_cidrs([])
        status, _, body = _http_fetch("http://127.0.0.1:%d/api/v1/health" % port3)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_events_endpoint_returns_in_memory_events_when_history_disabled(self):
        cfg = {
            "server": {"host": "127.0.0.1", "port": 0, "allowed_cidrs": []},
            "poll": {"interval_s": 1, "timeout_s": 2},
            "history": {"enabled": False},
            "nodes": [],
            "endpoints": [{"id": "ep-down", "name": "Down EP", "engine": "openai",
                           "base_url": "http://127.0.0.1:9", "api_key_env": "", "nodes": []}],
        }
        store = HistoryStore(None, enabled=False)
        poller = Poller(cfg, store, adapter_fetch=lambda ep, t: {"reachable": False, "error": "down"})
        poller.poll_once()
        srv = create_server(cfg, poller, store, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(store.close)
        self.addCleanup(poller.stop)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        status, _, data = _http_fetch("http://127.0.0.1:%d/api/v1/events?limit=10" % port)
        self.assertEqual(status, 200)
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["kind"], "endpoint.unreachable")

        future = int(time.time()) + 3600
        status, _, empty = _http_fetch(
            "http://127.0.0.1:%d/api/v1/events?since=%d" % (port, future))
        self.assertEqual(status, 200)
        self.assertEqual(empty["events"], [])

    def test_sse_shutdown_wakeup_and_subscriber_cap(self):
        cfg = {
            "server": {"host": "127.0.0.1", "port": 0, "allowed_cidrs": []},
            "poll": {"interval_s": 1, "timeout_s": 2},
            "history": {"enabled": False},
            "nodes": [],
            "endpoints": [],
        }
        store = HistoryStore(None, enabled=False)
        poller = Poller(cfg, store)
        srv = create_server(cfg, poller, store, host="127.0.0.1", port=0)
        srv.ctx["max_sse_subscribers"] = 1
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(store.close)
        self.addCleanup(poller.stop)
        self.addCleanup(srv.server_close)

        req = urllib.request.Request("http://127.0.0.1:%d/api/v1/stream" % port)
        with urllib.request.urlopen(req, timeout=5) as r:
            # Consume initial event so subscriber is registered.
            self.assertTrue(r.readline().startswith(b"event: state"))
            self.assertTrue(r.readline().startswith(b"data: "))
            _ = r.readline()
            # Second subscriber hits cap -> 503.
            st, _, body = _http_fetch("http://127.0.0.1:%d/api/v1/stream" % port)
            self.assertEqual(st, 503)
            self.assertIn("too many", body["error"])
            # Shutdown wakes SSE stream immediately so EOF arrives well under 15s ping!
            t0 = time.monotonic()
            srv.shutdown()
            rest = r.read()
            self.assertEqual(rest, b"")
            self.assertLess(time.monotonic() - t0, 3.0)

    def test_ipv6_server_selects_af_inet6(self):
        self.assertEqual(server_mod._ServerV6.address_family, socket.AF_INET6)
        if socket.has_ipv6:
            cfg = {"server": {"host": "::1", "port": 0, "allowed_cidrs": []},
                   "poll": {"interval_s": 1, "timeout_s": 2},
                   "history": {"enabled": False}, "nodes": [], "endpoints": []}
            store = HistoryStore(None, enabled=False)
            poller = Poller(cfg, store)
            try:
                srv = create_server(cfg, poller, store, host="::1", port=0)
            except OSError:
                # Host environment has IPv6 disabled on loopback interface.
                poller.stop()
                store.close()
                return
            self.assertEqual(srv.address_family, socket.AF_INET6)
            srv.server_close()
            poller.stop()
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
    expected_token = None

    def do_GET(self):
        if self.path != "/v1/snapshot":
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.expected_token:
            auth = self.headers.get("Authorization") or ""
            if auth != "Bearer " + self.expected_token:
                body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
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
            "nodes": [{"id": "local", "url": "http://127.0.0.1:8788"},
                      {"id": "other", "url": "http://127.0.0.1:8788"}],
            "endpoints": [{"id": "ollama-local", "base_url": "http://127.0.0.1:11434"},
                          {"id": "vllm-local", "base_url": "http://127.0.0.1:8000"},
                          {"id": "vllm-local", "base_url": "http://127.0.0.1:9999"},
                          {"id": "dup-url", "base_url": "http://127.0.0.1:8000"}],
        }
        counts = config_mod.apply_auto_discovery(cfg, dup)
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
        # Bind an ephemeral port so this test never collides with a running
        # local collector on 8788 (0 skips!).
        class EphemeralCollector(DiscoveryStubHandler):
            expected_token = None

        srv = ThreadingHTTPServer(("127.0.0.1", 0), EphemeralCollector)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            # Also confirm HTTP_PROXY is bypassed for local loopback discovery!
            with unittest.mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1"}):
                found = config_mod.probe_local(http_timeout=1.0, ports=[port])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(found["nodes"], [{"id": "local", "name": "Local node",
                                           "url": "http://127.0.0.1:%d" % port,
                                           "token_env": "", "role": "local"}])
        self.assertEqual(found["endpoints"], [])

    def test_probe_local_authenticated_collector_401_hint_and_auto_token(self):
        class AuthCollector(DiscoveryStubHandler):
            expected_token = "node-secret-xyz"

        srv = ThreadingHTTPServer(("127.0.0.1", 0), AuthCollector)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        # Without INFRAMGT_NODE_TOKEN: logs a clear warning hint.
        prior_tok = os.environ.pop("INFRAMGT_NODE_TOKEN", None)
        try:
            with self.assertLogs("inframgt.config", level="WARNING") as cm:
                found = config_mod.probe_local(http_timeout=1.0, ports=[port])
            self.assertEqual(found["nodes"], [])
            self.assertTrue(any("INFRAMGT_NODE_TOKEN" in m for m in cm.output))

            # With matching INFRAMGT_NODE_TOKEN: auto-discovers with token_env set!
            os.environ["INFRAMGT_NODE_TOKEN"] = "node-secret-xyz"
            found2 = config_mod.probe_local(http_timeout=1.0, ports=[port])
            self.assertEqual(len(found2["nodes"]), 1)
            self.assertEqual(found2["nodes"][0]["token_env"], "INFRAMGT_NODE_TOKEN")
        finally:
            os.environ.pop("INFRAMGT_NODE_TOKEN", None)
            if prior_tok is not None:
                os.environ["INFRAMGT_NODE_TOKEN"] = prior_tok

    def test_probe_one_port_8000_requires_data_list(self):
        with unittest.mock.patch.object(
            config_mod, "_http_get_json", return_value=(200, {"not_data": []}, "{}")
        ):
            self.assertEqual(config_mod._probe_one(8000, 0.5), (None, None))

    def test_probe_local_ports_none_uses_defaults(self):
        with unittest.mock.patch.object(config_mod, "_probe_one", return_value=(None, None)) as m:
            found = config_mod.probe_local(http_timeout=0.2, ports=None)
        self.assertIn("nodes", found)
        self.assertIn("endpoints", found)
        probed_ports = sorted(c.args[0] for c in m.call_args_list)
        self.assertEqual(probed_ports, sorted(config_mod.DEFAULT_PROBE_PORTS))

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
        self.assertEqual(found["endpoints"][0]["name"], "OpenAI-compatible (local)")
        self.assertEqual(found["endpoints"][1]["name"],
                         "OpenAI-compatible (local) (port 8001)")

    def test_probe_local_binds_endpoint_to_local_node(self):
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
        self.assertEqual(found["endpoints"][0]["nodes"], ["local"])

    # -- load_config wiring -------------------------------------------------------
    def test_load_config_uses_probe_local_when_env_unset(self):
        fake = {"nodes": [], "endpoints": [{"id": "ollama-local",
                                            "base_url": "http://127.0.0.1:11434",
                                            "engine": "ollama", "nodes": []}]}
        calls = []

        def fake_probe(http_timeout=2.0, ports=None):
            calls.append((http_timeout, ports))
            return json.loads(json.dumps(fake))

        self._restore_probe_local(self)
        config_mod.probe_local = fake_probe
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            cfg = load_config(str(p))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], (2.0, None))
        self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])
        self.assertEqual(cfg["nodes"], [])

    def test_load_config_writes_discovery_to_new_file_with_relative_db_path(self):
        self._restore_probe_local(self)
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: json.loads(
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
            # On-disk db_path remains relative ("data/inframgt.db"), while in-memory is resolved.
            self.assertEqual(written["history"]["db_path"], "data/inframgt.db")
            self.assertTrue(os.path.isabs(cfg["history"]["db_path"]))
            self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])

    def test_load_config_does_not_rewrite_existing_file(self):
        self._restore_probe_local(self)
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: json.loads(
            json.dumps(DISCOVERY_FAKE))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "c.json"
            original = "{}"
            p.write_text(original, encoding="utf-8")
            before = p.stat().st_mtime_ns
            cfg = load_config(str(p))
            self.assertEqual(p.read_text(encoding="utf-8"), original)
            self.assertEqual(p.stat().st_mtime_ns, before)
            self.assertEqual([e["id"] for e in cfg["endpoints"]], ["ollama-local"])

    def test_load_config_skips_probe_when_env_set(self):
        calls = []

        def fake_probe(http_timeout=2.0, ports=None):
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
            self.addCleanup(poller.stop)
            self.addCleanup(store.close)
            return port

    def _fetch(self, port, path, headers=None):
        status, _hdrs, body = _http_fetch("http://127.0.0.1:%d%s" % (port, path), headers=headers)
        return status, body

    def test_token_required_returns_401_with_www_authenticate(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, headers, body = _http_fetch("http://127.0.0.1:%d/api/v1/overview" % port)
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")

    def test_unset_auth_token_env_fails_closed(self):
        os.environ.pop("UNSET_AUTH_ENV_FOR_TEST", None)
        port = self._make_server(auth_token_env="UNSET_AUTH_ENV_FOR_TEST")
        status, headers, body = _http_fetch("http://127.0.0.1:%d/api/v1/overview" % port)
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        self.assertEqual(headers.get("WWW-Authenticate"), "Bearer")

        # Whitespace-only env var also fails closed.
        with unittest.mock.patch.dict(os.environ, {"UNSET_AUTH_ENV_FOR_TEST": "   "}):
            status2, _, _ = _http_fetch("http://127.0.0.1:%d/api/v1/overview" % port)
        self.assertEqual(status2, 401)

    def test_query_token_redacted_in_server_logs(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        with self.assertLogs("inframgt.server", level="DEBUG") as cm:
            status, _ = self._fetch(port, "/api/v1/overview?token=s3cret")
        self.assertEqual(status, 200)
        joined = "\n".join(cm.output)
        self.assertNotIn("s3cret", joined)
        self.assertIn("token=***", joined)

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

    def test_non_ascii_token_returns_401(self):
        port = self._make_server(auth_token_env="TEST_AUTH_TOKEN")
        status, body = self._fetch(port, "/api/v1/overview?token=%C3%BCnicode")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        status, body = self._fetch(port, "/api/v1/overview",
                                   headers={"Authorization": "Bearer \u00fcnicode"})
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
# CLI flags (--init / --tailscale / --check / startup hardening)
# ---------------------------------------------------------------------------

class TestCliFlags(unittest.TestCase):
    """Unit tests for inframgt.__main__ flags. No HTTP server is started."""

    def setUp(self):
        self._prior = os.environ.pop("INFRAMGT_NO_DISCOVERY", None)

    def tearDown(self):
        os.environ.pop("INFRAMGT_NO_DISCOVERY", None)
        if self._prior is not None:
            os.environ["INFRAMGT_NO_DISCOVERY"] = self._prior

    def _write_empty_config(self, tmp, **overrides):
        p = Path(tmp) / "c.json"
        cfg = {
            "server": {"host": "127.0.0.1", "port": 8787, "allowed_cidrs": []},
            "poll": {"interval_s": 10, "timeout_s": 4},
            "history": {"enabled": False, "db_path": str(Path(tmp) / "h.db")},
            "nodes": [],
            "endpoints": [],
        }
        cfg.update(overrides)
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
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: json.loads(json.dumps(fake))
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

    def test_init_honors_port_and_rejects_empty_host(self):
        self.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: {"nodes": [], "endpoints": []}
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--port", "9090", "--config", str(p)])
            self.assertEqual(rc, 0)
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(written["server"]["port"], 9090)

            p2 = Path(tmp) / "empty_host.json"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc2 = inframgt_main.main(["--init", "--host", "", "--config", str(p2)])
            self.assertEqual(rc2, 1)
            self.assertFalse(p2.exists())
            self.assertIn("server.host", err.getvalue())

            err2 = io.StringIO()
            with contextlib.redirect_stderr(err2):
                rc3 = inframgt_main.main(["--init", "--port", "70000", "--config", str(p2)])
            self.assertEqual(rc3, 1)
            self.assertFalse(p2.exists())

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

    # -- tailscale & --host precedence -----------------------------------------
    def test_init_tailscale_sets_host(self):
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        self.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)
        config_mod.tailscale_ip = lambda: "100.64.0.10"
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: {"nodes": [],
                                                                      "endpoints": []}
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "ts.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--tailscale", "--config", str(p)])
            self.assertEqual(rc, 0)
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(written["server"]["host"], "100.64.0.10")

    def test_init_host_overrides_tailscale(self):
        self.addCleanup(setattr, config_mod, "probe_local", config_mod.probe_local)
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.probe_local = lambda http_timeout=2.0, ports=None: {"nodes": [],
                                                                      "endpoints": []}
        config_mod.tailscale_ip = lambda: (_ for _ in ()).throw(
            AssertionError("tailscale_ip must not be called when --host is given"))
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "h.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--init", "--host", "1.2.3.4",
                                         "--tailscale", "--config", str(p)])
            self.assertEqual(rc, 0)
            self.assertTrue(p.exists())
            written = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(written["server"]["host"], "1.2.3.4")

    def test_normal_run_host_overrides_tailscale_without_probing(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.tailscale_ip = lambda: (_ for _ in ()).throw(
            AssertionError("tailscale_ip must not be called when --host is given"))
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--check", "--host", "127.0.0.1",
                                         "--tailscale", "--config", path])
            self.assertEqual(rc, 0)

    def test_init_tailscale_missing_returns_1_and_writes_nothing(self):
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.tailscale_ip = lambda: None
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "ts.json"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = inframgt_main.main(["--init", "--tailscale", "--config", str(p)])
            self.assertEqual(rc, 1)
            self.assertFalse(p.exists())
            self.assertIn("Tailscale not detected: install Tailscale or use --host", err.getvalue())

    def test_tailscale_missing_exits(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        self.addCleanup(setattr, config_mod, "tailscale_ip", config_mod.tailscale_ip)
        config_mod.tailscale_ip = lambda: None
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(tmp)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = inframgt_main.main(["--tailscale", "--config", path])
            self.assertEqual(rc, 1)
            self.assertIn("Tailscale not detected: install Tailscale or use --host", err.getvalue())

    # -- check (dry-run) & startup hardening -----------------------------------
    def test_check_empty_config_no_server_and_dry_run(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        created = []
        self.addCleanup(setattr, server_mod, "create_server", server_mod.create_server)

        def fail(*a, **kw):
            created.append(a)
            raise AssertionError("create_server must not be called for --check")

        server_mod.create_server = fail
        with TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "should_not_be_created.db"
            path = self._write_empty_config(
                tmp, history={"enabled": True, "db_path": str(db_file)}
            )
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inframgt_main.main(["--check", "--log-level", "debug", "--config", path])
            text = out.getvalue()
            # --check must NOT create or write the SQLite database.
            self.assertFalse(db_file.exists())
        self.assertEqual(created, [])
        self.assertEqual(rc, 0)
        self.assertIn("config OK", text)
        self.assertIn("nodes: 0/0 online", text)
        self.assertIn("endpoints: 0/0 healthy", text)
        self.assertIn("errors: none", text)

    def test_check_does_not_auto_create_missing_config(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        with TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = inframgt_main.main(["--check", "--config", str(missing)])
            self.assertEqual(rc, 1)
            self.assertFalse(missing.exists())
            self.assertIn("config error", err.getvalue())

    def test_startup_fails_closed_when_auth_token_env_unset(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        os.environ.pop("MISSING_SERVER_AUTH_VAR", None)
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(
                tmp,
                server={"host": "127.0.0.1", "port": 8787, "allowed_cidrs": [],
                        "auth_token_env": "MISSING_SERVER_AUTH_VAR"},
            )
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = inframgt_main.main(["--config", path])
            self.assertEqual(rc, 1)
            self.assertIn("MISSING_SERVER_AUTH_VAR", err.getvalue())

    def test_non_loopback_open_bind_warns_and_closes_store_on_bind_error(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        closed_stores = []
        orig_create = server_mod.create_server
        self.addCleanup(setattr, server_mod, "create_server", orig_create)

        def boom(cfg, poller, store, **kw):
            orig_close = store.close

            def track_close():
                closed_stores.append(True)
                orig_close()

            store.close = track_close
            raise OSError("address already in use")

        server_mod.create_server = boom
        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(
                tmp,
                server={"host": "0.0.0.0", "port": 8787, "allowed_cidrs": [],
                        "auth_token_env": ""},
                history={"enabled": True, "db_path": str(Path(tmp) / "h.db")},
            )
            err = io.StringIO()
            with self.assertLogs("inframgt", level="WARNING") as cm, \
                    contextlib.redirect_stderr(err):
                rc = inframgt_main.main(["--config", path])
            self.assertEqual(rc, 1)
            self.assertEqual(closed_stores, [True])
            self.assertTrue(any("non-loopback" in m for m in cm.output))
            self.assertIn("cannot bind", err.getvalue())

    def test_cli_subprocess_propagates_nonzero_exit_code(self):
        with TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-m", "inframgt", "--config", str(bad)],
                capture_output=True,
                text=True,
                cwd=str(Path(__file__).resolve().parent.parent),
                timeout=15,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("config error", proc.stderr)

    def test_cli_registers_sigterm_handler_and_shuts_down_cleanly(self):
        os.environ["INFRAMGT_NO_DISCOVERY"] = "1"
        registered = {}
        orig_signal = inframgt_main.signal.signal

        def spy_signal(sig, handler):
            registered[sig] = handler
            return orig_signal(sig, handler)

        with TemporaryDirectory() as tmp:
            path = self._write_empty_config(
                tmp,
                server={"host": "127.0.0.1", "port": 0, "allowed_cidrs": []},
                history={"enabled": True, "db_path": str(Path(tmp) / "h.db")},
            )
            with unittest.mock.patch.object(inframgt_main.signal, "signal", side_effect=spy_signal):
                def trigger_stop():
                    deadline = time.monotonic() + 5.0
                    sigterm = getattr(inframgt_main.signal, "SIGTERM", None)
                    while sigterm not in registered and time.monotonic() < deadline:
                        time.sleep(0.02)
                    if sigterm in registered:
                        registered[sigterm](sigterm, None)

                t = threading.Thread(target=trigger_stop, daemon=True)
                t.start()
                rc = inframgt_main.main(["--no-history", "--config", path])
                t.join(timeout=5.0)
            self.assertEqual(rc, 0)
            # --no-history prevented creating the SQLite file.
            self.assertFalse((Path(tmp) / "h.db").exists())


# ---------------------------------------------------------------------------
# config._tailscale_bin & tailscale_ip (cross-platform tailscale CLI discovery)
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

    def test_tailscale_ip_subprocess_flags_and_parsing(self):
        fake_res = subprocess.CompletedProcess(["tailscale", "ip", "-4"], 0, "100.64.1.2\n", "")
        with unittest.mock.patch.object(config_mod, "_tailscale_bin", return_value="tailscale"), \
                unittest.mock.patch.object(config_mod.subprocess, "run", return_value=fake_res) as m:
            ip = config_mod.tailscale_ip()
        self.assertEqual(ip, "100.64.1.2")
        kw = m.call_args.kwargs
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["encoding"], "utf-8")
        self.assertEqual(kw["errors"], "replace")
        if os.name == "nt":
            self.assertEqual(kw["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    unittest.main()
