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

    def _run_delegate(
        self,
        name,
        mode_arg,
        *,
        extra_cli_args=(),
        strategy="delegate",
        budget=None,
        child_invocations=None,
        acceptance=None,
    ):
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
        if acceptance is not None:
            worker["acceptance"] = acceptance
        plan_path = self.root / f"{name}.json"
        plan_path.write_text(
            json.dumps({"version": 1, "strategy": "economy", "workers": [worker]}),
            encoding="utf-8",
        )
        run_dir = self.root / f"{name}-run"
        child_map = child_invocations or {}

        def invocation(w, cwd, wd, *args):
            result = wd / "result.md"
            if w["id"] in child_map:
                spec = child_map[w["id"]]
                cli_args = spec(w, cwd, wd, run_dir) if callable(spec) else spec
                return [sys.executable, str(FAKE_CLI), *cli_args], True, "jsonl", result
            if w["id"] != "u-big":
                return [sys.executable, str(FAKE_CLI), "child-write", f"src/{w['id']}.txt"], True, "jsonl", result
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

    def _write_subplan_fixture(self, name, workers, **extra):
        path = self.root / f"{name}-subplan.json"
        path.write_text(
            json.dumps({"version": 1, "strategy": "parallel", "workers": workers, **extra}),
            encoding="utf-8",
        )
        return path

    def test_delegate_happy_path(self):
        subplan = self._write_subplan_fixture(
            "happy",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "task": "Write p1.",
                },
                {
                    "id": "p2",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p2.txt"],
                    "task": "Write p2.",
                },
            ],
        )
        code, err, outcome, worker_dir = self._run_delegate(
            "happy", "delegate-ok", extra_cli_args=("--subplan", str(subplan))
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertTrue((worker_dir / "children" / "state.json").is_file())
        diff_text = (worker_dir / "diff.patch").read_text(encoding="utf-8")
        self.assertIn("src/p1.txt", diff_text)
        self.assertIn("src/p2.txt", diff_text)
        audit_prompt = (worker_dir / "audit-prompt.txt").read_text(encoding="utf-8")
        self.assertIn("p1", audit_prompt)
        self.assertIn("p2", audit_prompt)
        self.assertEqual([c["id"] for c in outcome["children"]], ["p1", "p2"])
        self.assertEqual(outcome["blockedParts"], [])
        self.assertIn("subMasterMetrics", outcome["delegate"])
        self.assertIn("childrenBudget", outcome["delegate"])
        self.assertIn("auditReserve", outcome["delegate"])

    def test_delegate_partial(self):
        code, _, outcome, worker_dir = self._run_delegate("partial", "delegate-blocked")
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "partial")
        self.assertEqual(outcome["blockedParts"][0]["id"], "p2")
        self.assertEqual(outcome["blockedParts"][0]["reason"], "aceite falhou")
        state = json.loads((worker_dir.parent.parent / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "partial")

    def test_second_delegate_blocks(self):
        code, _, outcome, worker_dir = self._run_delegate("twice", "delegate-twice")
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "partial")
        reasons = [part["reason"] for part in outcome["blockedParts"]]
        self.assertIn("pediu outra sub-onda", reasons)
        self.assertTrue((worker_dir / "children" / "state.json").is_file())
        self.assertFalse((worker_dir / "children" / "workers" / "u-big").exists())

        fail_acc = {
            "command": sys.executable,
            "args": ["-c", "import sys; sys.exit(1)"],
        }
        code_fail, _, outcome_fail, _ = self._run_delegate(
            "twice-fail", "delegate-twice", acceptance=fail_acc
        )
        self.assertNotEqual(code_fail, 0)
        self.assertEqual(outcome_fail["status"], "failed")
        self.assertIn("pediu outra sub-onda", [p["reason"] for p in outcome_fail["blockedParts"]])

    def test_audit_reserve_respected(self):
        fail_acc = {
            "command": sys.executable,
            "args": ["-c", "import sys; sys.exit(1)"],
        }
        subplan = self._write_subplan_fixture(
            "reserve",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "acceptance": fail_acc,
                    "acceptanceRetries": 1,
                    "task": "Write p1.",
                },
                {
                    "id": "p2",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p2.txt"],
                    "acceptance": fail_acc,
                    "acceptanceRetries": 1,
                    "task": "Write p2.",
                },
            ],
            maxConcurrent=1,
        )
        _, _, outcome, worker_dir = self._run_delegate(
            "reserve",
            "delegate-ok",
            extra_cli_args=("--subplan", str(subplan)),
            budget={"maxCalls": 3},
        )
        children_state = json.loads((worker_dir / "children" / "state.json").read_text(encoding="utf-8"))
        self.assertLessEqual(children_state["budgetUsage"]["calls"], 2)
        self.assertTrue((worker_dir / "audit-prompt.txt").is_file())
        self.assertEqual(outcome["status"], "partial")

    def test_budget_exhausted_children(self):
        subplan = self._write_subplan_fixture(
            "overbudget",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "task": "Write p1.",
                }
            ],
            budget={"maxCalls": 10},
        )
        code, _, outcome, worker_dir = self._run_delegate(
            "overbudget",
            "delegate-ok",
            extra_cli_args=("--subplan", str(subplan)),
            budget={"maxCalls": 5},
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["failureKind"], "subplan_rejected")
        self.assertTrue((worker_dir / "subplan-retry-prompt.txt").is_file())

    def test_child_conflict_reported(self):
        subplan = self._write_subplan_fixture(
            "conflict",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/keep.txt"],
                    "task": "Edit keep.txt as p1.",
                },
                {
                    "id": "p2",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/keep.txt"],
                    "task": "Edit keep.txt as p2.",
                },
            ],
            maxConcurrent=1,
        )
        code, err, outcome, worker_dir = self._run_delegate(
            "conflict",
            "delegate-ok",
            extra_cli_args=("--subplan", str(subplan)),
            child_invocations={
                "p1": ["child-write", "src/keep.txt", "from p1\n"],
                "p2": ["child-write", "src/keep.txt", "from p2\n"],
            },
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        by_id = {c["id"]: c for c in outcome["children"]}
        self.assertIsNone(by_id["p1"]["conflict"])
        self.assertTrue(by_id["p2"]["conflict"])
        self.assertTrue((worker_dir / "children" / "workers" / "p2" / "diff.patch").is_file())
        audit_prompt = (worker_dir / "audit-prompt.txt").read_text(encoding="utf-8")
        self.assertIn(by_id["p2"]["conflict"].splitlines()[0], audit_prompt)

    def test_stop_during_subwave(self):
        subplan = self._write_subplan_fixture(
            "stop",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "task": "Write p1.",
                },
                {
                    "id": "p2",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p2.txt"],
                    "task": "Write p2.",
                },
            ],
            maxConcurrent=1,
        )

        def stop_on_p1(_w, _cwd, _wd, run_dir):
            (run_dir / runner.STOP_FILE).write_text("stop\n", encoding="utf-8")
            return ["sleep", "0.2"]

        code, _, outcome, worker_dir = self._run_delegate(
            "stop",
            "delegate-ok",
            extra_cli_args=("--subplan", str(subplan)),
            child_invocations={"p1": stop_on_p1},
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertIn("stopped on request", outcome["error"] or "")
        self.assertFalse((worker_dir / "audit-prompt.txt").exists())


if __name__ == "__main__":
    unittest.main()
