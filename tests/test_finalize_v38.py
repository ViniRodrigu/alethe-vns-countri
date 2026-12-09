import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_failover import Base, runner


FAKE_CLI = """
import json, sys
from pathlib import Path

provider, result, mode = sys.argv[1:]
prompt = sys.stdin.read()
worker_dir = Path(result).parent
calls_file = worker_dir / ".calls"
count = int(calls_file.read_text(encoding="utf-8")) + 1 if calls_file.exists() else 1
calls_file.write_text(str(count), encoding="utf-8")
(worker_dir / f"prompt_{count}.txt").write_text(prompt, encoding="utf-8")

if mode in ("missing_handoff", "fail_finalize_build"):
    if count == 1:
        Path("output.txt").write_text("good\\n", encoding="utf-8")
        text = "waiting..."
    else:
        text = "STATUS: DONE\\nSUMMARY: Wrote output.txt with good."
elif mode == "missing_summary":
    if count == 1:
        Path("output.txt").write_text("good\\n", encoding="utf-8")
        text = "STATUS: DONE"
    else:
        text = "STATUS: DONE\\nSUMMARY: Completed output.txt."
elif mode == "with_handoff":
    Path("output.txt").write_text("good\\n", encoding="utf-8")
    text = "STATUS: DONE\\nSUMMARY: Already has handoff."
elif mode == "finalize_changes_file":
    if count == 1:
        Path("output.txt").write_text("good\\n", encoding="utf-8")
        text = "waiting..."
    else:
        Path("output.txt").write_text("bad\\n", encoding="utf-8")
        text = "STATUS: DONE\\nSUMMARY: Finalized."
else:
    raise SystemExit(f"unknown mode: {mode}")

Path(result).write_text(text, encoding="utf-8")
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": text,
    "session_id": "sess-fin-1",
    "usage": {"input_tokens": 10, "output_tokens": 5},
}))
"""


