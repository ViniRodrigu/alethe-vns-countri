import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "skills/alethe/scripts/freellmapi.py"
SPEC = importlib.util.spec_from_file_location("freellmapi", SCRIPT)
freellmapi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(freellmapi)


def fixture_db(path):
    with closing(sqlite3.connect(str(path))) as db, db:
        db.execute("CREATE TABLE models (model_id, platform, intelligence_rank, context_window, tpd_limit, enabled)")
        db.execute("CREATE TABLE rate_limit_usage (model_id, kind, tokens, created_at)")
        db.executemany("INSERT INTO models VALUES (?, ?, ?, ?, ?, ?)", [
            ("glm:free", "fixture", 5, 32000, 1000, 1),
            ("other:free", "fixture", 10, 64000, 0, 1),
            ("disabled", "fixture", 1, 128000, 0, 0),
        ])


class FreeLLMAPIDiscoveryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="free-discovery-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config.json"
        self.db = self.root / "freeapi.db"

    def test_config_paths_per_platform(self):
        self.assertEqual(freellmapi.config_paths({"APPDATA": "C:/A"}, "win32")[0],
                         Path("C:/A/FreeLLMAPI/config.json"))
        self.assertTrue(str(freellmapi.config_paths({"HOME": str(self.root)}, "darwin")[0])
                        .replace("\\", "/").endswith("Library/Application Support/FreeLLMAPI/config.json"))
        self.assertEqual(freellmapi.config_paths({"XDG_CONFIG_HOME": "/x"}, "linux")[0],
                         Path("/x/FreeLLMAPI/config.json"))
        self.assertEqual(freellmapi.config_paths({"ALETHE_FREELLMAPI_CONFIG": str(self.config)}, "linux")[0],
                         self.config)

    def test_detect_reads_port_and_probes(self):
        self.config.write_text('{"port": 31415}', encoding="utf-8")
        fixture_db(self.db)
        probes = []

        def probe(url):
            probes.append(url)
            return 401

        self.assertEqual(freellmapi.detect({}, [self.config], probe), {
            "installed": True, "running": True, "baseUrl": "http://127.0.0.1:31415/v1",
            "hasKey": False, "dbPath": str(self.db),
        })
        self.assertEqual(probes, ["http://127.0.0.1:31415/v1/models"])
        self.assertTrue(freellmapi.detect({"FREELLMAPI_API_KEY": "k"}, [self.config], probe)["hasKey"])
        self.assertFalse(freellmapi.detect({}, [self.config], lambda _: None)["running"])

    def test_detect_env_base_url_wins(self):
        self.config.write_text('{"port": 31415}', encoding="utf-8")
        result = freellmapi.detect({"FREELLMAPI_BASE_URL": "http://localhost:9/v1"},
                                  [self.config], lambda _: 200)
        self.assertEqual(result["baseUrl"], "http://localhost:9/v1")

    def test_detect_not_installed(self):
        self.assertEqual(freellmapi.detect({}, [self.config], lambda _: self.fail("unexpected probe")), {
            "installed": False, "running": False, "baseUrl": None, "hasKey": False, "dbPath": None,
        })

    def test_detect_skips_invalid_configs(self):
        other = self.root / "other.json"
        other.write_text('{"port": 1234}', encoding="utf-8")
        for content in ('{', '[]', '{"port": true}', '{"port": "1234"}'):
            with self.subTest(content=content):
                self.config.write_text(content, encoding="utf-8")
                result = freellmapi.detect({}, [self.config, other], lambda _: 401)
                self.assertEqual(result["baseUrl"], "http://127.0.0.1:1234/v1")

    def test_catalog_and_usage_from_fixture_db(self):
        fixture_db(self.db)
        with closing(sqlite3.connect(str(self.db))) as db, db:
            db.executemany("INSERT INTO rate_limit_usage VALUES (?, ?, ?, ?)", [
                ("glm:free", "tokens", 20, "2026-12-02T01:00:00"),
                ("glm:free", "tokens", 30, "2026-12-02T02:00:00"),
                ("other:free", "tokens", 7, "2026-12-02T03:00:00"),
                ("glm:free", "requests", 900, "2026-12-02T01:00:00"),
                ("glm:free", "tokens", 900, "2026-12-01T01:00:00"),
            ])
        self.assertEqual(freellmapi.db_path_for(self.config), self.db)
        self.assertEqual(freellmapi.catalog(self.db), [
            {"model": "glm:free", "platform": "fixture", "rank": 5, "context": 32000, "tpd": 1000},
            {"model": "other:free", "platform": "fixture", "rank": 10, "context": 64000, "tpd": 0},
        ])
        self.assertEqual(freellmapi.tokens_today(self.db, "2026-12-02"), {"glm:free": 50, "other:free": 7})

    def test_catalog_tolerates_missing_columns(self):
        with closing(sqlite3.connect(str(self.db))) as db, db:
            db.execute("CREATE TABLE models (model_id)")
        self.assertEqual(freellmapi.catalog(self.db), [])
        self.assertEqual(freellmapi.tokens_today(self.db, "2026-12-02"), {})
        missing = self.root / "missing.db"
        self.assertEqual(freellmapi.catalog(missing), [])
        self.assertEqual(freellmapi.tokens_today(missing, "2026-12-02"), {})
        self.assertFalse(missing.exists())

    def test_catalog_tolerates_locked_db(self):
        fixture_db(self.db)
        with closing(sqlite3.connect(str(self.db))) as db, db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(freellmapi.catalog(self.db), [])
            self.assertEqual(freellmapi.tokens_today(self.db, "2026-12-02"), {})

    def test_choose_model_rules(self):
        models = [
            {"model": "a", "rank": 17, "context": 100000, "tpd": 0},
            {"model": "b", "rank": 5, "context": 8000, "tpd": 0},
            {"model": "c-OCR", "rank": 10, "context": 200000, "tpd": 0},
            {"model": "d", "rank": 12, "context": 50000, "tpd": 1000},
        ]
        self.assertEqual(freellmapi.DEFAULT_MAX_OUTPUT, 2048)
        self.assertEqual(freellmapi.EXCLUDED_MODEL_WORDS, ("ocr", "embed", "tts", "whisper", "image", "vision"))
        self.assertEqual(freellmapi.choose_model(3000, 2048, models, {"d": 1000}), models[0])
        self.assertIsNone(freellmapi.choose_model(60000, 2048, models, {"d": 1000}))
        tied = [{"model": "a", "rank": 1, "context": 10096, "tpd": 0},
                {"model": "b", "rank": 1, "context": 10096, "tpd": 0}]
        self.assertEqual(freellmapi.choose_model(3000, 2048, tied, {"a": 5})["model"], "b")
        for word in freellmapi.EXCLUDED_MODEL_WORDS:
            with self.subTest(word=word):
                excluded = dict(tied[0], model="model-" + word.upper())
                self.assertIsNone(freellmapi.choose_model(3000, 2048, [excluded], {}))

    def test_rank_logical_normalizes_and_preserves_quota_source(self):
        logical = [{"model": "glm-5.3-flash", "context": 800000},
                   {"model": "unrelated", "context": 32000}]
        for name in ("GLM-5.3-FLASH:free", "free/glm-5.3-flash",
                     "vendor/free/glm-5.3-flash", "glm-5.3-flash-fast", "glm-5.3-flash:fast"):
            with self.subTest(name=name):
                ranked = freellmapi.rank_logical(logical, [
                    {"model": "glm-5.3-flashx", "rank": 0, "tpd": 0},
                    {"model": name, "rank": 2, "tpd": 100},
                    {"model": "glm-5.3-flash:free", "rank": 5, "tpd": 200},
                ])
                self.assertEqual(ranked[0]["rank"], 2)
                self.assertEqual(ranked[0]["tpd"], 100)
                self.assertEqual(ranked[1]["rank"], 10**6)
                chosen = freellmapi.choose_models(100, 100, ranked, {name: 100})
                self.assertEqual([row["model"] for row in chosen], ["unrelated"])

    def test_choose_models_exclusions_order_and_limit(self):
        names = ["auto", "fusion", "kilo-auto", "free-router", "Claude-sonnet-4-5", "gpt-4o"]
        names += ["model-" + word for word in freellmapi.EXCLUDED_MODEL_WORDS]
        models = [{"model": name, "context": 32000, "rank": 0} for name in names]
        models += [{"model": name, "context": 32000, "rank": rank}
                   for name, rank in (("c", 3), ("a", 1), ("b", 1), ("d", 4))]
        chosen = freellmapi.choose_models(100, 100, models, {"a": 10})
        self.assertEqual([row["model"] for row in chosen], ["b", "a", "c"])
        self.assertEqual(len(freellmapi.choose_models(100, 100, models, {}, limit=2)), 2)
        self.assertEqual(freellmapi.choose_models(100, 100, models, {}, limit=0), [])

    def test_plan_choice_prefers_logical_and_falls_back_to_db(self):
        fixture_db(self.db)
        detected = {"dbPath": str(self.db), "baseUrl": "http://127.0.0.1:1/v1"}
        with mock.patch.object(freellmapi, "logical_models", return_value=[
                {"model": "glm", "context": 800000}]) as api:
            choice = freellmapi.plan_choice(detected, "fixture-key", 100, 100, "2026-12-02")
            self.assertEqual((choice["model"], choice["rank"]), ("glm", 5))
            api.assert_called_once_with(detected["baseUrl"], "fixture-key")
        with mock.patch.object(freellmapi, "logical_models", return_value=[]):
            self.assertEqual(freellmapi.plan_choice(detected, "fixture-key", 100, 100,
                                                   "2026-12-02")["model"], "glm:free")


class FreeLLMAPIWorkerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="free-worker-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config.json"
        self.requests = []
        self.get_requests = []
        self.models_response = {"data": [{"id": "api:free", "available": True, "intelligence_rank": 2,
                                          "context_window": 32000, "tpd_limit": 0}]}
        self.probe_status = 401
        self.status = 200
        self.model_status = {}
        self.delay = 0
        self.model_delay = {}
        self.response = {
            "choices": [{"finish_reason": "stop", "message": {"content": "STATUS: DONE\nSUMMARY: Proposal"}}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fixture.get_requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(200 if "?" in self.path else fixture.probe_status)
                if fixture.probe_status == 307 and "?" not in self.path:
                    self.send_header("Location", "/unexpected")
                self.end_headers()
                self.wfile.write(json.dumps(fixture.models_response).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.requests.append((self.path, self.headers["Authorization"], body))
                time.sleep(fixture.model_delay.get(body["model"], fixture.delay))
                self.send_response(fixture.model_status.get(body["model"], fixture.status))
                if fixture.status == 307:
                    self.send_header("Location", "/unexpected")
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(fixture.response).encode())
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.config.write_text(json.dumps({"port": server.server_port}), encoding="utf-8")
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.env = {
            **os.environ,
            "APPDATA": str(self.root),
            "HOME": str(self.root),
            "USERPROFILE": str(self.root),
            "XDG_CONFIG_HOME": str(self.root),
            "ALETHE_FREELLMAPI_CONFIG": str(self.config),
            "FREELLMAPI_API_KEY": "fixture-secret",
            "FREELLMAPI_MODEL": "fixture-model",
            "FREELLMAPI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
        }

    def invoke_auto(self, *extra):
        env = dict(self.env)
        env.pop("FREELLMAPI_MODEL", None)
        env.pop("FREELLMAPI_BASE_URL", None)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--approved-context", "--input-tokens", "500", *extra],
            input="Approved brief: correção".encode("utf-8"), capture_output=True, env=env, timeout=10,
        )

    def test_main_auto_selects_model_and_base_url(self):
        fixture_db(self.root / "freeapi.db")
        self.models_response = {"data": []}
        result = self.invoke_auto()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.requests[0][2]["model"], "glm:free")
        self.assertEqual(self.requests[0][2]["max_tokens"], 2048)

    def test_logical_models_filters_and_context_fallback(self):
        self.models_response = {"data": [
            {"id": "first", "available": True, "context_window": 32000},
            {"id": "fallback", "available": True, "context_window": None, "context_length": 64000},
            {"id": "offline", "available": False, "context_window": 32000},
            {"id": "unknown", "available": True},
            {"id": "invalid", "available": True, "context_window": True},
        ]}
        self.assertEqual(freellmapi.logical_models(self.env["FREELLMAPI_BASE_URL"], "fixture-secret"),
                         [{"model": "first", "context": 32000}, {"model": "fallback", "context": 64000}])

    def test_main_retries_logical_models_in_rank_order(self):
        fixture_db(self.root / "freeapi.db")
        self.models_response = {"data": [
            {"id": "other", "available": True, "context_window": 64000},
            {"id": "glm", "available": True, "context_window": 32000},
        ]}
        self.model_status = {"glm": 503}
        result = self.invoke_auto()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([request[2]["model"] for request in self.requests], ["glm", "other"])

    def test_main_retries_next_logical_model_on_timeout(self):
        self.models_response = {"data": [
            {"id": name, "available": True, "context_window": 32000} for name in ("slow", "fast")
        ]}
        self.model_delay = {"slow": 1.5}
        result = self.invoke_auto("--timeout", "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([request[2]["model"] for request in self.requests], ["slow", "fast"])

    def test_main_stops_after_three_retryable_failures(self):
        self.models_response = {"data": [
            {"id": name, "available": True, "context_window": 32000}
            for name in ("first", "second", "third", "fourth")
        ]}
        self.status = 503
        result = self.invoke_auto()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"FreeLLMAPI HTTP 503", result.stderr)
        self.assertEqual([request[2]["model"] for request in self.requests], ["first", "second", "third"])

    def test_main_checks_context_for_each_retry_candidate(self):
        self.models_response = {"data": [
            {"id": name, "available": True, "context_window": context}
            for name, context in (("first", 32000), ("too-small", 3276), ("last", 64000))
        ]}
        for status in (429, 502, 504, 500, 400):
            with self.subTest(status=status):
                self.requests.clear()
                self.model_status = {"first": status}
                result = self.invoke_auto()
                self.assertEqual(result.returncode, int(status == 400), result.stderr)
                expected = ["first"] if status == 400 else ["first", "last"]
                self.assertEqual([request[2]["model"] for request in self.requests], expected)

    def test_logical_models_tolerates_invalid_lists_and_errors(self):
        for response in ({"data": None}, [], {"data": [None, {}, {"id": 3, "available": True}]}):
            with self.subTest(response=response):
                self.models_response = response
                self.assertEqual(freellmapi.logical_models(self.env["FREELLMAPI_BASE_URL"], "key"), [])
        self.assertEqual(freellmapi.logical_models("invalid", "key"), [])

    def test_main_falls_back_to_http_catalog(self):
        with closing(sqlite3.connect(str(self.root / "freeapi.db"))) as db, db:
            db.execute("CREATE TABLE models (model_id)")
        result = self.invoke_auto()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.requests[0][2]["model"], "api:free")
        self.assertIn(("/v1/models?available=true", "Bearer fixture-secret"), self.get_requests)

    def test_main_falls_back_without_db_and_rejects_missing_context_metadata(self):
        self.models_response = {"data": [{"id": "unknown-context"}]}
        result = self.invoke_auto()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"No FreeLLMAPI model fits this brief", result.stderr)
        self.assertEqual(self.requests, [])

    def test_main_infers_context_for_explicit_model(self):
        fixture_db(self.root / "freeapi.db")
        self.env["FREELLMAPI_MODEL"] = "glm:free"
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--approved-context", "--input-tokens", "500"],
            input=b"Approved brief", capture_output=True, env=self.env, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.requests[0][2]["model"], "glm:free")

    def test_main_missing_key_does_not_probe(self):
        self.env.pop("FREELLMAPI_API_KEY")
        result = self.invoke_auto()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.get_requests, [])
        self.assertEqual(self.requests, [])

    def test_main_rejects_brief_that_fits_no_model(self):
        fixture_db(self.root / "freeapi.db")
        self.models_response = {"data": []}
        result = self.invoke_auto("--input-tokens", "60000")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"No FreeLLMAPI model fits this brief", result.stderr)
        self.assertIn(b"60000", result.stderr)
        self.assertIn(b"64000", result.stderr)
        self.assertEqual(self.requests, [])

    def test_http_status_returns_errors_without_redirecting(self):
        url = self.env["FREELLMAPI_BASE_URL"] + "/models"
        self.assertEqual(freellmapi.http_status(url), 401)
        self.probe_status = 307
        self.assertEqual(freellmapi.http_status(url), 307)
        self.assertEqual([path for path, _ in self.get_requests], ["/v1/models", "/v1/models"])

    def invoke(self, *extra, approved=True):
        args = [sys.executable, str(SCRIPT), "--input-tokens", "200", "--context-tokens", "1000",
                "--max-output-tokens", "200", "--timeout", "1"]
        if approved:
            args.append("--approved-context")
        return subprocess.run(
            [*args, *extra], input="Approved brief: correção".encode(), capture_output=True,
            env=self.env, timeout=10,
        )

    def test_proposal_and_usage(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.requests, [
            ("/v1/chat/completions", "Bearer fixture-secret", {
                "model": "fixture-model", "stream": False, "max_tokens": 200,
                "messages": [{"role": "user", "content": "Approved brief: correção"}],
            }),
        ])
        event = json.loads(result.stdout)
        self.assertEqual(event["result"], self.response["choices"][0]["message"]["content"])
        self.assertEqual(event["usage"], {"input_tokens": 120, "output_tokens": 30})

    def test_rate_limit_and_redirect_do_not_retry_or_echo_remote_body(self):
        self.response = {"error": "fixture-secret"}
        for status in (429, 307):
            with self.subTest(status=status):
                self.status = status
                result = self.invoke()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"HTTP {status}".encode(), result.stderr)
                self.assertNotIn(b"fixture-secret", result.stderr)
        self.assertEqual(len(self.requests), 2)

    def test_rejects_missing_approval_and_excess_context_before_request(self):
        self.assertNotEqual(self.invoke(approved=False).returncode, 0)
        self.assertNotEqual(self.invoke("--context-tokens", "300").returncode, 0)
        self.assertEqual(self.requests, [])

    def test_rejects_truncated_proposal(self):
        self.response["choices"][0]["finish_reason"] = "length"
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertFalse(result.stdout)
        self.assertIn(b"incomplete", result.stderr)

    def test_timeout(self):
        self.delay = 1.5
        result = self.invoke()
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"timed out", result.stderr)
        self.assertEqual(len(self.requests), 1)

    def test_runner_records_reported_usage_and_failure_kinds(self):
        with tempfile.TemporaryDirectory(prefix="free-api-") as directory:
            root = Path(directory)
            plan_path = root / "plan.json"
            policy = root / "policy.json"
            policy.write_text(json.dumps({"trust": {"workerEnv": ["FREELLMAPI_API_KEY"]}}), encoding="utf-8")
            for phase, delay, status, failure_kind in (
                ("proposal", 0, 200, None),
                ("rate-limit", 0, 429, "rate_limited"),
                ("timeout", 1.5, 200, "timed_out"),
            ):
                with self.subTest(phase=phase):
                    self.delay, self.status = delay, status
                    plan_path.write_text(json.dumps({
                        "version": 1, "strategy": "economy", "phase": phase,
                        "workers": [{
                            "id": "api", "provider": "custom", "mode": "write", "cwd": ".",
                            "command": sys.executable,
                            "args": [str(SCRIPT), "--approved-context", "--input-tokens", "200",
                                     "--context-tokens", "1000", "--max-output-tokens", "200",
                                     "--timeout", "1"],
                            "outputFormat": "json", "task": "Approved fixture brief.",
                        }],
                    }), encoding="utf-8")
                    run_dir = root / phase
                    runner_env = {**self.env, "ALETHE_ORCHESTRATE_HOME": str(root / "home")}
                    runner_env.pop("ALETHE_ORCHESTRATE_WORKER", None)
                    result = subprocess.run(
                        [sys.executable, str(SCRIPT.with_name("orchestrate.py")), "run", str(plan_path),
                         "--run-dir", str(run_dir), "--policy", str(policy)],
                        cwd=root, env=runner_env,
                        capture_output=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, int(failure_kind is not None), result.stderr)
                    outcome_path = run_dir / "workers" / "api" / "outcome.json"
                    outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
                    self.assertEqual(outcome.get("failureKind"), failure_kind)
                    if failure_kind is None:
                        self.assertEqual(outcome["metrics"]["usage"]["inputTokens"], 120)
                        self.assertEqual(outcome["metrics"]["usage"]["outputTokens"], 30)
