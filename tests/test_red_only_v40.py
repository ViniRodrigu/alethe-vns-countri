import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from test_failover import Base, runner


FAKE_WRITER = r'''
import json, sys
from pathlib import Path
result, counter, behavior = map(str, sys.argv[1:])
sys.stdin.read()
counter = Path(counter)
count = int(counter.read_text(encoding="utf-8")) + 1 if counter.exists() else 1
counter.write_text(str(count), encoding="utf-8")
Path("tests").mkdir(exist_ok=True)
Path("tests/test_feature.py").write_text("from app import answer\nassert answer() == 42\n", encoding="utf-8")
if behavior == "mixed" or (count > 1 and behavior != "always_red"):
    Path("app.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
text = "STATUS: DONE\nSUMMARY: " + ("New tests are failing; stopped at TDD red." if count == 1 or behavior == "always_red" else "Tests pass.")
Path(result).write_text(text, encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "session_id": "session-red", "result": text,
                  "usage": {"input_tokens": 2, "output_tokens": 3}}))
'''


class RedOnlyV40Test(Base):
    def setUp(self):
        super().setUp()
        saved = os.environ.pop(runner.WORKER_ENV_FLAG, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, runner.WORKER_ENV_FLAG, saved)

    def run_red(self, behavior="repair", acceptance=True, **fields):
        self.set_policy(order=("codex", "claude"))
        repo = self.root / "repo"
        repo.mkdir()
        for args in (("init", "-q"), ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                                       "commit", "--allow-empty", "-qm", "init")):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        fake = self.root / "fake_writer.py"
        fake.write_text(FAKE_WRITER, encoding="utf-8")
        counter = self.root / "calls.txt"
        plan_budget = fields.pop("plan_budget", None)
        worker = {"id": "unit", "provider": "codex", "mode": "write", "isolate": True,
                  "cwd": str(repo), "task": "Implement answer() returning 42.", "finalize": False, **fields}
        if acceptance:
            worker["acceptance"] = {"command": sys.executable,
                                    "args": ["-c", "import sys; sys.path.insert(0, '.'); "
                                             "exec(open('tests/test_feature.py', encoding='utf-8').read())"]}
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"version": 1, "strategy": "economy", "budget": plan_budget or {},
                                    "workers": [worker]}), encoding="utf-8")
        run_dir = self.root / "run"
        invocations = []

        def invocation(w, cwd, worker_dir, *args):
            invocations.append({"resume": w.get("resume"), "cwd": str(cwd), "task": w["task"]})
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), str(result), str(counter), behavior], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", plan, "--run-dir", run_dir, "--policy", self.policy)
        outcome = runner.read_json(run_dir / "workers/unit/outcome.json")
        return code, err, outcome, run_dir, invocations

    def test_red_resumes_session_preserves_tests_and_records_outcome_state(self):
        code, err, outcome, run_dir, calls = self.run_red()
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertTrue(outcome["redOnlyResumed"])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]["resume"], "session-red")
        self.assertEqual(calls[0]["cwd"], calls[1]["cwd"])
        self.assertIn(runner.RED_ONLY_PROMPT, calls[1]["task"])
        first = runner.read_json(run_dir / "workers/unit.attempt-1-codex-fix/outcome.json")
        self.assertEqual(first["failureKind"], "red_only")
        state = runner.read_json(run_dir / "state.json")
        self.assertTrue(state["workers"]["unit"]["redOnlyResumed"])
        self.assertEqual(state["budgetUsage"]["calls"], 2)
        self.assertEqual((Path(outcome["worktree"]) / "tests/test_feature.py").read_text(encoding="utf-8"),
                         "from app import answer\nassert answer() == 42\n")

    def test_nonresumable_provider_gets_fresh_fix_in_same_worktree(self):
        with mock.patch.dict(runner.PROVIDER_CAPABILITIES, {"codex": {"resume": False}}):
            code, err, outcome, _, calls = self.run_red()
        self.assertEqual(code, 0, err)
        self.assertTrue(outcome["redOnlyResumed"])
        self.assertIsNone(calls[1]["resume"])
        self.assertEqual(calls[0]["cwd"], calls[1]["cwd"])

    def test_only_one_red_resume_even_with_more_acceptance_retries(self):
        code, _, outcome, run_dir, calls = self.run_red("always_red", acceptanceRetries=3)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(outcome["failureKind"], "red_only")
        self.assertTrue(outcome["redOnlyResumed"])
        report = runner.build_report([run_dir])
        self.assertIn("red_only", runner.render_brief(report))

    def test_result_reports_red_without_acceptance(self):
        code, err, outcome, _, calls = self.run_red(acceptance=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 2)
        self.assertTrue(outcome["redOnlyResumed"])

    def test_batch_budget_prevents_red_resume(self):
        code, _, outcome, run_dir, calls = self.run_red(plan_budget={"maxCalls": 1})
        self.assertEqual(code, 1)
        self.assertEqual(outcome["failureKind"], "red_only")
        self.assertFalse(outcome.get("redOnlyResumed"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(runner.read_json(run_dir / "state.json")["workers"]["unit"]["failureKind"], "red_only")

    def test_unit_budget_prevents_red_resume(self):
        code, _, outcome, _, calls = self.run_red(budget={"maxCalls": 1})
        self.assertEqual(code, 1)
        self.assertEqual(outcome["failureKind"], "red_only")
        self.assertFalse(outcome.get("redOnlyResumed"))
        self.assertEqual(len(calls), 1)

    def test_mixed_production_diff_is_not_red_only(self):
        code, err, outcome, _, calls = self.run_red("mixed")
        self.assertEqual(code, 0, err)
        self.assertIsNone(outcome["failureKind"])
        self.assertEqual(len(calls), 1)

    def test_path_detection_and_failure_evidence(self):
        for path in ("tests/a.py", "test/a.py", "spec/a.rb", "src/__tests__/a.js", "src/a.test.ts", "src/a_spec.rb"):
            with self.subTest(path=path), mock.patch.object(runner, "run_git", return_value=(path + "\0").encode()):
                self.assertTrue(runner.red_only_diff(self.root, "", {"passed": False}))
                self.assertFalse(runner.red_only_diff(self.root, "Tests pass.", {"passed": True}))
                self.assertTrue(runner.red_only_diff(self.root, "The new tests fail as expected.", None))
        for diff in (b"", b"tests/a.py\0src/app.py\0", b"src/app.py\0"):
            with self.subTest(diff=diff), mock.patch.object(runner, "run_git", return_value=diff):
                self.assertFalse(runner.red_only_diff(self.root, "Tests are failing.", None))


class ClaudeChecksV40Test(Base):
    def invocation(self, mode="write", help_text="--allowedTools --permission-prompts --disallowedTools", **fields):
        worker = {"id": "unit", "provider": "claude", "mode": mode, "model": None, "effort": None,
                  "resume": None, "mcp": False, "task": "Implement and check.", "allowCommands": [],
                  "allowCommandsExplicit": True, **fields}
        with mock.patch.object(runner, "resolve_executable", return_value="claude"), \
                mock.patch.object(runner, "launch_command", return_value=["claude"]), \
                mock.patch.object(runner, "command_help", return_value=help_text):
            return runner.build_invocation(worker, self.root, self.root, {}, None, 60)[0]

    def test_writer_allows_acceptance_and_explicit_checks(self):
        args = self.invocation(allowCommands=["npm run lint", "npm run lint"],
                               acceptance={"command": "python", "args": ["-m", "unittest", "tests.test_feature"]})
        self.assertIn("--allowedTools", args)
        self.assertIn("Bash(npm run lint:*)", args)
        self.assertIn("Bash(python -m unittest tests.test_feature:*)", args)
        self.assertEqual(args.count("Bash(npm run lint:*)"), 1)
        self.assertIn("acceptEdits", args)
        self.assertEqual(args[args.index("--permission-prompts") + 1], "none")
        self.assertNotIn("Bash", args)

    def test_writer_uses_same_project_check_detection_as_agy(self):
        with mock.patch.object(runner, "project_commands", return_value=["npm test"]) as detect:
            args = self.invocation(allowCommandsExplicit=False)
        detect.assert_called_once_with(self.root)
        self.assertIn("Bash(npm test:*)", args)

    def test_readonly_never_gets_bash_allowances(self):
        args = self.invocation(mode="read-only", allowCommands=["npm test"],
                               acceptance={"command": "python", "args": ["-m", "unittest"]})
        self.assertNotIn("--allowedTools", args)
        self.assertFalse(any(arg.startswith("Bash(") for arg in args))

    def test_old_cli_and_explicit_empty_list_do_not_get_allowances(self):
        self.assertNotIn("--allowedTools", self.invocation(help_text="--permission-prompts", allowCommands=["npm test"]))
        with mock.patch.object(runner, "project_commands") as detect:
            self.assertNotIn("--allowedTools", self.invocation())
        detect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
