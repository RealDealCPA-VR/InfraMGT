"""Tests for the InfraMGT inference-engine adapters (stdlib only).

Runnable with: python tests/test_adapters.py -v   (or: py tests/test_adapters.py -v)

A threaded mock HTTP server on 127.0.0.1:0 serves fixture routes per test;
each server records (path, Authorization) for every request it receives so
tests can assert exactly which endpoints were probed and where the bearer
token was sent.
"""

import json
import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from inframgt import adapters  # noqa: E402

ALL_QUALITY_PATHS = (
    "requests.active", "requests.queued", "requests.max_concurrency",
    "requests.total_completed", "requests.failed",
    "tokens.prompt_per_sec", "tokens.generation_per_sec",
    "tokens.total_prompt", "tokens.total_generation",
    "metrics.gpu_memory_used_bytes", "metrics.gpu_utilization_pct",
    "metrics.memory_used_bytes", "metrics.kv_cache_usage",
    "models.quantization", "models.context_length",
)

EXPECTED_KEYS = {
    "id", "name", "engine", "detected_engine", "base_url", "nodes",
    "reachable", "error", "latency_ms", "last_seen", "capabilities",
    "models_loaded", "models_available", "requests", "tokens", "metrics",
    "quality", "notes",
}

# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

OLLAMA_TAGS = {
    "models": [
        {"name": "llama3.2:8b-q4_K_M", "model": "llama3.2:8b-q4_K_M", "size": 4800000000,
         "details": {"quantization_level": "Q4_K_M", "parameter_size": "8B",
                     "family": "llama"}},
        {"name": "qwen2.5:14b-instruct-q8_0", "size": 9000000000,
         "details": {"quantization_level": "Q8_0", "parameter_size": "14B"}},
    ]
}

OLLAMA_PS = {
    "models": [
        {"name": "llama3.2:8b-q4_K_M", "model": "llama3.2:8b-q4_K_M",
         "size": 4800000000, "size_vram": 1200000000,
         "expires_at": "2026-12-16T10:00:00Z"},
    ]
}

OLLAMA_VERSION = {"version": "0.5.4"}

VLLM_MODELS = {
    "data": [{"id": "meta-llama/Llama-3.1-8B", "max_model_len": 8192,
              "quantization": "fp8", "owned_by": "vllm"}]
}

VLLM_METRICS = (
    "# HELP vllm:num_requests_running Number of requests currently running\n"
    "# TYPE vllm:num_requests_running gauge\n"
    'vllm:num_requests_running{engine="0",model_name="meta-llama/Llama-3.1-8B"} 2.0\n'
    "# TYPE vllm:num_requests_waiting gauge\n"
    'vllm:num_requests_waiting{engine="0"} 1.0\n'
    "# TYPE vllm:gpu_cache_usage_perc gauge\n"
    'vllm:gpu_cache_usage_perc{engine="0"} 0.42\n'
    "# TYPE vllm:gpu_memory_usage_bytes gauge\n"
    'vllm:gpu_memory_usage_bytes{engine="0"} 12000000000.0\n'
    "# TYPE vllm:generation_tokens_total counter\n"
    "vllm:generation_tokens_total 1500.0\n"
    "# TYPE vllm:prompt_tokens_total counter\n"
    "vllm:prompt_tokens_total 3000.0\n"
    "# TYPE vllm:request_success_total counter\n"
    'vllm:request_success_total{engine="0"} 42.0\n'
    'vllm:request_success_total{engine="1"} 8.0\n'
)

LLAMACPP_METRICS = (
    "# TYPE llamacpp:prompt_tokens_total counter\n"
    "llamacpp:prompt_tokens_total 100\n"
    "# TYPE llamacpp:tokens_predicted_total counter\n"
    "llamacpp:tokens_predicted_total 50\n"
    "# TYPE llamacpp:prompt_tokens_seconds gauge\n"
    "llamacpp:prompt_tokens_seconds 12.5\n"
    "# TYPE llamacpp:tokens_predicted_seconds gauge\n"
    "llamacpp:tokens_predicted_seconds 3.25\n"
)

LLAMACPP_PROPS = {
    "default_generation_settings": {"n_ctx": 4096},
    "total_slots": 2,
    "model_path": "/models/model.Q4_K_M.gguf",
}

LLAMACPP_MODELS = {"data": [{"id": "model.Q4_K_M.gguf"}]}

LLAMACPP_SLOTS = [{"id": 0, "state": 1}, {"id": 1, "state": 0}]

