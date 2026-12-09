import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_failover import Base, runner

FAKE_CLI = TESTS_DIR / "fake_cli.py"


class ResumeTurnTest(Base):
    def setUp(self):
        super().setUp()
        saved = os.environ.pop(runner.WORKER_ENV_FLAG, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, runner.WORKER_ENV_FLAG, saved)

    def _worker(self, cwd: Path) -> dict:
        return {
            "id": "unit",
            "provider": "claude",
            "mode": "write",
            "isolate": True,
            "cwd": str(cwd),
            "task": "Initial task.",
            "timeoutSeconds": 60,
            "idleTimeoutSeconds": 30,
        }

    def test_resume_turn_writes_tagged_files(self):
        self.set_policy(order=("claude", "codex"))
        policy = runner.load_policy(self.policy)
        cwd = self.root / "work"
        cwd.mkdir()
        run_dir = self.root / "run"
        worker_dir = run_dir / "workers" / "unit"
        worker_dir.mkdir(parents=True)
        worker = self._worker(cwd)
        tracker = runner.BudgetTracker({"maxCalls": 3}, max_concurrent=1, workers=1)

        def fake_build(w, c, wd, *args):
            self.assertEqual(w.get("resume"), "sess-prev")
            return [sys.executable, str(FAKE_CLI), "resume-ok"], True, "jsonl", wd / "result.md"

        with mock.patch.object(runner, "build_invocation", side_effect=fake_build):
            result = runner.resume_session_turn(
                worker,
                "sess-prev",
                "Audit the children.",
                worker_dir,
                run_dir,
                cwd,
                "audit",
                tracker,
                policy,
            )

        self.assertEqual(result["status"], "ok")
        self.assertIsNone(result["reason"])
        self.assertIn("SUMMARY: audited", result["text"])
        self.assertEqual(result["sessionId"], "sess-resume-1")
        self.assertEqual(result["changed"], [])
        self.assertEqual(tracker.calls, 1)
        self.assertTrue((worker_dir / "audit-prompt.txt").is_file())
        self.assertEqual((worker_dir / "audit-prompt.txt").read_text(encoding="utf-8"), "Audit the children.")
        self.assertTrue((worker_dir / "audit-stdout.log").is_file())
        self.assertTrue((worker_dir / "audit-stderr.log").is_file())

    def test_resume_turn_skips_when_budget_exhausted(self):
        self.set_policy(order=("claude", "codex"))
        policy = runner.load_policy(self.policy)
        cwd = self.root / "work"
        cwd.mkdir()
        run_dir = self.root / "run"
        worker_dir = run_dir / "workers" / "unit"
        worker_dir.mkdir(parents=True)
        worker = self._worker(cwd)
        tracker = runner.BudgetTracker({"maxCalls": 1}, max_concurrent=1, workers=1)
        refusal, _ = tracker.admit("unit")
        self.assertIsNone(refusal)
        tracker.charge("unit", {})

        result = runner.resume_session_turn(
            worker,
            "sess-prev",
            "Audit the children.",
            worker_dir,
            run_dir,
            cwd,
            "audit",
            tracker,
            policy,
        )

        self.assertEqual(result["status"], "skipped")
        self.assertIn("maxCalls", result["reason"])
        self.assertEqual(tracker.calls, 1)
        self.assertFalse((worker_dir / "audit-prompt.txt").exists())


if __name__ == "__main__":
    unittest.main()
