import datetime as dt
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_failover import Base, runner

REJECTION_STDERR = (
    'Error: invalid model selection (--model "gemini-3.8-flash-high" ...): '
    "model gemini-3.8-flash-high is not recognized as a known model"
)

MODEL_FAILOVER_CLI = """
import json, sys
provider, result = sys.argv[1], sys.argv[2]
sys.stdin.read()
if provider == "agy":
    sys.stderr.write(%r + "\\n")
    sys.exit(1)
open(result, "w", encoding="utf-8").write("STATUS: DONE\\nSUMMARY: Finished on " + provider + ".")
print(json.dumps({"type": "result", "subtype": "success",
                  "result": "STATUS: DONE\\nSUMMARY: Finished on " + provider + ".",
                  "session_id": "s", "usage": {"input_tokens": 1, "output_tokens": 1}}))
""" % REJECTION_STDERR


class AgyModelsAndUtf8Test(Base):
    def setUp(self):
        super().setUp()
        clear_worker = mock.patch.dict(os.environ)
        clear_worker.start()
        self.addCleanup(clear_worker.stop)
        os.environ.pop("ALETHE_ORCHESTRATE_WORKER", None)

    def test_closest_agy_model_keeps_thinking_level(self):
        hydrogen = [
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-medium",
            "gemini-4-hydrogen-high",
        ]
        self.assertEqual(
            runner.closest_agy_model("gemini-3.8-flash-high", hydrogen),
            "gemini-4-hydrogen-high",
        )
        self.assertEqual(
            runner.closest_agy_model("gemini-3.8-flash-medium", hydrogen),
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            runner.closest_agy_model("gemini-4-hydrogen-medium", hydrogen),
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            runner.closest_agy_model("gemini-3.8-flash-low", ["gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"]),
            "gemini-4-hydrogen-medium",
        )
        self.assertEqual(
            runner.closest_agy_model("gemini-3.8-flash-high", ["claude-4-sonnet-high", "gemini-4-hydrogen-high"]),
            "gemini-4-hydrogen-high",
        )
        self.assertIsNone(runner.closest_agy_model("gemini-3.8-flash-high", []))

    def test_stale_agy_model_is_swapped_with_note(self):
        self.set_policy()
        runner.atomic_write_json(
            runner.agy_models_path(self.policy),
            {
                "version": 1,
                "observedAt": self.now.isoformat(),
                "source": "agy models",
                "models": [
                    {"id": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                    {"id": "gemini-4-hydrogen-high", "name": "Gemini 4 Hydrogen (High)"},
                ],
            },
        )
        path = self.plan("stale-agy", provider="agy", tier="standard")
        code, out, err = self.call("dry-run", path, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["model"], "gemini-4-hydrogen-high")
        self.assertEqual(
            worker["modelNote"],
            "agy model gemini-4-hydrogen-medium is not available; using gemini-4-hydrogen-high "
            "(run models --refresh-agy to update)",
        )

    def test_refresh_usage_refreshes_old_agy_list(self):
        models_path = runner.agy_models_path(self.policy)
        old = (self.now - dt.timedelta(hours=25)).isoformat()
        fresh = (self.now - dt.timedelta(hours=1)).isoformat()

        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "0"}), \
                mock.patch.object(runner, "available_builtin_providers", return_value=["codex", "claude", "agy"]), \
                mock.patch.object(runner, "codex_quota", return_value=None), \
                mock.patch.object(runner, "probe_claude_quota", return_value=None), \
                mock.patch.object(runner, "probe_agy_quota", return_value=None):
            runner.atomic_write_json(models_path, {"version": 1, "observedAt": old, "models": []})
            with mock.patch.object(runner, "refresh_agy_models") as refresh_agy:
                runner.refresh_usage(self.policy)
            refresh_agy.assert_called_once_with(self.policy)

            runner.atomic_write_json(models_path, {"version": 1, "observedAt": fresh, "models": []})
            with mock.patch.object(runner, "refresh_agy_models") as refresh_agy:
                runner.refresh_usage(self.policy)
            refresh_agy.assert_not_called()

        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "1"}), \
                mock.patch.object(runner, "available_builtin_providers", return_value=["codex", "claude", "agy"]), \
                mock.patch.object(runner, "refresh_agy_models") as refresh_agy:
            runner.atomic_write_json(models_path, {"version": 1, "observedAt": old, "models": []})
            runner.refresh_usage(self.policy)
            refresh_agy.assert_not_called()

    def test_model_rejection_is_model_unavailable(self):
        stderr = self.root / "stderr.log"
        stderr.write_text(REJECTION_STDERR + "\n", encoding="utf-8")
        kind, hint = runner.classify_failure("failed", "exited 1", stderr, "", False)
        self.assertEqual(kind, "model_unavailable")
        self.assertIsNone(hint)

    def test_model_unavailable_moves_to_next_provider(self):
        self.set_policy(switch="automatic", order=("agy", "codex"))
        self.reading("agy", 10)
        self.reading("codex", 10)
        fake = self.root / "fake_cli.py"
        fake.write_text(MODEL_FAILOVER_CLI, encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        path = self.plan("model-failover", provider="agy")
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", path, "--run-dir", self.root / "run-failover", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        outcome = json.loads(out)["workers"][0]
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["provider"], "codex")
        self.assertEqual(outcome["failover"][0]["from"], "agy")
        self.assertEqual(outcome["failover"][0]["to"], "codex")
        self.assertIn("model unavailable", outcome["failover"][0]["reason"])

    def test_acceptance_env_is_utf8(self):
        worker_dir = self.root / "acc-worker"
        worker_dir.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
        with mock.patch.dict(os.environ, env, clear=True):
            record = runner.run_acceptance(
                {"command": sys.executable, "args": ["-c", "print('\\u2713')"], "cwd": None, "timeoutSeconds": 30},
                self.root,
                worker_dir,
            )
        self.assertTrue(record["passed"], record)
        self.assertIn("\u2713", record["tail"])


if __name__ == "__main__":
    unittest.main()


class ModelPatternScopeTest(Base):
    def test_app_errors_about_models_are_not_model_unavailable(self):
        log = self.root / "stderr.log"
        log.write_text(r"Illuminate\Database\Eloquent\ModelNotFoundException: model User not found", encoding="utf-8")
        kind, _ = runner.classify_failure("failed", "worker exited with status 1", log, "", False)
        self.assertNotEqual(kind, "model_unavailable")
        log.write_text("The model `gpt-9` does not exist or you do not have access to it.", encoding="utf-8")
        self.assertEqual(runner.classify_failure("failed", "exit 1", log, "", False)[0], "model_unavailable")