OPENAI_MODELS = {"data": [{"id": "llama3.1:latest"}]}


# ---------------------------------------------------------------------------
# fixture server
# ---------------------------------------------------------------------------

def _fixture(routes):
    """Start a ThreadingHTTPServer serving `routes` ({path: (status, body)}).
    A str body is served raw (text/plain), a dict/list as JSON. Returns
    (server, served) where served collects (path, Authorization header)."""
    served = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            served.append((path, self.headers.get("Authorization")))
            route = routes.get(path)
            if route is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status, body = route
            if isinstance(body, str):
                data = body.encode("utf-8")
                ctype = "text/plain"
            else:
                data = json.dumps(body).encode("utf-8")
                ctype = "application/json"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, served


def _base(server):
    return "http://127.0.0.1:%d" % server.server_address[1]


def _endpoint(base, engine="auto", detected=None, api_key=None):
    return {"id": "ep1", "name": "EP One", "engine": engine, "base_url": base,
            "api_key": api_key, "nodes": ["node-a"], "timeout_s": 4.0,
            "detected_engine": detected}


def _paths(served):
    return [p for p, _ in served]


class AdapterTestBase(unittest.TestCase):
    def serve(self, routes):
        server, served = _fixture(routes)
        # LIFO cleanup: shutdown() first, then server_close().
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, served

    def assert_quality_unavailable(self, result, paths=ALL_QUALITY_PATHS):
        for path in paths:
            self.assertEqual(result["quality"][path], "unavailable", path)


# ---------------------------------------------------------------------------
# Prometheus parser
# ---------------------------------------------------------------------------

class TestPrometheusParser(unittest.TestCase):
    def test_labels_multiple_series_nan_inf_comments(self):
        text = (
            "# HELP vllm:generation_tokens_total Generated tokens\n"
            "# TYPE vllm:generation_tokens_total counter\n"
            'vllm:generation_tokens_total{model_name="a"} 100\n'
            'vllm:generation_tokens_total{model_name="b"} 250\n'
            'vllm:num_requests_running{engine="0"} 2.0\n'
            'vllm:num_requests_running{engine="1"} 3.0\n'
            'weird_metric{note="two words"} 5\n'
            "bad_metric NaN\n"
            "inf_metric +Inf\n"
            "neg_inf -Inf\n"
            "# a comment line\n"
            "\n"
        )
        parsed = adapters._parse_prometheus(text)
        self.assertEqual(parsed["vllm:generation_tokens_total"], 350.0)
        self.assertEqual(parsed["vllm:num_requests_running"], 5.0)
        self.assertEqual(parsed["weird_metric"], 5.0)
        self.assertNotIn("bad_metric", parsed)
        self.assertNotIn("inf_metric", parsed)
        self.assertNotIn("neg_inf", parsed)

    def test_garbage_lines_ignored(self):
        parsed = adapters._parse_prometheus("not a metric line\n\x00\n")
        self.assertEqual(parsed, {})
        self.assertEqual(adapters._parse_prometheus(None), {})


# ---------------------------------------------------------------------------
# name inference
# ---------------------------------------------------------------------------

class TestNameInference(unittest.TestCase):
    def test_quantization(self):
        self.assertEqual(adapters._infer_quant_from_name("model.Q4_K_M.gguf"), "Q4_K_M")
        self.assertEqual(adapters._infer_quant_from_name("llama-3-8b-instruct-q8_0.gguf"), "Q8_0")
        self.assertEqual(adapters._infer_quant_from_name("some-model-fp16"), "FP16")
        self.assertEqual(adapters._infer_quant_from_name("mlx-model-4bit"), "4BIT")
        self.assertEqual(adapters._infer_quant_from_name("m.IQ4_XS.gguf"), "IQ4_XS")
        self.assertIsNone(adapters._infer_quant_from_name("gpt-4o-mini"))
        self.assertIsNone(adapters._infer_quant_from_name(""))

    def test_context_length(self):
        self.assertEqual(adapters._infer_ctx_from_name("model-32k-Q4_K_M"), 32768)
        self.assertEqual(adapters._infer_ctx_from_name("llama-131072"), 131072)
        self.assertEqual(adapters._infer_ctx_from_name("m-8k"), 8192)
        self.assertIsNone(adapters._infer_ctx_from_name("llama-3-8b"))
        self.assertIsNone(adapters._infer_ctx_from_name("Qwen2.5-72B"))


# ---------------------------------------------------------------------------
# ollama
# ---------------------------------------------------------------------------

