import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_failover import Base, runner


FAKE_CLI = """
import json, sys
from pathlib import Path

provider, result, mode = sys.argv[1:]
prompt = sys.stdin.read()
calls_file = Path(".calls")
count = int(calls_file.read_text(encoding="utf-8")) + 1 if calls_file.exists() else 1
calls_file.write_text(str(count), encoding="utf-8")
Path(f"prompt_{count}.txt").write_text(prompt, encoding="utf-8")

if mode == "repair":
    if count == 1:
        Path("output.txt").write_text("bad\\n", encoding="utf-8")
    else:
        Path("output.txt").write_text("good\\n", encoding="utf-8")
elif mode == "keep_changes":
    if count == 1:
        Path("first.txt").write_text("from-first-attempt\\n", encoding="utf-8")
        Path("output.txt").write_text("bad\\n", encoding="utf-8")
    else:
        seen = Path("first.txt").read_text(encoding="utf-8").strip()
        Path("seen_first.txt").write_text(seen, encoding="utf-8")
        Path("output.txt").write_text("good\\n", encoding="utf-8")
elif mode == "always_bad":
    Path("output.txt").write_text(f"bad-{count}\\n", encoding="utf-8")
elif mode == "free_proposal":
    text = "```file:output.txt\\nbad\\n```"
    Path(result).write_text(text, encoding="utf-8")
    print(json.dumps({"type": "result", "subtype": "success", "result": text}))
    sys.exit(0)

Path(result).write_text("STATUS: DONE\\nSUMMARY: Attempt finished.", encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "result": "STATUS: DONE\\nSUMMARY: Attempt finished."}))
"""


