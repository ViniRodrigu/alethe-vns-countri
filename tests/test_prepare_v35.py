import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_failover import Base, runner

WORKER = """
import json, sys
from pathlib import Path
sys.stdin.read()
Path("code.txt").write_text("unformatted", encoding="utf-8")
Path(sys.argv[1]).write_text("STATUS: DONE\\nSUMMARY: Finished.", encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "result": "STATUS: DONE\\nSUMMARY: Finished."}))
"""

CHECK = "from pathlib import Path; assert Path('code.txt').read_text(encoding='utf-8') == 'formatted'"


def python_step(code):
    return {"command": sys.executable, "args": ["-c", code]}


def write_step(name, text):
    return python_step(f"from pathlib import Path; Path('{name}').write_text('{text}', encoding='utf-8')")


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                          check=True, capture_output=True).stdout.decode("utf-8").strip()


class PrepareRunTest(Base):
    def run_unit(self, prepare, check=CHECK, **worker):
        self.set_policy()
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "commit", "--allow-empty", "-qm", "fixture")
        fake = self.root / "writer.py"
        fake.write_text(WORKER, encoding="utf-8")
        path = self.plan("prepare-plan", mode="write", isolate=True, cwd=str(repo), task="Write the fixture.",
                         acceptance={**python_step(check), "prepare": prepare}, **worker)
        run_dir = self.root / "run"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", path, "--run-dir", run_dir, "--policy", self.policy)
        folder = run_dir / "workers" / "unit"
        return code, err, json.loads((folder / "outcome.json").read_text(encoding="utf-8")), folder

    def test_prepare_makes_acceptance_pass_and_lands_in_the_diff(self):
        code, err, outcome, folder = self.run_unit(
            [write_step("code.txt", "formatted"), python_step("print('formatter ran')")],
            allowedPaths=["code.txt"])
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual([(step["exitCode"], step["timedOut"]) for step in outcome["prepare"]],
                         [(0, False), (0, False)])
        self.assertIn("+formatted", (folder / "diff.patch").read_text(encoding="utf-8"))
        self.assertIn("formatter ran", (folder / "prepare.log").read_text(encoding="utf-8"))

    def test_failing_prepare_is_recorded_and_acceptance_still_runs(self):
        code, err, outcome, _ = self.run_unit(
            [python_step("raise SystemExit(7)"), write_step("code.txt", "formatted")])
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["prepare"][0]["exitCode"], 7)
        self.assertEqual(outcome["prepare"][0]["command"][0], sys.executable)
        self.assertTrue(outcome["acceptance"]["passed"])

    def test_prepare_timeout_is_recorded_and_acceptance_still_runs(self):
        slow = {**python_step("import time; time.sleep(30)"), "timeoutSeconds": 1}
        _, _, outcome, _ = self.run_unit([slow], check="pass")
        self.assertTrue(outcome["prepare"][0]["timedOut"])
        self.assertTrue(outcome["acceptance"]["passed"])

    def test_prepare_outside_allowed_paths_is_a_scope_violation(self):
        _, _, outcome, _ = self.run_unit([write_step("other.txt", "x")], allowedPaths=["code.txt"])
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "scope_violation"))
        self.assertEqual([item["path"] for item in outcome["scopeViolations"]], ["other.txt"])
        self.assertIsNone(outcome["acceptance"])

    def test_fix_turn_runs_prepare_again(self):
        _, _, outcome, folder = self.run_unit([python_step("print('again')")], acceptanceRetries=1)
        self.assertEqual(outcome["failureKind"], "acceptance_failed")
        self.assertTrue(outcome["failover"][-1]["fix"])
        self.assertEqual(outcome["prepare"][0]["exitCode"], 0)
        self.assertIn("again", (folder / "prepare.log").read_text(encoding="utf-8"))


class PrepareValidationTest(unittest.TestCase):
    def validate(self, prepare):
        return runner.validate_acceptance({"command": "php", "prepare": prepare}, "unit", "write")

    def test_defaults_and_revalidation(self):
        acceptance = self.validate([{"command": "php"}])
        self.assertEqual(acceptance["prepare"], [{"command": "php", "args": [], "timeoutSeconds": 300}])
        self.assertEqual(runner.validate_acceptance(acceptance, "unit", "write"), acceptance)

    def test_rejects_bad_entries(self):
        for prepare in (
            [{"command": "php"}] * 4,
            [{"command": "tool.cmd", "args": ["A|B"]}],
            [{"command": "cmd", "args": ["/c", "a&b"]}],
            [{"command": "php", "cwd": "src"}],
            [{"command": "php", "timeoutSeconds": 3601}],
            [{"command": "php", "timeoutSeconds": 0}],
            [{"args": []}],
            {"command": "php"},
        ):
            with self.subTest(prepare=prepare), self.assertRaises(runner.PlanError):
                self.validate(prepare)


class NestedWorktreeTest(Base):
    def test_worktree_of_a_worktree_is_not_nested_and_starts_at_its_head(self):
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "commit", "--allow-empty", "-qm", "base")
        inner = repo / ".alethe" / "worktrees" / "x"
        git(repo, "worktree", "add", "--detach", str(inner), "HEAD")
        (inner / "inner.txt").write_text("committed", encoding="utf-8")
        git(inner, "add", "inner.txt")
        git(inner, "commit", "-qm", "inner")
        (inner / "seed.txt").write_text("seeded", encoding="utf-8")

        target = runner.prepare_worktree({"cwd": str(inner), "id": "next", "seedPaths": ["seed.txt"]}, "run")

        self.assertEqual(target.parent, (repo / ".alethe" / "worktrees").resolve())
        self.assertEqual(git(target, "rev-parse", "HEAD"), git(inner, "rev-parse", "HEAD"))
        self.assertNotEqual(git(target, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD"))
        self.assertEqual((target / "seed.txt").read_text(encoding="utf-8"), "seeded")

    def test_unrelated_outer_repository_is_not_used(self):
        outer = self.root / "outer"
        inner = outer / ".alethe" / "worktrees" / "x"
        inner.mkdir(parents=True)
        for repo in (outer, inner):
            git(repo, "init", "-q")
            git(repo, "commit", "--allow-empty", "-qm", "base")

        target = runner.prepare_worktree({"cwd": str(inner), "id": "next", "seedPaths": []}, "run")

        self.assertEqual(target.parent, (inner / ".alethe" / "worktrees").resolve())


if __name__ == "__main__":
    unittest.main()
