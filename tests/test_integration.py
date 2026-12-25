"""End-to-end integration tests for InfraMGT.

Exercises the REAL path with no fakes: the actual node collector
(collector.make_server), the real adapters module (Poller with
adapter_fetch=None) and the real HTTP API (create_server) are used; only the
upstream inference engines are mocked with small stdlib HTTP servers.

Runnable with: python tests/test_integration.py -v
Also discovered by: python -m unittest discover -s tests -p "test_*.py"
"""

import json
import os
import socket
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

import collector
from inframgt.config import load_config
from inframgt.poller import Poller
from inframgt.server import create_server
from inframgt.store import HistoryStore

NODE_TOKEN = "nodesecret"
TOKEN_ENV = "INFRAMGT_TEST_NODE_TOKEN"

REPO_ROOT = Path(__file__).resolve().parent.parent


def _closed_port():
    """Grab an ephemeral port and release it: nothing is listening there."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_server(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class _HandlerBase(BaseHTTPRequestHandler):
    """Routes: path -> ('json', object) or ('text', status, text) or callable; missing -> 404."""
    routes = {}

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        entry = type(self).routes.get(path)
        if entry is None:
            self._send_json(404, {"error": "not found"})
            return
        if callable(entry):
            entry = entry()
        if entry[0] == "json":
            self._send_json(200, entry[1])
        else:
            self._send_text(entry[1], entry[2])

    def _send_json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_text(self, code, text):
        data = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class OllamaMockHandler(_HandlerBase):
    routes = {
        "/api/version": ("json", {"version": "0.5.0"}),
        "/api/tags": ("json", {"models": [
            {"name": "llama3.2:3b", "size": 2019393189,
             "details": {"quantization_level": "Q4_K_M"}},
            {"name": "qwen2.5:7b", "size": 4683087332,
             "details": {"quantization_level": "Q4_K_M"}},
        ]}),
        "/api/ps": ("json", {"models": [
            {"name": "llama3.2:3b", "size": 2019393189, "size_vram": 2019393189},
        ]}),
    }


VLLM_METRICS_TEMPLATE = (
    "# HELP vllm:num_requests_running Number of requests running on GPU.\n"
    "# TYPE vllm:num_requests_running gauge\n"
    'vllm:num_requests_running{model_name="mock-llm"} 2.0\n'
    "# HELP vllm:num_requests_waiting Number of requests waiting to be processed.\n"
    "# TYPE vllm:num_requests_waiting gauge\n"
    'vllm:num_requests_waiting{model_name="mock-llm"} 1.0\n'
    "# HELP vllm:generation_tokens_total Number of generation tokens processed.\n"
    "# TYPE vllm:generation_tokens_total counter\n"
    'vllm:generation_tokens_total{model_name="mock-llm"} %.1f\n'
    "# HELP vllm:prompt_tokens_total Number of prefill tokens processed.\n"
    "# TYPE vllm:prompt_tokens_total counter\n"
    'vllm:prompt_tokens_total{model_name="mock-llm"} %.1f\n'
    "# HELP vllm:gpu_cache_usage_perc GPU cache usage percentage 0-1.\n"
    "# TYPE vllm:gpu_cache_usage_perc gauge\n"
    'vllm:gpu_cache_usage_perc{model_name="mock-llm"} 0.42\n'
)


class VllmMockHandler(_HandlerBase):
    _lock = threading.Lock()
    _hits = 0

    @classmethod
    def reset(cls):
        with cls._lock:
            cls._hits = 0

    @staticmethod
    def _metrics():
        with VllmMockHandler._lock:
            VllmMockHandler._hits += 1
            gen_total = 1000.0 + (VllmMockHandler._hits - 1) * 120.0
            prompt_total = 2500.0 + (VllmMockHandler._hits - 1) * 300.0
        return ("text", 200, VLLM_METRICS_TEMPLATE % (gen_total, prompt_total))

    routes = {
        "/v1/models": ("json", {"object": "list", "data": [
            {"id": "mock-llm", "max_model_len": 8192},
        ]}),
        "/metrics": _metrics.__func__,
    }


class GenericOpenAiMockHandler(_HandlerBase):
    # Deliberately serves ONLY /v1/models: a generic OpenAI-compatible server
    # with no /metrics, so requests/tokens/metrics stay null (the adapter
    # treats failed optional probes as non-fatal).
    routes = {
        "/v1/models": ("json", {"object": "list", "data": [
            {"id": "mock-llm", "max_model_len": 8192},
        ]}),
    }


class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        cls._old_token = os.environ.pop(TOKEN_ENV, None)
        os.environ[TOKEN_ENV] = NODE_TOKEN
        VllmMockHandler.reset()

        # --- real node collector ------------------------------------------
        cls.collector_srv = collector.make_server("127.0.0.1", 0, "test-node",
                                                  token=NODE_TOKEN)
        threading.Thread(target=cls.collector_srv.serve_forever, daemon=True).start()
        collector_url = "http://127.0.0.1:%d" % cls.collector_srv.server_address[1]

        # --- mocked inference engines --------------------------------------
        cls.ollama_srv = _start_server(OllamaMockHandler)
        ollama_url = "http://127.0.0.1:%d" % cls.ollama_srv.server_address[1]
        cls.vllm_srv = _start_server(VllmMockHandler)
        vllm_url = "http://127.0.0.1:%d" % cls.vllm_srv.server_address[1]
        cls.openai_srv = _start_server(GenericOpenAiMockHandler)
        openai_url = "http://127.0.0.1:%d" % cls.openai_srv.server_address[1]
        dead_port = _closed_port()

        # --- real config, store, poller (real adapters, no fakes) ----------
        config = {
            "server": {"host": "127.0.0.1", "port": 0, "allowed_cidrs": []},
            "poll": {"interval_s": 1, "timeout_s": 3},
            "history": {"enabled": True,
                        "db_path": str(tmp / "data" / "history.db"),
                        "retention_days": 7},
            "nodes": [{"id": "test-node", "name": "Test Node",
                       "url": collector_url, "token_env": TOKEN_ENV}],
            "endpoints": [
                {"id": "ollama-main", "name": "Ollama Main", "engine": "auto",
                 "base_url": ollama_url, "node": "test-node"},
                {"id": "vllm-main", "name": "vLLM Main", "engine": "auto",
                 "base_url": vllm_url, "node": "test-node"},
                {"id": "llama-cpp-missing", "name": "LlamaCPP Missing",
                 "engine": "llamacpp",
                 "base_url": "http://127.0.0.1:%d" % dead_port},
                {"id": "generic-openai", "name": "Generic OpenAI",
                 "engine": "openai", "base_url": openai_url},
            ],
        }
        cls.config_path = tmp / "config.json"
        cls.config_path.write_text(json.dumps(config), encoding="utf-8")
        cls.config = load_config(str(cls.config_path))
        cls.store = HistoryStore(cls.config["history"]["db_path"], enabled=True)
        cls.poller = Poller(cls.config, cls.store)  # adapter_fetch=None: real adapters

        cls.poller.poll_once()
        time.sleep(0.3)
        cls.poller.poll_once()

        # --- real HTTP API --------------------------------------------------
        cls.api_srv = create_server(cls.config, cls.poller, cls.store,
                                    web_dir=REPO_ROOT / "web",
                                    host="127.0.0.1", port=0)
        cls.api_port = cls.api_srv.server_address[1]
        threading.Thread(target=cls.api_srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for srv in (cls.api_srv, cls.collector_srv, cls.ollama_srv,
                    cls.vllm_srv, cls.openai_srv):
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        cls.poller.stop()
        cls.store.close()
        if cls._old_token is None:
            os.environ.pop(TOKEN_ENV, None)
        else:
            os.environ[TOKEN_ENV] = cls._old_token
        cls._tmp.cleanup()

    # -- helpers -------------------------------------------------------------
    def _url(self, path):
        return "http://127.0.0.1:%d%s" % (self.api_port, path)

    def _fetch(self, path, method="GET"):
        req = urllib.request.Request(self._url(path), method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers, r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.headers, e.read().decode("utf-8")
            finally:
                e.close()

    def _fetch_json(self, path, method="GET"):
        status, headers, body = self._fetch(path, method)
        return status, json.loads(body)

    def _state(self):
        return self.poller.get_state()

    # -- node collector (real) -------------------------------------------------
    def test_node_online_from_real_collector(self):
        node = self._state()["nodes"]["test-node"]
        self.assertTrue(node["online"])
        self.assertIsNone(node["error"])
        self.assertIsInstance(node["gpus"], list)  # nvidia-smi may be absent
        self.assertIsInstance(node["cpu"]["usage_pct"], (int, float))
        self.assertGreater(node["memory"]["total_bytes"], 0)
        self.assertIsInstance(node["quality"], dict)
        self.assertIn("cpu.usage_pct", node["quality"])
        self.assertIn("memory.usage_pct", node["quality"])
        self.assertIsInstance(node["latency_ms"], (int, float))

    # -- endpoints (real adapters) ----------------------------------------------
    def test_ollama_endpoint(self):
        ep = self._state()["endpoints"]["ollama-main"]
        self.assertTrue(ep["reachable"])
        self.assertEqual(ep["detected_engine"], "ollama")
        loaded = {m["id"]: m for m in ep["models_loaded"]}
        self.assertIn("llama3.2:3b", loaded)
        self.assertEqual(loaded["llama3.2:3b"]["state"], "loaded")
        self.assertEqual(len(ep["models_available"]), 2)
        by_id = {m["id"]: m for m in ep["models_available"]}
        self.assertEqual(by_id["llama3.2:3b"]["quantization"], "Q4_K_M")
        self.assertEqual(ep["quality"]["models.quantization"], "measured")
        # Ollama exposes no request/token metrics.
        self.assertIsNone(ep["requests"]["active"])
        self.assertIsNone(ep["tokens"]["total_generation"])

    def test_vllm_endpoint(self):
        ep = self._state()["endpoints"]["vllm-main"]
        self.assertTrue(ep["reachable"])
        self.assertEqual(ep["detected_engine"], "vllm")
        self.assertEqual(ep["requests"]["active"], 2)
        self.assertEqual(ep["requests"]["queued"], 1)
        self.assertGreaterEqual(ep["tokens"]["total_generation"], 1120.0)
        self.assertGreaterEqual(ep["tokens"]["total_prompt"], 2800.0)
        self.assertAlmostEqual(ep["metrics"]["kv_cache_usage"], 42.0, places=6)
        self.assertIn("mock-llm", [m["id"] for m in ep["models_loaded"]])

    def test_vllm_generation_per_sec_estimated_after_second_poll(self):
        ep = self._state()["endpoints"]["vllm-main"]
        # The vLLM adapter leaves rates null (Prometheus counters only); the
        # poller estimates positive rates from incrementing deltas on poll 2.
        self.assertIsNotNone(ep["tokens"]["generation_per_sec"])
        self.assertGreater(ep["tokens"]["generation_per_sec"], 0.0)
        self.assertEqual(ep["quality"]["tokens.generation_per_sec"], "estimated")
        self.assertIsNotNone(ep["tokens"]["prompt_per_sec"])
        self.assertGreater(ep["tokens"]["prompt_per_sec"], 0.0)
        self.assertEqual(ep["quality"]["tokens.prompt_per_sec"], "estimated")

    def test_generic_openai_endpoint(self):
        ep = self._state()["endpoints"]["generic-openai"]
        self.assertTrue(ep["reachable"])
        self.assertEqual(ep["engine"], "openai")
        self.assertEqual(ep["detected_engine"], "openai")
        self.assertIn("mock-llm", [m["id"] for m in ep["models_available"]])
        self.assertIsNone(ep["requests"]["active"])  # no /metrics on the mock

    def test_unreachable_llamacpp_endpoint(self):
        ep = self._state()["endpoints"]["llama-cpp-missing"]
        self.assertFalse(ep["reachable"])
        self.assertTrue(ep["error"])
        for v in ep["quality"].values():
            self.assertEqual(v, "unavailable")

    # -- history store ------------------------------------------------------------
    def test_history_has_node_samples(self):
        pts = self.store.query_history("node", "test-node", "memory.usage_pct",
                                       0, int(time.time()) + 60)
        self.assertGreaterEqual(len(pts), 1)
        expected_q = "measured" if os.name == "nt" else "estimated"
        self.assertEqual(pts[0]["q"], expected_q)

    def test_history_has_estimated_rate_samples(self):
        pts = self.store.query_history("endpoint", "vllm-main",
                                       "tokens.generation_per_sec",
                                       0, int(time.time()) + 60)
        self.assertGreaterEqual(len(pts), 1)
        self.assertEqual(pts[0]["q"], "estimated")

    # -- HTTP API -----------------------------------------------------------------
    def test_health_route(self):
        status, data = self._fetch_json("/api/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["history_enabled"])
        self.assertIsInstance(data["last_poll_age_s"], (int, float))

    def test_overview_route(self):
        status, data = self._fetch_json("/api/v1/overview")
        self.assertEqual(status, 200)
        self.assertEqual(data["status"], "degraded")  # llama-cpp-missing is down
        s = data["summary"]
        self.assertEqual(s["nodes"], {"total": 1, "online": 1})
        self.assertEqual(s["endpoints"], {"total": 4, "healthy": 3})
        self.assertGreaterEqual(s["models"]["loaded"], 2)  # llama3.2:3b + mock-llm
        self.assertEqual(s["requests"]["active"], 2)  # only vLLM reports numeric
        self.assertIs(type(s["requests"]["active"]), int)
        eps = {e["id"]: e for e in data["endpoints"]}
        self.assertEqual(len(eps), 4)
        for ep in eps.values():
            self.assertNotIn("models_available", ep)
            self.assertIn("models_available_count", ep)
        self.assertEqual(eps["ollama-main"]["models_available_count"], 2)
        self.assertEqual(eps["vllm-main"]["models_available_count"], 1)

    def test_nodes_route(self):
        status, data = self._fetch_json("/api/v1/nodes/test-node")
        self.assertEqual(status, 200)
        self.assertTrue(data["node"]["online"])
        # Only endpoints bound to the node appear (generic-openai is unbound).
        self.assertEqual([e["id"] for e in data["endpoints"]],
                         ["ollama-main", "vllm-main"])

    def test_endpoint_detail_route(self):
        status, data = self._fetch_json("/api/v1/endpoints/vllm-main")
        self.assertEqual(status, 200)
        self.assertIn("mock-llm", [m["id"] for m in data["endpoint"]["models_available"]])

    def test_models_route(self):
        status, data = self._fetch_json("/api/v1/models")
        self.assertEqual(status, 200)
        models = {m["id"]: m for m in data["models"]}
        self.assertIn("llama3.2:3b", models)
        self.assertIn("mock-llm", models)
        self.assertTrue(models["llama3.2:3b"]["loaded"])
        self.assertTrue(models["mock-llm"]["loaded"])

    def test_history_routes(self):
        status, data = self._fetch_json(
            "/api/v1/history?target=node:test-node&metric=memory.usage_pct&window=3600")
        self.assertEqual(status, 200)
        self.assertGreater(len(data["points"]), 0)

        status, data = self._fetch_json(
            "/api/v1/history?target=endpoint:vllm-main&metric=tokens.generation_per_sec")
        self.assertEqual(status, 200)
        self.assertGreater(len(data["points"]), 0)
        self.assertEqual(data["points"][0]["q"], "estimated")

        status, _ = self._fetch_json(
            "/api/v1/history?target=node:nope&metric=cpu.usage_pct")
        self.assertEqual(status, 400)
        status, _ = self._fetch_json(
            "/api/v1/history?target=node:test-node&metric=cpu.bogus")
        self.assertEqual(status, 400)

    def test_events_route_lists_unreachable(self):
        status, data = self._fetch_json("/api/v1/events?limit=50")
        self.assertEqual(status, 200)
        unreach = [e for e in data["events"] if e["kind"] == "endpoint.unreachable"]
        self.assertTrue(any(e["target_id"] == "llama-cpp-missing" for e in unreach))

    def test_static_routes(self):
        status, headers, body = self._fetch("/")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Content-Type", "").startswith("text/html"))
        self.assertIn("InfraMGT", body)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertTrue(headers.get("Content-Security-Policy"))
        self.assertEqual(headers.get("Cache-Control"), "no-cache")
        for path, ctype in (("/app.js", "text/javascript"),
                            ("/styles.css", "text/css")):
            status, headers, _ = self._fetch(path)
            self.assertEqual(status, 200, path)
            self.assertTrue(headers.get("Content-Type", "").startswith(ctype), path)
            self.assertEqual(headers.get("Cache-Control"), "no-cache", path)

    def test_post_is_read_only(self):
        status, data = self._fetch_json("/api/v1/overview", method="POST")
        self.assertEqual(status, 405)
        self.assertEqual(data, {"error": "read-only"})

    def test_sse_stream_immediate_state(self):
        # The server pushes an initial state event on connect (no poller
        # thread needed): read it, then close.
        req = urllib.request.Request(self._url("/api/v1/stream"))
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.headers.get("Content-Type"), "text/event-stream")
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            event = None
            payload = None
            for _ in range(10):
                line = r.readline().decode("utf-8").strip()
                if line.startswith("event:"):
                    event = line.split(":", 1)[1].strip()
                elif line.startswith("data:") and event == "state":
                    payload = json.loads(line[len("data:"):])
                    break
        self.assertEqual(event, "state")
        self.assertIsInstance(payload, dict)
        self.assertIn("summary", payload)
        self.assertIn("status", payload)


if __name__ == "__main__":
    unittest.main()
