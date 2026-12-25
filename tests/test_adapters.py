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
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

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
    """Start a ThreadingHTTPServer serving `routes` ({path: (status, body)} or
    (status, body, extra_headers) or callable(handler) -> tuple).
    A str body is served raw (text/plain), a dict/list as JSON, a bytes body
    raw as application/json (for non-UTF-8 garbage). Returns (server, served)
    where served collects (path, Authorization header)."""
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
            if callable(route):
                route = route(self)
            extra_headers = {}
            if len(route) == 3:
                status, body, extra_headers = route
            else:
                status, body = route
            if isinstance(body, str):
                data = body.encode("utf-8")
                ctype = "text/plain"
            elif isinstance(body, bytes):
                data = body
                ctype = "application/json"
            else:
                data = json.dumps(body).encode("utf-8")
                ctype = "application/json"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            for k, v in extra_headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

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
# Prometheus parser & suffix matching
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

    def test_optional_trailing_timestamps_parsed(self):
        text = (
            'vllm:num_requests_running{engine="0"} 3.0 1700000000000\n'
            "vllm:prompt_tokens_total 4200 1700000000\n"
            'vllm:kv_cache_usage_perc{engine="0"} 0.55 1700000000000\n'
        )
        parsed = adapters._parse_prometheus(text)
        self.assertEqual(parsed["vllm:num_requests_running"], 3.0)
        self.assertEqual(parsed["vllm:prompt_tokens_total"], 4200.0)
        self.assertAlmostEqual(parsed["vllm:kv_cache_usage_perc"], 0.55, places=6)

    def test_ratio_gauges_averaged_not_summed_across_series(self):
        text = (
            'vllm:gpu_cache_usage_perc{engine="0"} 0.6\n'
            'vllm:gpu_cache_usage_perc{engine="1"} 0.6\n'
            'vllm:kv_cache_usage_perc{engine="0"} 0.4\n'
            'vllm:kv_cache_usage_perc{engine="1"} 0.8\n'
            'tensorfold_gpu_utilization{gpu="0"} 0.5\n'
            'tensorfold_gpu_utilization{gpu="1"} 0.7\n'
        )
        parsed = adapters._parse_prometheus(text)
        self.assertAlmostEqual(parsed["vllm:gpu_cache_usage_perc"], 0.6, places=6)
        self.assertAlmostEqual(parsed["vllm:kv_cache_usage_perc"], 0.6, places=6)
        self.assertAlmostEqual(parsed["tensorfold_gpu_utilization"], 0.6, places=6)
        # Verify end-to-end percentage conversion produces 60.0%, not 1.2%.
        inner = adapters._blank_inner()
        adapters._apply_suffix_metrics(inner, parsed, adapters._VLLM_SUFFIXES)
        self.assertAlmostEqual(inner["metrics"]["kv_cache_usage"], 60.0, places=6)

    def test_suffix_priority_and_token_boundary(self):
        # prefix_cache_prompt_tokens_total listed BEFORE prompt_tokens_total
        # must NOT hijack prompt_tokens_total.
        parsed = adapters._parse_prometheus(
            "vllm:prefix_cache_prompt_tokens_total 9999\n"
            "vllm:prompt_tokens_total 3000\n"
        )
        inner = adapters._blank_inner()
        adapters._apply_suffix_metrics(inner, parsed, adapters._VLLM_SUFFIXES)
        self.assertEqual(inner["tokens"]["total_prompt"], 3000.0)

        # Even if ONLY prefix_cache_prompt_tokens_total is present, it must not match.
        parsed_only_prefix = adapters._parse_prometheus(
            "vllm:prefix_cache_prompt_tokens_total 9999\n"
            "prefix_cache_prompt_tokens_total 8888\n"
        )
        inner2 = adapters._blank_inner()
        adapters._apply_suffix_metrics(inner2, parsed_only_prefix, adapters._VLLM_SUFFIXES)
        self.assertIsNone(inner2["tokens"]["total_prompt"])

        # Outer loop over suffixes: more specific suffix listed earlier in table
        # wins even when the less-specific metric appears first in parsed dict.
        parsed_order = {
            "tensorfold_gpu_utilization": 0.25,
            "tensorfold_gpu_utilization_pct": 75.0,
        }
        inner3 = adapters._blank_inner()
        adapters._apply_suffix_metrics(inner3, parsed_order, adapters._TENSORFOLD_SUFFIXES)
        self.assertEqual(inner3["metrics"]["gpu_utilization_pct"], 75.0)

    def test_to_pct_fraction_and_passthrough(self):
        self.assertIsNone(adapters._to_pct(None))
        self.assertEqual(adapters._to_pct(0.0), 0.0)
        self.assertEqual(adapters._to_pct(0.42), 42.0)
        self.assertEqual(adapters._to_pct(1.0), 100.0)
        self.assertEqual(adapters._to_pct(42.5), 42.5)
        self.assertEqual(adapters._to_pct(99.95), 99.95)

    def test_garbage_lines_ignored(self):
        parsed = adapters._parse_prometheus("not a metric line\nfoo 123 bar\n\x00\n")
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
        # Colon and slash boundaries
        self.assertEqual(adapters._infer_quant_from_name("llama3:q4_k_m"), "Q4_K_M")
        self.assertEqual(adapters._infer_quant_from_name("model-q4_k_m:latest"), "Q4_K_M")
        self.assertEqual(adapters._infer_quant_from_name("Qwen-Q4_K_M/model.gguf"), "Q4_K_M")
        self.assertIsNone(adapters._infer_quant_from_name("gpt-4o-mini"))
        self.assertIsNone(adapters._infer_quant_from_name(""))

    def test_context_length(self):
        self.assertEqual(adapters._infer_ctx_from_name("model-32k-Q4_K_M"), 32768)
        self.assertEqual(adapters._infer_ctx_from_name("llama-131072"), 131072)
        self.assertEqual(adapters._infer_ctx_from_name("m-8k"), 8192)
        self.assertIsNone(adapters._infer_ctx_from_name("llama-3-8b"))
        self.assertIsNone(adapters._infer_ctx_from_name("Qwen2.5-72B"))
        # False positives tightened: 0k and arbitrary decimal thousands rejected
        self.assertIsNone(adapters._infer_ctx_from_name("model-0k"))
        self.assertIsNone(adapters._infer_ctx_from_name("model-3000"))
        self.assertIsNone(adapters._infer_ctx_from_name("model-4000"))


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

    def test_ollama_ps_idle_empty_still_has_models_loaded_capability(self):
        server, _ = self.serve({
            "/api/version": (200, OLLAMA_VERSION),
            "/api/tags": (200, OLLAMA_TAGS),
            "/api/ps": (200, {"models": []}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="ollama"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["models_loaded"], [])
        self.assertIn("models.loaded", result["capabilities"])

    def test_ollama_ps_parses_details_quantization_level(self):
        server, _ = self.serve({
            "/api/tags": (200, {"models": []}),
            "/api/ps": (200, {"models": [
                {"name": "custom:latest", "size_vram": 2000,
                 "details": {"quantization_level": "Q6_K"}},
            ]}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="ollama"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(len(result["models_loaded"]), 1)
        self.assertEqual(result["models_loaded"][0]["quantization"], "Q6_K")
        self.assertEqual(result["quality"]["models.quantization"], "measured")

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
        self.assertIn("metrics", result["capabilities"])
        self.assertIn("metrics.kv_cache", result["capabilities"])

    def test_vllm_v1_kv_cache_usage_perc_multi_series(self):
        metrics_v1 = (
            'vllm:kv_cache_usage_perc{engine="0"} 0.6 1700000000000\n'
            'vllm:kv_cache_usage_perc{engine="1"} 0.6 1700000000000\n'
            'vllm:num_requests_running{engine="0"} 1\n'
            'vllm:num_requests_running{engine="1"} 2\n'
        )
        server, _ = self.serve({
            "/v1/models": (200, VLLM_MODELS),
            "/metrics": (200, metrics_v1),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="vllm"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertAlmostEqual(result["metrics"]["kv_cache_usage"], 60.0, places=6)
        self.assertEqual(result["requests"]["active"], 3.0)
        self.assertIn("metrics", result["capabilities"])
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

    def test_llamacpp_modern_is_processing_and_preserves_metadata(self):
        server, _ = self.serve({
            "/props": (200, LLAMACPP_PROPS),
            "/v1/models": (200, {"data": [
                {"id": "model.Q4_K_M.gguf", "quantization": "Q4_K_M",
                 "size_bytes": 4321000000},
            ]}),
            "/slots": (200, [
                {"id": 0, "is_processing": True},
                {"id": 1, "is_processing": False},
                {"id": 2, "is_processing": True},
            ]),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="llamacpp"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["requests"]["active"], 2)
        self.assertEqual(result["requests"]["max_concurrency"], 3)
        loaded = result["models_loaded"][0]
        self.assertEqual(loaded["quantization"], "Q4_K_M")
        self.assertEqual(loaded["size_bytes"], 4321000000)
        self.assertEqual(result["quality"]["models.quantization"], "measured")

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

    def test_llamacpp_enforces_single_deadline_budget(self):
        def slow_models(_h):
            time.sleep(0.12)
            return (200, LLAMACPP_MODELS)

        def slow_props(_h):
            time.sleep(0.25)
            return (200, LLAMACPP_PROPS)

        server, served = self.serve({
            "/v1/models": slow_models,
            "/props": slow_props,
            "/slots": slow_props,
            "/health": slow_props,
            "/metrics": slow_props,
        })
        t0 = time.monotonic()
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="llamacpp"), 0.3)
        elapsed = time.monotonic() - t0
        # /v1/models succeeds, /props exhausts remaining budget, so /slots,
        # /health and /metrics are skipped instead of running 5x timeout!
        self.assertTrue(result["reachable"])
        self.assertNotIn("/slots", _paths(served))
        self.assertNotIn("/health", _paths(served))
        self.assertNotIn("/metrics", _paths(served))
        self.assertLess(elapsed, 1.0)

    def test_can_probe_rejects_remaining_budget_below_min_probe_timeout(self):
        clock = [1000.0]
        with mock.patch.object(adapters.time, "monotonic", side_effect=lambda: clock[0]):
            deadline = adapters._Deadline(1.0)
            session = adapters._Session()
            session.data["http://127.0.0.1:8080/props"] = LLAMACPP_PROPS

            # Remaining 0.10s (> 0.05s): uncached probe allowed without clamping overrun.
            clock[0] = 1000.90
            self.assertTrue(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/slots"))
            self.assertAlmostEqual(adapters._probe_timeout(deadline), 0.10, places=6)

            # Remaining exactly 0.05s (== _MIN_PROBE_TIMEOUT_S): rejected.
            clock[0] = 1000.95
            self.assertFalse(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/slots"))

            # Remaining 0.005s (< 0.05s, e.g. early OS timer wakeup): deadline.expired()
            # is still False, yet _can_probe MUST return False so _probe_timeout never
            # clamps 0.005s up to 0.05s and overruns deadline.end.
            clock[0] = 1000.995
            self.assertFalse(deadline.expired())
            self.assertTrue(deadline.expired(min_remaining=adapters._MIN_PROBE_TIMEOUT_S))
            self.assertFalse(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/slots"))
            # Cached session hits remain allowed regardless of remaining budget.
            self.assertTrue(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/props"))

            # Explicit exhaustion forces remaining == 0.0 and rejects uncached probes
            # even with ample wall-clock time left, while preserving cached hits.
            clock[0] = 1000.20
            deadline.exhaust()
            self.assertEqual(deadline.remaining(), 0.0)
            self.assertEqual(deadline.remaining(cap=2.0), 0.0)
            self.assertTrue(deadline.expired())
            self.assertFalse(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/slots"))
            self.assertTrue(adapters._can_probe(deadline, session, "http://127.0.0.1:8080/props"))

    def test_llamacpp_early_wakeup_timeout_exhausts_deadline_and_skips_probes(self):
        # Simulate an OS early wakeup where /props raises a timeout while
        # > 0.05s still remains on the 4.0s budget: the uncapped timeout must
        # exhaust the deadline and skip /slots, /health, and /metrics.
        timeout_errors = (
            TimeoutError("timed out"),
            urllib.error.URLError(TimeoutError("timed out")),
            urllib.error.URLError("The read operation timed out"),
        )
        for err in timeout_errors:
            with self.subTest(error=repr(err)):
                probed = []

                def fake_get(url, headers=None, timeout=4.0, **_kw):
                    path = "/" + url.split("://", 1)[1].split("/", 1)[1]
                    probed.append(path)
                    if path == "/v1/models":
                        return 200, json.dumps(LLAMACPP_MODELS).encode("utf-8")
                    if path == "/props":
                        raise err
                    return 200, b"{}"

                with mock.patch.object(adapters, "safe_http_get", side_effect=fake_get):
                    result = adapters.fetch_snapshot(
                        _endpoint("http://127.0.0.1:8080", engine="llamacpp"), 4.0
                    )
                self.assertTrue(result["reachable"])
                self.assertEqual(probed, ["/v1/models", "/props"])
                self.assertNotIn("/slots", probed)
                self.assertNotIn("/health", probed)
                self.assertNotIn("/metrics", probed)

        # Non-timeout errors (e.g. HTTP 404 or 504) must NOT exhaust the deadline.
        probed_404 = []

        def fake_get_404(url, headers=None, timeout=4.0, **_kw):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            probed_404.append(path)
            if path == "/v1/models":
                return 200, json.dumps(LLAMACPP_MODELS).encode("utf-8")
            if path == "/props":
                raise adapters.HttpStatusError(404, reason="Not Found")
            if path == "/slots":
                return 200, json.dumps(LLAMACPP_SLOTS).encode("utf-8")
            if path == "/health":
                return 200, json.dumps({"status": "ok"}).encode("utf-8")
            if path == "/metrics":
                return 200, LLAMACPP_METRICS.encode("utf-8")
            raise adapters.HttpStatusError(404)

        with mock.patch.object(adapters, "safe_http_get", side_effect=fake_get_404):
            result = adapters.fetch_snapshot(
                _endpoint("http://127.0.0.1:8080", engine="llamacpp"), 4.0
            )
        self.assertTrue(result["reachable"])
        self.assertEqual(probed_404, ["/v1/models", "/props", "/slots", "/health", "/metrics"])
        self.assertEqual(result["requests"]["active"], 1)

    def test_timeout_exhaustion_across_adapters_capped_probes_and_auto_dispatch(self):
        # 1. Timeout classification excludes HTTP status errors and non-timeouts.
        self.assertTrue(adapters._is_timeout_error(TimeoutError()))
        self.assertTrue(adapters._is_timeout_error(socket.timeout("timed out")))
        self.assertTrue(adapters._is_timeout_error(urllib.error.URLError(TimeoutError())))
        self.assertTrue(adapters._is_timeout_error(urllib.error.URLError("read timeout")))
        self.assertFalse(adapters._is_timeout_error(
            adapters.HttpStatusError(504, reason="Gateway Timeout")
        ))
        self.assertFalse(adapters._is_timeout_error(
            urllib.error.HTTPError("http://127.0.0.1/x", 504, "Gateway Timeout", None, None)
        ))
        self.assertFalse(adapters._is_timeout_error(ConnectionRefusedError("refused")))

        # 2. Ollama skips /api/ps after uncapped /api/version timeout.
        ollama_probed = []

        def fake_ollama(url, headers=None, timeout=4.0, **_kw):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            ollama_probed.append(path)
            if path == "/api/tags":
                return 200, json.dumps(OLLAMA_TAGS).encode("utf-8")
            if path == "/api/version":
                raise TimeoutError("timed out")
            return 200, json.dumps(OLLAMA_PS).encode("utf-8")

        with mock.patch.object(adapters, "safe_http_get", side_effect=fake_ollama):
            res_ollama = adapters.fetch_snapshot(
                _endpoint("http://127.0.0.1:11434", engine="ollama"), 4.0
            )
        self.assertTrue(res_ollama["reachable"])
        self.assertEqual(ollama_probed, ["/api/tags", "/api/version"])

        # 3. oMLX skips /v1/models/status, /status, /health after /metrics timeout.
        omlx_probed = []

        def fake_omlx(url, headers=None, timeout=4.0, **_kw):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            omlx_probed.append(path)
            if path == "/v1/models":
                return 200, json.dumps(OPENAI_MODELS).encode("utf-8")
            if path == "/metrics":
                raise TimeoutError("timed out")
            return 200, b"{}"

        with mock.patch.object(adapters, "safe_http_get", side_effect=fake_omlx):
            res_omlx = adapters.fetch_snapshot(
                _endpoint("http://127.0.0.1:8000", engine="omlx"), 4.0
            )
        self.assertTrue(res_omlx["reachable"])
        self.assertEqual(omlx_probed, ["/v1/models", "/metrics"])

        # 4. Capped probe timeout in _auto_detect only exhausts when <= 0.05s remains.
        clock = [2000.0]
        with mock.patch.object(adapters.time, "monotonic", side_effect=lambda: clock[0]):
            d_ample = adapters._Deadline(4.0)
            with mock.patch.object(adapters, "safe_http_get",
                                   side_effect=TimeoutError("timed out")):
                clock[0] = 2002.0  # 2.0s remaining (> 0.05s)
                with self.assertRaises(TimeoutError):
                    adapters._get_json("http://127.0.0.1:8000/api/tags", None, 2.0,
                                       deadline=d_ample, capped=True)
            self.assertFalse(d_ample.expired())

            d_tight = adapters._Deadline(2.02)
            with mock.patch.object(adapters, "safe_http_get",
                                   side_effect=TimeoutError("timed out")):
                clock[0] = 2004.0  # 0.02s remaining (<= 0.05s)
                with self.assertRaises(TimeoutError):
                    adapters._get_json("http://127.0.0.1:8000/api/tags", None, 2.0,
                                       deadline=d_tight, capped=True)
            self.assertTrue(d_tight.expired())
            self.assertEqual(d_tight.remaining(), 0.0)

        # 5. fetch_snapshot auto-detect shares its deadline with the dispatched adapter:
        # when /api/tags consumes all but 0.02s, cached /api/tags is reused and
        # uncached /api/version and /api/ps are skipped instead of inventing budget.
        auto_clock = [3000.0]
        auto_probed = []

        def fake_auto_ollama(url, headers=None, timeout=4.0, **_kw):
            path = "/" + url.split("://", 1)[1].split("/", 1)[1]
            auto_probed.append(path)
            auto_clock[0] = 3000.98  # leaves 0.02s (< 0.05s) of 1.0s budget
            return 200, json.dumps(OLLAMA_TAGS).encode("utf-8")

        with mock.patch.object(adapters.time, "monotonic", side_effect=lambda: auto_clock[0]), \
                mock.patch.object(adapters, "safe_http_get", side_effect=fake_auto_ollama):
            res_auto = adapters.fetch_snapshot(
                _endpoint("http://127.0.0.1:11434", engine="auto"), 1.0
            )
        self.assertTrue(res_auto["reachable"])
        self.assertEqual(res_auto["detected_engine"], "ollama")
        self.assertEqual(auto_probed, ["/api/tags"])


# ---------------------------------------------------------------------------
# mlx / omlx / tensorfold / generic OpenAI-compatible
# ---------------------------------------------------------------------------

class TestOtherOpenAIAdapters(AdapterTestBase):
    def test_mlx_adapter(self):
        server, _ = self.serve({
            "/v1/models": (200, {"data": [{"id": "mlx-community/Llama-3-8B-4bit", "owned_by": "mlx-lm"}]}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="mlx"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "mlx")
        self.assertEqual(len(result["models_loaded"]), 1)
        self.assertEqual(result["models_loaded"][0]["state"], "loaded")
        self.assertEqual(result["models_loaded"][0]["quantization"], "4BIT")
        self.assertIn("models.loaded", result["capabilities"])
        self.assertIsNone(result["requests"]["active"])
        self.assertIsNone(result["tokens"]["total_generation"])

    def test_omlx_with_status_endpoint_loaded_and_memory(self):
        server, _ = self.serve({
            "/v1/models": (200, {"data": [
                {"id": "qwen-7b"},
                {"id": "llama-8b"},
            ]}),
            "/v1/models/status": (200, {"models": [
                {"id": "qwen-7b", "loaded": True, "memory_bytes": 5000000000},
                {"id": "llama-8b", "loaded": False},
            ]}),
            "/metrics": (200, (
                "omlx_num_requests_running 2\n"
                "omlx_num_requests_waiting 1\n"
                "omlx_generation_tokens_total 750\n"
                "omlx_prompt_tokens_total 1200\n"
            )),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="omlx"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "omlx")
        self.assertEqual([m["id"] for m in result["models_loaded"]], ["qwen-7b"])
        self.assertEqual(result["models_loaded"][0]["size_bytes"], 5000000000)
        self.assertIn("models.loaded", result["capabilities"])
        self.assertEqual(result["requests"]["active"], 2.0)
        self.assertEqual(result["requests"]["queued"], 1.0)
        self.assertEqual(result["tokens"]["total_generation"], 750.0)
        self.assertEqual(result["tokens"]["total_prompt"], 1200.0)

    def test_omlx_idle_empty_status_keeps_models_loaded_capability(self):
        # /status reports models: [] (idle) -> models_loaded must stay []
        # (not fall back to all_loaded!) and "models.loaded" stays in capabilities.
        server, _ = self.serve({
            "/v1/models": (200, {"data": [{"id": "qwen-7b"}]}),
            "/status": (200, {"models": []}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="omlx"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["models_loaded"], [])
        self.assertIn("models.loaded", result["capabilities"])
        self.assertTrue(any("no loaded models" in n for n in result["notes"]))

    def test_omlx_status_404_falls_back_to_all_loaded(self):
        server, _ = self.serve({
            "/v1/models": (200, {"data": [{"id": "qwen-7b"}]}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="omlx"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual([m["id"] for m in result["models_loaded"]], ["qwen-7b"])
        self.assertIn("models.loaded", result["capabilities"])

    def test_tensorfold_adapter_with_metrics(self):
        server, _ = self.serve({
            "/v1/models": (200, {"data": [{"id": "tf-model", "owned_by": "tensorfold"}]}),
            "/metrics": (200, (
                "tensorfold_requests_running 3\n"
                "tensorfold_requests_waiting 2\n"
                "tensorfold_tokens_generated_total 900\n"
                "tensorfold_tokens_prompt_total 1800\n"
                "tensorfold_gpu_memory_used_bytes 8000000000\n"
                'tensorfold_gpu_utilization{gpu="0"} 0.5\n'
                'tensorfold_gpu_utilization{gpu="1"} 0.7\n'
                "tensorfold_max_concurrency 16\n"
            )),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="tensorfold"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["detected_engine"], "tensorfold")
        self.assertEqual(result["requests"]["active"], 3.0)
        self.assertEqual(result["requests"]["queued"], 2.0)
        self.assertEqual(result["requests"]["max_concurrency"], 16.0)
        self.assertEqual(result["tokens"]["total_generation"], 900.0)
        self.assertEqual(result["tokens"]["total_prompt"], 1800.0)
        self.assertEqual(result["metrics"]["gpu_memory_used_bytes"], 8000000000.0)
        self.assertAlmostEqual(result["metrics"]["gpu_utilization_pct"], 60.0, places=6)
        self.assertIn("metrics", result["capabilities"])

    def test_openai_with_metrics_and_health(self):
        server, _ = self.serve({
            "/v1/models": (200, OPENAI_MODELS),
            "/metrics": (200, "requests_running 1\nkv_cache_usage 0.35\n"),
            "/health": (200, {"status": "healthy"}),
        })
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="openai"), 4.0)
        self.assertTrue(result["reachable"])
        self.assertEqual(result["requests"]["active"], 1.0)
        self.assertAlmostEqual(result["metrics"]["kv_cache_usage"], 35.0, places=6)
        self.assertIn("metrics", result["capabilities"])
        self.assertIn("metrics.kv_cache", result["capabilities"])
        self.assertTrue(any("health status: healthy" in n for n in result["notes"]))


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

    def test_auto_does_not_false_positive_mlx_from_model_id(self):
        # An OpenAI-compatible server hosting an "mlx-community/..." model id
        # must still be detected as openai, not mlx.
        payload = {"data": [{"id": "mlx-community/Qwen2.5-7B-4bit", "owned_by": "organization"}]}
        server, _ = self.serve({"/v1/models": (200, payload)})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
        self.assertEqual(result["detected_engine"], "openai")

    def test_auto_sniffs_mlx_omlx_tensorfold_from_owner(self):
        for owner, expected in (
            ("omlx-server", "omlx"),
            ("mlx-lm", "mlx"),
            ("tensorfold", "tensorfold"),
        ):
            payload = {"data": [{"id": "m1", "owned_by": owner}]}
            server, _ = self.serve({"/v1/models": (200, payload)})
            result = adapters.fetch_snapshot(_endpoint(_base(server), engine="auto"), 4.0)
            self.assertEqual(result["detected_engine"], expected, owner)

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
# unreachable targets, redirect/scheme/size safety, key safety, robustness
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

    def test_no_redirect_prevents_cross_origin_auth_leak(self):
        target_srv, target_served = self.serve({"/v1/models": (200, VLLM_MODELS)})
        redirect_srv, redirect_served = self.serve({
            "/v1/models": (302, "", {"Location": _base(target_srv) + "/v1/models"}),
        })
        result = adapters.fetch_snapshot(
            _endpoint(_base(redirect_srv), engine="vllm", api_key="supersecret"), 4.0)
        self.assertFalse(result["reachable"])
        self.assertEqual(result["error"], "HTTP 302")
        self.assertEqual(len(redirect_served), 1)
        # Critical security invariant: redirect target received ZERO requests.
        self.assertEqual(target_served, [])

    def test_non_http_schemes_rejected(self):
        for bad_url in ("file:///etc/passwd", "ftp://127.0.0.1/models", "data:text/plain,hi"):
            result = adapters.fetch_snapshot(_endpoint(bad_url, engine="vllm"), 2.0)
            self.assertFalse(result["reachable"], bad_url)
            self.assertEqual(result["error"], "invalid URL", bad_url)

    def test_response_size_cap_enforced(self):
        server, _ = self.serve({"/v1/models": (200, b"x" * 2048)})
        with self.assertRaises(adapters.ResponseTooLargeError):
            adapters.safe_http_get(_base(server) + "/v1/models", timeout=2.0, max_bytes=1024)

    def test_http_401_403_500_classified_cleanly(self):
        for code in (401, 403, 500):
            server, _ = self.serve({"/v1/models": (code, {"error": "nope"})})
            result = adapters.fetch_snapshot(_endpoint(_base(server), engine="vllm"), 2.0)
            self.assertFalse(result["reachable"])
            self.assertEqual(result["error"], "HTTP %d" % code)

    def test_scrub_url_and_text_redacts_credentials(self):
        self.assertEqual(
            adapters.scrub_url("http://alice:s3cret@10.0.0.1:8000/v1?api_key=abc&mode=fast"),
            "http://***@10.0.0.1:8000/v1?api_key=%2A%2A%2A&mode=fast",
        )
        self.assertEqual(
            adapters.scrub_url("http://10.0.0.1:8000"),
            "http://10.0.0.1:8000",
        )
        scrubbed = adapters.scrub_text(
            "failed fetching http://bob:pw@host:8000/x?token=tok123 with secretXYZ",
            secret="secretXYZ",
        )
        self.assertNotIn("pw", scrubbed)
        self.assertNotIn("tok123", scrubbed)
        self.assertNotIn("secretXYZ", scrubbed)

    def test_nan_and_inf_timeouts_handled_safely(self):
        server, _ = self.serve({"/v1/models": (200, OPENAI_MODELS)})
        for bad_t in (float("nan"), float("inf"), float("-inf"), -1.0, 0.0, True):
            ep = _endpoint(_base(server), engine="openai")
            ep["timeout_s"] = bad_t
            result = adapters.fetch_snapshot(ep, bad_t)
            self.assertTrue(result["reachable"], repr(bad_t))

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

    def test_unreachable_auto_short_circuits_on_transport_error(self):
        port = self._closed_port()
        calls = []
        orig_get = adapters.safe_http_get

        def spy_get(url, *a, **kw):
            calls.append(url)
            return orig_get(url, *a, **kw)

        self.addCleanup(setattr, adapters, "safe_http_get", orig_get)
        adapters.safe_http_get = spy_get
        result = adapters.fetch_snapshot(
            _endpoint("http://127.0.0.1:%d" % port, engine="auto"), 2.0)
        self.assertFalse(result["reachable"])
        self.assertTrue(result["error"])
        self.assertIsNone(result["detected_engine"])
        # Transport error on first probe must short-circuit instead of issuing 5 probes.
        self.assertEqual(len(calls), 1)

    def test_non_utf8_json_body_is_invalid_json_not_invalid_url(self):
        # A vLLM endpoint that answers with non-UTF-8 bytes must be reported
        # as "invalid JSON": before the fix the decode error was misclassified
        # as a URL problem ("invalid URL").
        server, _served = self.serve({"/v1/models": (200, b"\xff\xfe\x00garbage")})
        result = adapters.fetch_snapshot(_endpoint(_base(server), engine="vllm"), 4.0)
        self.assertFalse(result["reachable"])
        self.assertEqual(result["error"], "invalid JSON")


if __name__ == "__main__":
    unittest.main(verbosity=2)