class AcceptanceFixTest(Base):
    def init_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        for args in (
            ("init", "-q"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init"),
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        return repo

    def run_acceptance_plan(self, name, mode_arg, **worker_fields):
        self.set_policy(order=("codex", "claude"))
        repo = self.init_repo()
        fake = self.root / "fake_fix_cli.py"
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
                    "print('expected good, got ' + t); sys.exit(0 if t == 'good' else 1)",
                ],
            },
        )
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
                            "provider": "codex",
                            "mode": "write",
                            "isolate": True,
                            "cwd": str(repo),
                            "task": "Write output.txt with good.",
                            "acceptance": acceptance,
                            **worker_fields,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        run_dir = self.root / f"{name}-run"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result), mode_arg], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        workers = run_dir / "workers"
        outcome = json.loads((workers / "unit" / "outcome.json").read_text(encoding="utf-8"))
        return code, err, outcome, workers, repo

    def test_fix_turn_repairs_failed_acceptance(self):
        code, err, outcome, workers, _ = self.run_acceptance_plan("repair", "repair")
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["provider"], "codex")
        self.assertTrue((workers / "unit.attempt-1-codex-fix" / "outcome.json").is_file())
        self.assertEqual(len(outcome["failover"]), 1)
        entry = outcome["failover"][0]
        self.assertTrue(entry["fix"])
        self.assertEqual((entry["from"], entry["to"]), ("codex", "codex"))
        self.assertEqual(entry["reason"], "acceptance failed; fix turn 1")

        wt = Path(outcome["worktree"])
        prompt2 = (wt / "prompt_2.txt").read_text(encoding="utf-8")
        self.assertIn("## Acceptance check failed", prompt2)
        self.assertIn("expected good, got bad", prompt2)
        self.assertEqual((wt / ".calls").read_text(encoding="utf-8"), "2")

    def test_fix_turn_keeps_previous_changes(self):
        code, err, outcome, _, _ = self.run_acceptance_plan("keep", "keep_changes")
        self.assertEqual(code, 0, err)
        wt = Path(outcome["worktree"])
        self.assertEqual((wt / "seen_first.txt").read_text(encoding="utf-8"), "from-first-attempt")

    def test_acceptance_retries_zero_disables(self):
        code, _, outcome, workers, _ = self.run_acceptance_plan("zero", "always_bad", acceptanceRetries=0)
        self.assertEqual(code, 1)
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertFalse(list(workers.glob("unit.attempt-*")))
        self.assertNotIn("failover", outcome)
        self.assertEqual((Path(outcome["worktree"]) / ".calls").read_text(encoding="utf-8"), "1")

    def test_retries_cap_at_setting(self):
        code, _, outcome, workers, _ = self.run_acceptance_plan("cap2", "always_bad", acceptanceRetries=2)
        self.assertEqual(code, 1)
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertEqual((Path(outcome["worktree"]) / ".calls").read_text(encoding="utf-8"), "3")
        self.assertTrue((workers / "unit.attempt-1-codex-fix" / "outcome.json").is_file())
        self.assertTrue((workers / "unit.attempt-2-codex-fix" / "outcome.json").is_file())
        self.assertEqual(len(outcome["failover"]), 2)
        self.assertEqual([e["reason"] for e in outcome["failover"]], [
            "acceptance failed; fix turn 1",
            "acceptance failed; fix turn 2",
        ])

    def test_free_proposal_units_do_not_get_fix_turns(self):
        self.set_policy(order=("codex",))
        repo = self.init_repo()
        fake = self.root / "fake_free_cli.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")
        run_dir = self.root / "free-run"
        run_dir.mkdir()
        (run_dir / "workers").mkdir()
        state = runner.BatchState(
            run_dir / "state.json",
            {
                "version": runner.STATE_VERSION,
                "runId": "free1234",
                "status": "running",
                "policyPath": str(self.policy),
                "allowLowQuota": True,
                "workers": {"unit": {"id": "unit", "provider": "custom", "status": "queued"}},
            },
        )
        tracker = runner.BudgetTracker({}, None, 1, 1, state)
        worker = {
            "id": "unit",
            "provider": "custom",
            "requestedProvider": "freellmapi",
            "mode": "write",
            "cwd": str(repo),
            "timeoutSeconds": 60,
            "isolate": True,
            "seedPaths": [],
            "model": None,
            "effort": None,
            "tier": "cheap",
            "resume": None,
            "mcp": False,
            "claudeSkills": False,
            "idleTimeoutSeconds": None,
            "pathGuard": None,
            "acceptance": {
                "command": sys.executable,
                "args": [
                    "-c",
                    "from pathlib import Path; import sys; "
                    "sys.exit(0 if Path('output.txt').read_text(encoding='utf-8').strip() == 'good' else 1)",
                ],
                "cwd": None,
                "timeoutSeconds": 60,
            },
            "acceptanceRetries": 2,
            "requires": [],
            "allowCommands": [],
            "allowCommandsExplicit": False,
            "allowedPaths": ["output.txt"],
            "freeProposal": True,
            "freellmBaseUrl": "http://127.0.0.1:1/v1",
            "freellmOriginal": {
                "id": "unit",
                "provider": "codex",
                "mode": "write",
                "cwd": str(repo),
                "timeoutSeconds": 60,
                "isolate": True,
                "seedPaths": [],
                "model": None,
                "effort": None,
                "tier": "cheap",
                "resume": None,
                "mcp": False,
                "claudeSkills": False,
                "idleTimeoutSeconds": None,
                "pathGuard": None,
                "acceptance": None,
                "requires": [],
                "allowCommands": [],
                "allowCommandsExplicit": False,
                "task": "Write output.txt with good.",
            },
            "task": "Write output.txt with good.",
            "trust": {"allowUnsafe": False, "cwdRoots": [], "workerEnv": []},
        }

        def invocation(w, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), w["provider"], str(result), "free_proposal"], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation), \
                mock.patch.object(runner, "available_builtin_providers", return_value=[]):
            outcome = runner.run_worker_with_failover(
                worker, "free1234", run_dir, state, {}, runner.threading.Lock(),
                runner.ProcessRegistry(), tracker, runner.CheckoutRegistry(),
            )
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertFalse(list((run_dir / "workers").glob("unit.attempt-*-fix")))
        self.assertEqual((Path(outcome["worktree"]) / ".calls").read_text(encoding="utf-8"), "1")

    def test_validate_rejects_bad_acceptance_retries(self):
        self.set_policy()
        policy = runner.load_policy(self.policy)
        for bad in (-1, 4, "x", True):
            with self.subTest(value=bad):
                path = self.plan("bad-retries", acceptanceRetries=bad)
                with self.assertRaisesRegex(runner.PlanError, "acceptanceRetries must be between 0 and 3"):
                    runner.validate_plan(runner.read_json(path), path, policy, policy_path=self.policy)

    def test_budget_blocks_fix_turn(self):
        code, _, outcome, workers, _ = self.run_acceptance_plan(
            "budget", "repair", acceptanceRetries=1, _plan={"budget": {"maxCalls": 1}}
        )
        self.assertEqual(code, 1)
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertFalse(list(workers.glob("unit.attempt-*")))
        self.assertEqual((Path(outcome["worktree"]) / ".calls").read_text(encoding="utf-8"), "1")


if __name__ == "__main__":
    unittest.main()