class TestOllamaAdapter(AdapterTestBase):
    def test_ollama_snapshot(self):
        server, _ = self.serve({
            "/api/version": (200, OLLAMA_VERSION),
            "/api/tags": (200, OLLAMA_TAGS),
            "/api/ps": (200, OLLAMA_PS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="ollama"), 4.0)
        self.assertEqual(set(result.keys()), EXPECTED_KEYS)
        self.assertTrue(result["reachable"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["engine"], "ollama")
        self.assertEqual(result["detected_engine"], "ollama")
        self.assertIsNotNone(result["latency_ms"])
        self.assertTrue(result["last_seen"].endswith("Z"))
        self.assertEqual(result["nodes"], ["node-a"])
        self.assertEqual(len(result["models_available"]), 2)
        self.assertEqual(len(result["models_loaded"]), 1)
        loaded = result["models_loaded"][0]
        self.assertEqual(loaded["state"], "loaded")
        self.assertEqual(loaded["id"], "llama3.2:8b-q4_K_M")
        self.assertEqual(loaded["quantization"], "Q4_K_M")
        self.assertEqual(loaded["size_bytes"], 1200000000)
        self.assertEqual(result["quality"]["models.quantization"], "measured")
        self.assertIsNone(result["requests"]["active"])
        self.assertEqual(result["quality"]["requests.active"], "unavailable")
        self.assertIsNone(result["tokens"]["total_generation"])
        self.assertIn("models.available", result["capabilities"])
        self.assertIn("models.loaded", result["capabilities"])

    def test_ollama_ps_down_still_reachable(self):
        server, _ = self.serve({
            "/api/version": (200, OLLAMA_VERSION),
            "/api/tags": (200, OLLAMA_TAGS),
            "/api/ps": (500, "server error"),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="ollama"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["models_loaded"], [])
        self.assertNotIn("models.loaded", result["capabilities"])


# ---------------------------------------------------------------------------
# vllm
# ---------------------------------------------------------------------------

class TestVLLMAdapter(AdapterTestBase):
    def test_vllm_snapshot(self):
        server, _ = self.serve({
            "/v1/models": (200, VLLM_MODELS),
            "/metrics": (200, VLLM_METRICS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="vllm"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["engine"], "vllm")
        self.assertEqual(result["detected_engine"], "vllm")
        self.assertEqual(result["requests"]["active"], 2.0)
        self.assertEqual(result["requests"]["queued"], 1.0)
        self.assertEqual(result["requests"]["total_completed"], 50.0)
        self.assertIsNone(result["requests"]["failed"])
        self.assertEqual(result["tokens"]["total_generation"], 1500.0)
        self.assertEqual(result["tokens"]["total_prompt"], 3000.0)
        self.assertAlmostEqual(result["metrics"]["kv_cache_usage"], 42.0, places=6)
        self.assertEqual(result["metrics"]["gpu_memory_used_bytes"], 12000000000.0)
        for path in ("requests.active", "requests.queued", "requests.total_completed",
                     "tokens.total_prompt", "tokens.total_generation",
                     "metrics.kv_cache_usage", "metrics.gpu_memory_used_bytes"):
            self.assertEqual(result["quality"][path], "measured", path)
        self.assertEqual(result["quality"]["requests.failed"], "unavailable")
        self.assertEqual(len(result["models_loaded"]), 1)
        self.assertEqual(result["models_loaded"][0]["state"], "loaded")
        self.assertEqual(result["models_loaded"][0]["context_length"], 8192)
        self.assertEqual(result["models_available"][0]["quantization"], "fp8")
        self.assertEqual(result["quality"]["models.context_length"], "measured")
        self.assertIn("requests", result["capabilities"])
        self.assertIn("tokens", result["capabilities"])
        self.assertIn("metrics.kv_cache", result["capabilities"])

    def test_vllm_metrics_down_models_available_only(self):
        server, _ = self.serve({
            "/v1/models": (200, VLLM_MODELS),
            "/metrics": (404, "nope"),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="vllm"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["models_loaded"], [])
        self.assertEqual(len(result["models_available"]), 1)
        self.assertNotIn("state", result["models_available"][0])
        self.assertEqual(result["requests"]["active"], None)
        self.assertEqual(result["tokens"]["total_prompt"], None)
        self.assertEqual(result["metrics"]["kv_cache_usage"], None)
        for path in ("requests.active", "tokens.total_prompt", "metrics.kv_cache_usage"):
            self.assertEqual(result["quality"][path], "unavailable", path)


# ---------------------------------------------------------------------------
# llama.cpp
# ---------------------------------------------------------------------------

class TestLlamaCppAdapter(AdapterTestBase):
    def test_llamacpp_snapshot(self):
        server, _ = self.serve({
            "/health": (200, {"status": "ok"}),
            "/props": (200, LLAMACPP_PROPS),
            "/v1/models": (200, LLAMACPP_MODELS),
            "/slots": (200, LLAMACPP_SLOTS),
            "/metrics": (200, LLAMACPP_METRICS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="llamacpp"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["engine"], "llamacpp")
        self.assertEqual(result["detected_engine"], "llamacpp")
        self.assertEqual(result["requests"]["active"], 1)
        self.assertEqual(result["requests"]["max_concurrency"], 2)
        self.assertIsNone(result["requests"]["queued"])
        self.assertEqual(result["quality"]["requests.active"], "measured")
        self.assertEqual(len(result["models_loaded"]), 1)
        loaded = result["models_loaded"][0]
        self.assertEqual(loaded["state"], "loaded")
        self.assertEqual(loaded["id"], "model.Q4_K_M.gguf")
        self.assertEqual(loaded["quantization"], "Q4_K_M")
        self.assertEqual(loaded["context_length"], 4096)
        self.assertEqual(result["quality"]["models.quantization"], "estimated")
        self.assertEqual(result["quality"]["models.context_length"], "measured")
        self.assertEqual(result["tokens"]["total_prompt"], 100.0)
        self.assertEqual(result["tokens"]["total_generation"], 50.0)
        self.assertEqual(result["tokens"]["prompt_per_sec"], 12.5)
        self.assertEqual(result["tokens"]["generation_per_sec"], 3.25)

    def test_llamacpp_without_optional_probes(self):
        server, _ = self.serve({
            "/v1/models": (200, LLAMACPP_MODELS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="llamacpp"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["requests"]["active"], None)
        self.assertEqual(result["quality"]["requests.active"], "unavailable")
        self.assertEqual(len(result["models_loaded"]), 1)
        self.assertEqual(result["models_loaded"][0]["quantization"], "Q4_K_M")
        self.assertEqual(result["quality"]["models.quantization"], "estimated")


# ---------------------------------------------------------------------------
# generic OpenAI-compatible
# ---------------------------------------------------------------------------

class TestOpenAICompatibleAdapter(AdapterTestBase):
    def test_minimal_models_only(self):
        server, _ = self.serve({
            "/v1/models": (200, OPENAI_MODELS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="openai"), 4.0)
        self.assertEqual(set(result.keys()), EXPECTED_KEYS)
        self.assertTrue(result["reachable"])
        self.assertIsNone(result["error"])
        self.assertEqual(result["detected_engine"], "openai")
        self.assertIn("models.available", result["capabilities"])
        self.assertEqual(len(result["models_available"]), 1)
        self.assertEqual(result["models_available"][0]["id"], "llama3.1:latest")
        self.assertEqual(result["models_loaded"], [])
        for section in ("requests", "tokens", "metrics"):
            for key, value in result[section].items():
                self.assertIsNone(value, (section, key))
        self.assert_quality_unavailable(result)

    def test_probe_404s_do_not_break_reachability(self):
        server, served = self.serve({
            "/v1/models": (200, OPENAI_MODELS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="openai"), 4.0)
        self.assertTrue(result["reachable"])
        # /metrics and /health were probed and 404'd without harm.
        self.assertIn("/metrics", _paths(served))
        self.assertIn("/health", _paths(served))


# ---------------------------------------------------------------------------
# auto-detection
# ---------------------------------------------------------------------------

class TestAutoDetection(AdapterTestBase):
    def ollama_routes(self):
        return {"/api/version": (200, OLLAMA_VERSION), "/api/tags": (200, OLLAMA_TAGS),
                "/api/ps": (200, OLLAMA_PS)}

    def test_auto_ollama(self):
        server, _ = self.serve(self.ollama_routes())
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["engine"], "auto")
        self.assertEqual(result["detected_engine"], "ollama")
        self.assertEqual(len(result["models_available"]), 2)

    def test_auto_vllm(self):
        server, _ = self.serve({"/v1/models": (200, VLLM_MODELS), "/metrics": (200, VLLM_METRICS)})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "vllm")
        self.assertEqual(result["requests"]["active"], 2.0)

    def test_auto_llamacpp(self):
        server, _ = self.serve({
            "/health": (200, {"status": "ok"}),
            "/props": (200, LLAMACPP_PROPS),
            "/v1/models": (200, LLAMACPP_MODELS),
            "/slots": (200, LLAMACPP_SLOTS),
            "/metrics": (200, LLAMACPP_METRICS),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "llamacpp")
        self.assertEqual(result["requests"]["active"], 1)

    def test_auto_openai(self):
        server, _ = self.serve({"/v1/models": (200, {"data": [{"id": "plain-model"}]})})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "openai")
        self.assertEqual(len(result["models_available"]), 1)

    def test_auto_sniffs_omlx_from_model_metadata(self):
        payload = {"data": [{"id": "m1", "owned_by": "omlx-server"}]}
        server, _ = self.serve({"/v1/models": (200, payload)})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertEqual(result["detected_engine"], "omlx")

    def test_auto_no_match(self):
        server, _ = self.serve({})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertFalse(result["reachable"])
        self.assertIsNone(result["detected_engine"])
        self.assertTrue(result["error"])
        self.assert_quality_unavailable(result)

    def test_detected_engine_short_circuits_probes(self):
        server, served = self.serve(self.ollama_routes())
        result = adapters.fetch_snapshot(
            _endpoint(_base(server), engine="auto", detected="vllm"), 4.0)
        self.assertEqual(result["detected_engine"], "vllm")
        self.assertFalse(result["reachable"])
        self.assertEqual(result["error"], "HTTP 404")
        # No ollama probes were issued: the cached detection dispatched to
        # the vllm adapter directly (which only hit /v1/models).
        self.assertNotIn("/api/tags", _paths(served))
        self.assertNotIn("/api/ps", _paths(served))
        self.assertNotIn("/api/version", _paths(served))
        self.assertEqual(_paths(served), ["/v1/models"])


# ---------------------------------------------------------------------------
# unreachable targets, key safety, robustness
# ---------------------------------------------------------------------------

class TestUnreachableAndSafety(AdapterTestBase):
    def _closed_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def test_unreachable_closed_port(self):
        port = self._closed_port()
        result = adapters.fetch_snapshot(
            _endpoint("http://127.0.0.1:%d" % port, engine="vllm"), 2.0)
        self.assertFalse(result["reachable"])
        self.assertTrue(result["error"])
        self.assertIsNone(result["latency_ms"])
        self.assertIsNone(result["last_seen"])
        self.assertEqual(result["models_loaded"], [])
        self.assertEqual(result["models_available"], [])
        for section in ("requests", "tokens", "metrics"):
            for value in result[section].values():
                self.assertIsNone(value)
        self.assert_quality_unavailable(result)
        self.assertEqual(set(result.keys()), EXPECTED_KEYS)

    def test_no_api_key_leak(self):
        port = self._closed_port()
        result = adapters.fetch_snapshot(
            _endpoint("http://127.0.0.1:%d" % port, engine="vllm",
                      api_key="supersecret"), 2.0)
        self.assertFalse(result["reachable"])
        self.assertNotIn("supersecret", json.dumps(result))

        server, served = self.serve({
            "/v1/models": (200, VLLM_MODELS),
            "/metrics": (200, VLLM_METRICS),
        })
        result = adapters.fetch_snapshot(
            _endpoint(_base(server), engine="vllm", api_key="supersecret"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertNotIn("supersecret", json.dumps(result))
        # The bearer token went to the configured origin and nowhere else.
        self.assertIn("Bearer supersecret", {a for _, a in served})

    def test_never_raises_on_garbage_input(self):
        result = adapters.fetch_snapshot({}, 1.0)
        self.assertFalse(result["reachable"])
        self.assertEqual(set(result.keys()), EXPECTED_KEYS)
        self.assert_quality_unavailable(result)

        result = adapters.fetch_snapshot(
            {"engine": "vllm", "base_url": None, "api_key": "supersecret"}, 1.0)
        self.assertFalse(result["reachable"])
        self.assertNotIn("supersecret", json.dumps(result))

        result = adapters.fetch_snapshot({"engine": 12, "base_url": ""}, "not-a-timeout")
        self.assertFalse(result["reachable"])

    def test_unreachable_auto_reports_first_error(self):
        port = self._closed_port()
        result = adapters.fetch_snapshot(
            _endpoint("http://127.0.0.1:%d" % port, engine="auto"), 2.0)
        self.assertFalse(result["reachable"])
        self.assertTrue(result["error"])
        self.assertIsNone(result["detected_engine"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