class FinalizeTest(Base):
    def setUp(self):
        super().setUp()
        saved = os.environ.pop(runner.WORKER_ENV_FLAG, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, runner.WORKER_ENV_FLAG, saved)

    def init_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        for args in (
            ("init", "-q"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init"),
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        return repo

    def run_finalize_plan(self, name, mode_arg, provider="codex", **worker_fields):
        self.set_policy(order=("codex", "claude"))
        repo = self.init_repo()
        fake = self.root / "fake_fin_cli.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")
        plan_extra = worker_fields.pop("_plan", {})
        acceptance = worker_fields.pop(
            "acceptance",
            {
                "command": sys.executable,
                "args": [
                    "-c",
                    "from pathlib import Path; import sys; "
                    "t = Path('output.txt').read_text(encoding='utf-8').strip(); "
                    "sys.exit(0 if t == 'good' else 1)",
                ],
            },
        )
        extra_custom = {}
        if provider == "custom":
            extra_custom = {
                "command": sys.executable,
                "args": [str(fake), "custom", "{result}", mode_arg],
                "promptTransport": "stdin",
                "outputFormat": "jsonl",
            }
        plan_path = self.root / f"{name}.json"
        plan_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "strategy": "economy",
                    **plan_extra,
                    "workers": [
                        {
                            "id": "unit",
                            "provider": provider,
                            "mode": "write",
                            "isolate": True,
                            "cwd": str(repo),
                            "task": "Write output.txt with good.",
                            "acceptance": acceptance,
                            **extra_custom,
                            **worker_fields,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        run_dir = self.root / f"{name}-run"
        resumes = []

        def invocation(worker, cwd, worker_dir, *args):
            resumes.append(worker.get("resume"))
            if worker.get("resume") and mode_arg == "fail_finalize_build":
                raise runner.PlanError("boom during finalize")
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result), mode_arg], True, "jsonl", result

        if provider == "custom":
            code, out, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        else:
            with mock.patch.object(runner, "build_invocation", side_effect=invocation):
                code, out, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        workers = run_dir / "workers"
        outcome = json.loads((workers / "unit" / "outcome.json").read_text(encoding="utf-8"))
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        return code, err, outcome, state, workers, resumes

    def test_missing_handoff_runs_one_finalize_turn(self):
        code, err, outcome, state, workers, resumes = self.run_finalize_plan("missing", "missing_handoff")
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["workerStatus"], "DONE")
        self.assertEqual(outcome["workerSummary"], "Wrote output.txt with good.")
        self.assertEqual(resumes, [None, "sess-fin-1"])
        self.assertEqual(state["budgetUsage"]["calls"], 2)
        self.assertEqual((workers / "unit" / ".calls").read_text(encoding="utf-8"), "2")
        self.assertEqual((workers / "unit" / "result-first.md").read_text(encoding="utf-8").strip(), "waiting...")
        self.assertIn("STATUS: DONE", (workers / "unit" / "result.md").read_text(encoding="utf-8"))
        prompt2 = (workers / "unit" / "prompt_2.txt").read_text(encoding="utf-8")
        self.assertEqual(prompt2, runner.FINALIZE_PROMPT)
        self.assertEqual(outcome["finalize"]["status"], "succeeded")
        self.assertEqual(outcome["finalize"]["changedFiles"], [])

    def test_missing_summary_triggers_finalize(self):
        code, err, outcome, _, _, resumes = self.run_finalize_plan("nosum", "missing_summary")
        self.assertEqual(code, 0, err)
        self.assertEqual(resumes, [None, "sess-fin-1"])
        self.assertEqual(outcome["workerSummary"], "Completed output.txt.")

    def test_handoff_present_skips_finalize(self):
        code, err, outcome, state, workers, resumes = self.run_finalize_plan("present", "with_handoff")
        self.assertEqual(code, 0, err)
        self.assertEqual(resumes, [None])
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertIsNone(outcome["finalize"])
        self.assertFalse((workers / "unit" / "result-first.md").exists())

    def test_finalize_false_disables_turn(self):
        code, err, outcome, state, workers, resumes = self.run_finalize_plan(
            "disabled", "missing_handoff", finalize=False
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(resumes, [None])
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertIsNone(outcome["finalize"])
        self.assertEqual((workers / "unit" / "result.md").read_text(encoding="utf-8").strip(), "waiting...")

    def test_budget_exhausted_skips_finalize(self):
        code, err, outcome, state, _, resumes = self.run_finalize_plan(
            "budget", "missing_handoff", _plan={"budget": {"maxCalls": 1}}
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(resumes, [None])
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertEqual(outcome["finalize"]["status"], "skipped")
        self.assertIn("maxCalls", outcome["finalize"]["reason"])

    def test_provider_without_resume_skips_silently(self):
        code, err, outcome, state, _, _ = self.run_finalize_plan("noresume", "missing_handoff", provider="custom")
        self.assertEqual(code, 0, err)
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertEqual(outcome["finalize"]["status"], "skipped")
        self.assertEqual(outcome["finalize"]["reason"], "finalize skipped: no resume")

    def test_finalize_file_change_detected_and_reruns_acceptance(self):
        code, _, outcome, _, _, _ = self.run_finalize_plan(
            "changed", "finalize_changes_file", acceptanceRetries=0
        )
        self.assertEqual(code, 1)
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertEqual(outcome["finalize"]["changedFiles"], ["output.txt"])

    def test_validate_rejects_non_boolean_finalize(self):
        self.set_policy()
        policy = runner.load_policy(self.policy)
        for bad in ("yes", 1, None):
            with self.subTest(value=bad):
                path = self.plan("bad-finalize", finalize=bad)
                with self.assertRaisesRegex(runner.PlanError, "finalize must be a boolean"):
                    runner.validate_plan(runner.read_json(path), path, policy, policy_path=self.policy)

    def test_finalize_exception_is_isolated_and_restores_result(self):
        code, err, outcome, state, workers, resumes = self.run_finalize_plan(
            "fin-err", "fail_finalize_build"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIsNotNone(outcome["diffPath"])
        self.assertTrue(Path(outcome["diffPath"]).is_file())
        self.assertEqual(outcome["resultPath"], str(workers / "unit" / "result.md"))
        self.assertEqual((workers / "unit" / "result.md").read_text(encoding="utf-8").strip(), "waiting...")
        self.assertEqual((workers / "unit" / "result-first.md").read_text(encoding="utf-8").strip(), "waiting...")
        self.assertEqual(outcome["finalize"]["status"], "error")
        self.assertIn("boom during finalize", outcome["finalize"]["error"])
        self.assertEqual(resumes, [None, "sess-fin-1"])
        self.assertEqual(state["budgetUsage"]["calls"], 2)

    def test_finalize_charges_first_turn_tokens_before_admit(self):
        code, err, outcome, state, _, resumes = self.run_finalize_plan(
            "tokbudget", "missing_handoff", _plan={"budget": {"maxReportedTokens": 15}}
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(resumes, [None])
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertEqual(state["budgetUsage"]["reportedTokens"], 15)
        self.assertEqual(outcome["finalize"]["status"], "skipped")
        self.assertIn("maxReportedTokens", outcome["finalize"]["reason"])

    def test_budget_tracker_charge_updates_usage_without_finishing_or_overwriting_reservation(self):
        tracker = runner.BudgetTracker(
            {"maxReportedCostUsd": 1.00, "maxReportedTokens": 100},
            max_concurrent=1,
            workers=1,
        )
        refusal, cap = tracker.admit("unit", wants_cost_cap=True)
        self.assertIsNone(refusal)
        self.assertEqual(cap, 1.00)
        self.assertIn("unit", tracker.reserved)

        tracker.charge("unit", {"totalCostUsd": 0.40, "usage": {"input_tokens": 30, "output_tokens": 10}})
        self.assertNotIn("unit", tracker.finished)
        self.assertNotIn("unit", tracker.reserved)
        self.assertEqual(tracker.usage()["reportedCostUsd"], 0.40)
        self.assertEqual(tracker.usage()["reportedTokens"], 40)

        fin_refusal, fin_cap = tracker.admit("unit", wants_cost_cap=True)
        self.assertIsNone(fin_refusal)
        self.assertEqual(fin_cap, 0.60)
        tracker.finish("unit", {"totalCostUsd": 0.10, "usage": {"input_tokens": 5, "output_tokens": 5}})
        self.assertIn("unit", tracker.finished)
        self.assertEqual(tracker.usage()["reportedCostUsd"], 0.50)
        self.assertEqual(tracker.usage()["reportedTokens"], 50)

    def test_shared_checkout_skips_finalize(self):
        code, err, outcome, state, _, resumes = self.run_finalize_plan(
            "shared", "missing_handoff", isolate=False
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(resumes, [None])
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertEqual(outcome["finalize"]["status"], "skipped")
        self.assertIn("shared checkout", outcome["finalize"]["reason"])


if __name__ == "__main__":
    unittest.main()
