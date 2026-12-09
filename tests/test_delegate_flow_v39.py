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

FAKE_CLI = TESTS_DIR / "fake_cli.py"


class DelegateFlowTest(Base):
    def setUp(self):
        super().setUp()
        saved = os.environ.pop(runner.WORKER_ENV_FLAG, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, runner.WORKER_ENV_FLAG, saved)

    def init_repo(self, name="repo"):
        repo = self.root / name
        repo.mkdir()
        (repo / "src").mkdir()
        (repo / "src" / "keep.txt").write_text("base\n", encoding="utf-8")
        for args in (
            ("init", "-q"),
            ("add", "-A"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init"),
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        return repo

    def _run_delegate(self, name, mode_arg, *, extra_cli_args=(), strategy="delegate", budget=None):
        self.set_policy(order=("claude", "codex"))
        repo = self.init_repo(f"{name}-repo")
        worker = {
            "id": "u-big",
            "provider": "claude",
            "mode": "write",
            "isolate": True,
            "cwd": str(repo),
            "allowedPaths": ["src/"],
            "task": "Implement the billing module.",
        }
        if strategy is not None:
            worker["strategy"] = strategy
            worker["tier"] = "strong"
            worker["budget"] = budget or {"maxCalls": 12, "maxReportedTokens": 2000000, "maxWallSeconds": 5400}
        plan_path = self.root / f"{name}.json"
        plan_path.write_text(
            json.dumps({"version": 1, "strategy": "economy", "workers": [worker]}),
            encoding="utf-8",
        )
        run_dir = self.root / f"{name}-run"

        def invocation(w, cwd, wd, *args):
            result = wd / "result.md"
            return [sys.executable, str(FAKE_CLI), mode_arg, *extra_cli_args], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        worker_dir = run_dir / "workers" / "u-big"
        outcome = json.loads((worker_dir / "outcome.json").read_text(encoding="utf-8"))
        return code, err, outcome, worker_dir

    def test_parse_blocked_parts(self):
        parsed = runner.parse_handoff("STATUS: DONE\nSUMMARY: ok\nBLOCKED: p3-tests: aceite falhou\n")
        self.assertEqual(parsed["workerStatus"], "DONE")
        self.assertEqual(parsed["workerSummary"], "ok")
        self.assertEqual(parsed["blockedParts"], [{"id": "p3-tests", "reason": "aceite falhou"}])

    def test_delegate_brief_present(self):
        with mock.patch.object(runner, "run_delegate_subwave", return_value={"children": [], "stopped": False}):
            _, _, _, delegate_dir = self._run_delegate("brief-del", "delegate-ok")
        delegate_prompt = (delegate_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("STATUS: DELEGATE", delegate_prompt)
        self.assertIn(".alethe/subplan.json", delegate_prompt)
        self.assertIn("11", delegate_prompt)

        _, _, _, plain_dir = self._run_delegate("brief-plain", "resume-ok", strategy=None)
        plain_prompt = (plain_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertNotIn("STATUS: DELEGATE", plain_prompt)

    def test_subplan_removed_from_diff(self):
        with mock.patch.object(runner, "run_delegate_subwave", return_value={"children": [], "stopped": False}):
            _, _, outcome, worker_dir = self._run_delegate("subplan-diff", "delegate-ok")
        worktree = Path(outcome["worktree"])
        self.assertFalse((worktree / runner.SUBPLAN_FILE).exists())
        diff_path = worker_dir / "diff.patch"
        diff_text = diff_path.read_text(encoding="utf-8") if diff_path.exists() else ""
        self.assertNotIn("subplan.json", diff_text)

    def test_subplan_rejected_twice_fails(self):
        code, _, outcome, worker_dir = self._run_delegate("bad-scope", "delegate-bad-scope")
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["failureKind"], "subplan_rejected")
        retry_prompt = worker_dir / "subplan-retry-prompt.txt"
        self.assertTrue(retry_prompt.is_file())
        self.assertIn("allowedPaths", retry_prompt.read_text(encoding="utf-8"))

    def test_delegate_needs_session(self):
        code, _, outcome, _ = self._run_delegate(
            "no-session", "delegate-ok", extra_cli_args=("--no-session",)
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("delegate needs resume", outcome["error"] or "")


if __name__ == "__main__":
    unittest.main()
