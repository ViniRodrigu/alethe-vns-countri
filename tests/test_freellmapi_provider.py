import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from unittest import mock

from test_failover import Base, runner


DIFF = "diff --git a/hello.txt b/hello.txt\nnew file mode 100644\n--- /dev/null\n+++ b/hello.txt\n@@ -0,0 +1 @@\n+hello\n"
MODEL = {"model": "fixture:free", "context": 32000, "rank": 1, "tpd": 0}


class FreeLLMProviderTest(Base):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {
            "APPDATA": str(self.root), "HOME": str(self.root), "USERPROFILE": str(self.root),
            "XDG_CONFIG_HOME": str(self.root), "ALETHE_FREELLMAPI_CONFIG": str(self.root / "config.json"),
            "FREELLMAPI_BASE_URL": "", "FREELLMAPI_MODEL": "", "FREELLMAPI_API_KEY": "fixture-secret",
        })
        env.start()
        self.addCleanup(env.stop)
        self.detected = {"installed": True, "running": True, "hasKey": True,
                         "baseUrl": "http://127.0.0.1:1/v1", "dbPath": str(self.root / "freeapi.db")}

    def unit(self, **changes):
        return {"id": "unit", "provider": "freellmapi", "mode": "write", "isolate": True,
                "allowedPaths": ["hello.txt"], "task": "Create hello.txt.", "role": "chore",
                "acceptance": {"command": sys.executable, "args": ["-c",
                    "from pathlib import Path; assert Path('hello.txt').read_text().strip() == 'hello'"]},
                **changes}

    def test_guard_rejects_wide_or_unchecked_units(self):
        for changes, text in (({"acceptance": None}, "short"),
                              ({"allowedPaths": ["a", "b", "c", "d"]}, "short"),
                              ({"role": "reviewer"}, "short"), ({}, "x" * 24004),
                              ({"mode": "read-only"}, "short"), ({"isolate": False}, "short")):
            with self.subTest(changes=changes):
                self.assertTrue(runner.freellm_guard_errors(self.unit(**changes), text))
        self.assertEqual(runner.freellm_guard_errors(self.unit(), "short"), [])

    def test_expand_requires_running_app_and_key(self):
        for changes, message in (({"running": False}, "open the FreeLLMAPI app"),
                                 ({"installed": False}, "open the FreeLLMAPI app"),
                                 ({"hasKey": False}, "SetEnvironmentVariable")):
            with mock.patch.object(runner.freellmapi, "detect", return_value={**self.detected, **changes}), \
                    mock.patch.object(runner.freellmapi, "http_catalog") as network:
                with self.assertRaises(runner.PlanError) as caught:
                    runner.expand_freellmapi(self.unit(), "short", os.environ)
                self.assertIn(message, str(caught.exception))
                self.assertNotIn("fixture-secret", str(caught.exception))
                network.assert_not_called()
        with mock.patch.dict(os.environ, {"FREELLMAPI_API_KEY": ""}), \
                mock.patch.object(runner.freellmapi, "detect") as detect:
            with self.assertRaisesRegex(runner.PlanError, "SetEnvironmentVariable"):
                runner.expand_freellmapi(self.unit(), "short", os.environ)
            detect.assert_not_called()

    def test_expand_builds_custom_worker(self):
        with mock.patch.object(runner.freellmapi, "detect", return_value=self.detected), \
                mock.patch.object(runner.freellmapi, "catalog", return_value=[MODEL]), \
                mock.patch.object(runner.freellmapi, "tokens_today", return_value={}), \
                mock.patch.object(runner.freellmapi, "plan_choice", return_value=MODEL):
            worker = runner.expand_freellmapi(self.unit(), "short", os.environ)
        self.assertEqual(worker["provider"], "custom")
        self.assertEqual(worker["command"], sys.executable)
        self.assertIn("--context-tokens", worker["args"])
        self.assertIn("32000", worker["args"])
        self.assertEqual(worker["freellmModel"], MODEL["model"])
        self.assertTrue(worker["freeProposal"])
        self.assertIn("FREELLMAPI_API_KEY", worker["trust"]["workerEnv"])
        self.assertTrue(worker["task"].endswith(runner.FREELLM_DIFF_INSTRUCTION))
        self.assertNotIn("fixture-secret", json.dumps(worker))
        with mock.patch.object(runner.freellmapi, "detect", return_value=self.detected), \
                mock.patch.object(runner.freellmapi, "catalog", return_value=[{**MODEL, "context": 1}]), \
                mock.patch.object(runner.freellmapi, "tokens_today", return_value={}), \
                mock.patch.object(runner.freellmapi, "plan_choice", return_value=None):
            with self.assertRaisesRegex(runner.PlanError, "estimated input tokens; largest available context 1"):
                runner.expand_freellmapi(self.unit(), "short", os.environ)

    def test_extract_patch(self):
        self.assertEqual(runner.extract_patch("prose\n```diff\n" + DIFF + "```\nmore"), DIFF)
        self.assertEqual(runner.extract_patch("```diff\r\n" + DIFF.replace("\n", "\r\n") + "```"), DIFF)
        self.assertIsNone(runner.extract_patch("no diff"))

    def test_extract_files(self):
        text = "prose\n```file:hello.txt\nhello\n\n```\n```file:src/other.py\nprint('hi')\n```\n"
        expected = {"hello.txt": "hello\n", "src/other.py": "print('hi')\n"}
        self.assertEqual(runner.extract_files(text), expected)
        self.assertEqual(runner.extract_files(text.replace("\n", "\r\n")), expected)
        self.assertIsNone(runner.extract_files("plain text"))

    def test_expand_includes_current_files_and_counts_full_brief(self):
        source = self.root / "hello.txt"
        source.write_bytes(b"existing contents\n")
        with mock.patch.object(runner.freellmapi, "detect", return_value=self.detected), \
                mock.patch.object(runner.freellmapi, "catalog", return_value=[MODEL]), \
                mock.patch.object(runner.freellmapi, "tokens_today", return_value={}), \
                mock.patch.object(runner.freellmapi, "plan_choice", return_value=MODEL) as choice:
            worker = runner.expand_freellmapi(
                self.unit(cwd=str(self.root), allowedPaths=["hello.txt", "new.txt"]), "short", os.environ)
            self.assertIn("## Current files", worker["task"])
            self.assertIn("```file:hello.txt\nexisting contents\n```", worker["task"])
            self.assertIn("new.txt (new file)", worker["task"])
            self.assertEqual(choice.call_args.args[2], (len(worker["task"]) + 3) // 4)
            source.write_bytes(b"x" * 24000)
            with self.assertRaisesRegex(runner.PlanError, "estimated tokens; limit"):
                runner.expand_freellmapi(self.unit(cwd=str(self.root)), "short", os.environ)
            self.assertEqual(choice.call_count, 1)

    def run_proposal(self, proposal):
        self.set_policy()
        self.proposal_count = getattr(self, "proposal_count", 0) + 1
        repo = self.root / ("repo-" + str(self.proposal_count))
        repo.mkdir()
        for args in (("init", "-q"), ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                                     "commit", "--allow-empty", "-qm", "fixture")):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        fake = self.root / "fake.py"
        fake.write_text("import json, os, sys\nfrom pathlib import Path\n"
                        "sys.stdin.read()\n"
                        "if sys.argv[1] == 'custom':\n"
                        "    assert 'FREELLMAPI_MODEL' not in os.environ\n"
                        "    assert os.environ['FREELLMAPI_BASE_URL'] == 'http://127.0.0.1:1/v1'\n"
                        "    text = " + repr(proposal) + "\n"
                        "else:\n"
                        "    assert not Path('hello.txt').exists()\n"
                        "    Path('hello.txt').write_text('hello\\n')\n"
                        "    text = 'STATUS: DONE\\nSUMMARY: Finished.'\n"
                        "print(json.dumps({'type': 'result', 'result': text}))\n", encoding="utf-8")
        seen = []

        def invocation(worker, cwd, worker_dir, *args):
            seen.append(dict(worker))
            return [sys.executable, str(fake), worker["provider"]], True, "jsonl", worker_dir / "result.md"

        plan = self.plan("free-plan", **self.unit(cwd=str(repo)))
        run_dir = self.root / ("free-run-" + str(self.proposal_count))
        with mock.patch.object(runner.freellmapi, "detect", return_value=self.detected), \
                mock.patch.object(runner.freellmapi, "catalog", return_value=[MODEL]), \
                mock.patch.object(runner.freellmapi, "tokens_today", return_value={}), \
                mock.patch.object(runner.freellmapi, "plan_choice", return_value=MODEL), \
                mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", plan, "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        workers = run_dir / "workers"
        outcome = json.loads((workers / "unit" / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIn("hello.txt", (workers / "unit" / "diff.patch").read_text(encoding="utf-8"))
        for artifact in run_dir.rglob("*"):
            if artifact.is_file():
                self.assertNotIn(b"fixture-secret", artifact.read_bytes(), str(artifact))
        return workers, outcome, seen

    def test_free_proposal_patch_is_applied_before_acceptance(self):
        workers, outcome, seen = self.run_proposal("```diff\n" + DIFF + "```")
        self.assertEqual(len(seen), 1)
        self.assertTrue(outcome["acceptance"]["passed"])
        self.assertEqual((workers / "unit" / "proposal.patch").read_text(encoding="utf-8"), DIFF)

    def test_free_proposal_files_are_applied_before_acceptance(self):
        workers, outcome, seen = self.run_proposal("```file:hello.txt\r\nhello\r\n```\r\n")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["allowedPaths"], ["hello.txt"])
        self.assertTrue(outcome["acceptance"]["passed"])
        self.assertEqual(json.loads((workers / "unit" / "proposal.files.json").read_text(encoding="utf-8")),
                         {"hello.txt": "hello\n"})
        self.assertEqual((Path(outcome["cwd"]) / "hello.txt").read_bytes(), b"hello\n")

    def test_wrong_diff_counts_are_recounted(self):
        workers, outcome, seen = self.run_proposal("```diff\n" + DIFF.replace("+1 @@", "+1,7 @@") + "```")
        self.assertEqual(len(seen), 1)
        self.assertTrue(outcome["acceptance"]["passed"])

    def test_unallowed_file_paths_escalate_to_cheap_paid_provider(self):
        for path in ("other.txt", "../x", "sub/../../x", "/hello.txt", "C:\\hello.txt"):
            with self.subTest(path=path):
                proposal = "```file:hello.txt\nhello\n```\n```file:" + path + "\nwrong\n```"
                workers, outcome, seen = self.run_proposal(proposal)
                first = workers / "unit.attempt-1-freellmapi"
                initial = json.loads((first / "outcome.json").read_text(encoding="utf-8"))
                self.assertEqual(initial["failureKind"], "invalid_output")
                self.assertIn(path, initial["error"])
                self.assertEqual(len(seen), 2)
                self.assertIn(seen[1]["provider"], runner.BUILTIN_PROVIDERS)
                self.assertEqual(seen[1]["tier"], "cheap")
                self.assertEqual(outcome["failover"][0]["from"], "freellmapi")

    def test_bad_patch_escalates_to_cheap_paid_provider(self):
        for proposal, kind in (("no diff here", "invalid_output"),
                               ("```diff\nnot a patch\n```", "invalid_output"),
                               ("```diff\n" + DIFF.replace("+hello", "+wrong") + "```", "acceptance_failed")):
            with self.subTest(kind=kind, proposal=proposal):
                workers, outcome, seen = self.run_proposal(proposal)
                first = workers / "unit.attempt-1-freellmapi"
                self.assertTrue(first.is_dir())
                initial = json.loads((first / "outcome.json").read_text(encoding="utf-8"))
                self.assertEqual(initial["failureKind"], kind)
                self.assertEqual(len(seen), 2)
                self.assertIn(seen[1]["provider"], runner.BUILTIN_PROVIDERS)
                self.assertEqual(seen[1]["tier"], "cheap")
                self.assertNotIn("freeProposal", seen[1])
                self.assertNotIn(runner.FREELLM_DIFF_INSTRUCTION, seen[1]["task"])
                self.assertIn("Previous free attempt failed:", seen[1]["task"])
                self.assertEqual(outcome["failover"][0]["from"], "freellmapi")
                self.assertNotEqual(initial["worktree"], outcome["worktree"])

    def test_doctor_reports_freellmapi_without_secrets(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        (self.root / "config.json").write_text(json.dumps({"port": server.server_port}), encoding="utf-8")
        with closing(sqlite3.connect(str(self.root / "freeapi.db"))) as db, db:
            db.execute("CREATE TABLE models (model_id TEXT)")
        with mock.patch.object(runner, "probe_provider", side_effect=lambda p: {
                "provider": p, "installed": False, "launch": None}):
            payload = runner.doctor_payload(self.policy)
        self.assertTrue(payload["freellmapi"]["hasKey"])
        self.assertNotIn("fixture-secret", json.dumps(payload))
        with mock.patch.dict(os.environ, {"FREELLMAPI_API_KEY": ""}), \
                mock.patch.object(runner, "probe_provider", side_effect=lambda p: {
                    "provider": p, "installed": False, "launch": None}):
            self.assertIn("SetEnvironmentVariable", " ".join(runner.doctor_payload(self.policy)["hints"]))

    def test_auto_never_picks_freellmapi(self):
        policy = runner.validate_policy({"conserveProviders": list(runner.BUILTIN_PROVIDERS)})
        with self.assertRaises(runner.PlanError):
            runner.choose_provider("auto", self.unit(provider="auto"), policy)
        self.assertNotIn("freellmapi", runner.BUILTIN_PROVIDERS)
