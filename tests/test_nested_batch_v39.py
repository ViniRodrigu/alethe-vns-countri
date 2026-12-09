import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_failover import Base, ROOT, runner


FAKE_CLI = ROOT / "tests" / "fake_cli.py"


class NestedBatchTest(Base):
    def setUp(self):
        super().setUp()
        saved = os.environ.pop(runner.WORKER_ENV_FLAG, None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, runner.WORKER_ENV_FLAG, saved)
        self.set_policy(order=("claude", "codex"))

    def _write_subplan(self, name: str, count: int = 2) -> Path:
        path = self.root / f"{name}.json"
        workers = [
            {
                "id": f"c{i}",
                "provider": "claude",
                "mode": "read-only",
                "cwd": str(self.root),
                "task": f"Read fixture {i}.",
            }
            for i in range(1, count + 1)
        ]
        path.write_text(
            json.dumps({"version": 1, "strategy": "parallel", "workers": workers}),
            encoding="utf-8",
        )
        return path

    def _fake_claude_invocation(self, worker, cwd, worker_dir, *args):
        result = worker_dir / "result.md"
        return [sys.executable, str(FAKE_CLI), "claude"], True, "jsonl", result

    def test_nested_charges_parent(self):
        code, out, err = self.call("new", "Parent orchestration")
        self.assertEqual(code, 0, err)
        orch_dir = Path(json.loads(out)["folder"])
        self.assertEqual(runner.current_folder().resolve(), orch_dir.resolve())

        parent_run_dir = orch_dir / "01-wave"
        children_dir = parent_run_dir / "workers" / "u" / "children"
        parent_tracker = runner.BudgetTracker({"maxCalls": 5}, max_concurrent=1, workers=1)
        nested = runner.NestedRun(
            parent_tracker=parent_tracker,
            parent_worker_id="u",
            parent_run_dir=parent_run_dir,
            stop_file=parent_run_dir / runner.STOP_FILE,
        )
        subplan = self._write_subplan("subplan_ok", count=2)
        with mock.patch.object(runner, "build_invocation", side_effect=self._fake_claude_invocation):
            rc = runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)
        self.assertEqual(rc, 0)
        self.assertEqual(parent_tracker.calls, 2)
        self.assertTrue(parent_tracker.tokens_seen)
        self.assertGreater(parent_tracker.reported_tokens, 0)
        self.assertEqual(runner.current_folder().resolve(), orch_dir.resolve())
        self.assertTrue((children_dir / "state.json").is_file())

    def test_nested_runs_in_thread_and_prints_nothing(self):
        import contextlib, io, threading
        parent_run_dir = self.root / "parent-run-thread"
        parent_run_dir.mkdir(parents=True)
        children_dir = parent_run_dir / "workers" / "u" / "children"
        parent_tracker = runner.BudgetTracker({"maxCalls": 5}, max_concurrent=1, workers=1)
        nested = runner.NestedRun(parent_tracker, "u", parent_run_dir, parent_run_dir / runner.STOP_FILE)
        subplan = self._write_subplan("subplan_thread", count=1)
        out = io.StringIO()
        result = {}

        def body():
            with mock.patch.object(runner, "build_invocation", side_effect=self._fake_claude_invocation):
                result["rc"] = runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)

        with contextlib.redirect_stdout(out):
            thread = threading.Thread(target=body)
            thread.start()
            thread.join(60)
        self.assertEqual(result.get("rc"), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertTrue((children_dir / "state.json").is_file())

    def test_nested_respects_parent_stop(self):
        parent_run_dir = self.root / "parent-run"
        parent_run_dir.mkdir(parents=True)
        stop_file = parent_run_dir / runner.STOP_FILE
        stop_file.write_text("stop\n", encoding="utf-8")

        children_dir = parent_run_dir / "workers" / "u" / "children"
        parent_tracker = runner.BudgetTracker({"maxCalls": 5}, max_concurrent=1, workers=1)
        nested = runner.NestedRun(
            parent_tracker=parent_tracker,
            parent_worker_id="u",
            parent_run_dir=parent_run_dir,
            stop_file=stop_file,
        )
        subplan = self._write_subplan("subplan_stop", count=2)
        with mock.patch.object(runner, "build_invocation", side_effect=AssertionError("must not invoke")):
            rc = runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)
        self.assertEqual(rc, 1)
        self.assertEqual(parent_tracker.calls, 0)
        state = json.loads((children_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "stopped")

    def test_orchestration_usage_counts_children(self):
        orch = self.root / "orch"
        orch.mkdir()
        runner.atomic_write_json(
            orch / runner.ORCHESTRATION_BUDGET_FILE,
            {"version": 1, "limits": {"maxCalls": 6}},
        )
        wave1 = orch / "01-wave"
        wave1.mkdir(parents=True)
        parent_state = runner.BatchState(
            wave1 / "state.json",
            {
                "version": 1,
                "status": "running",
                "workers": {"u": {"id": "u", "provider": "claude", "status": "running"}},
            },
        )
        parent_tracker = runner.BudgetTracker({"maxCalls": 10}, max_concurrent=1, workers=1, state=parent_state)
        refusal, _ = parent_tracker.admit("u")
        self.assertIsNone(refusal)
        parent_tracker.charge("u", {"totalCostUsd": 0.1, "usage": {"input_tokens": 100, "output_tokens": 0}})

        nested = runner.NestedRun(
            parent_tracker=parent_tracker,
            parent_worker_id="u",
            parent_run_dir=wave1,
            stop_file=wave1 / runner.STOP_FILE,
        )
        subplan = self._write_subplan("subplan_usage", count=2)
        children_dir = wave1 / "workers" / "u" / "children"
        with mock.patch.object(runner, "build_invocation", side_effect=self._fake_claude_invocation):
            rc = runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)
        self.assertEqual(rc, 0)
        parent_tracker.finish("u", {})
        parent_state.finish("done", {"budgetUsage": parent_tracker.usage()})

        usage = runner.orchestration_usage(orch)
        self.assertEqual(usage["runs"], 1)
        # 1 sub-master turn + 2 forwarded child calls = 3 (not 5 from double-counting children/state.json).
        self.assertEqual(usage["calls"], 3)
        # fake_cli claude reports 1200 + 3000 + 800 = 5000 tokens and $0.0421 per child.
        self.assertEqual(usage["reportedTokens"], 10100)
        self.assertAlmostEqual(usage["reportedCostUsd"], 0.1842, places=6)

        # Wave 2 must still be admitted under maxCalls=6 (3 calls used, 3 remaining).
        import contextlib, io
        wave2 = orch / "02-wave"
        subplan2 = self._write_subplan("subplan_wave2", count=1)
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(runner, "build_invocation", side_effect=self._fake_claude_invocation):
            rc2 = runner.run_batch(subplan2, wave2, self.policy, None)
        self.assertEqual(rc2, 0)

    def test_nested_ignores_outer_budget_and_validates_run_dir(self):
        parent_run_dir = self.root / "parent-run"
        worker_dir = parent_run_dir / "workers" / "u"
        worker_dir.mkdir(parents=True)
        runner.atomic_write_json(
            worker_dir / runner.ORCHESTRATION_BUDGET_FILE,
            {"version": 1, "limits": {"maxCalls": 0}},
        )
        children_dir = worker_dir / "children"
        parent_tracker = runner.BudgetTracker({"maxCalls": 5})
        nested = runner.NestedRun(
            parent_tracker=parent_tracker,
            parent_worker_id="u",
            parent_run_dir=parent_run_dir,
            stop_file=parent_run_dir / runner.STOP_FILE,
        )
        subplan = self._write_subplan("subplan_outer", count=1)
        with self.assertRaises(runner.PlanError):
            runner.run_batch(subplan, self.root / "wrong-dir", self.policy, None, nested=nested)
        with mock.patch.object(runner, "build_invocation", side_effect=self._fake_claude_invocation):
            rc = runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)
        self.assertEqual(rc, 0)
        state = json.loads((children_dir / "state.json").read_text(encoding="utf-8"))
        self.assertIsNone(state["orchestrationBudget"])

    def test_budget_tracker_forward_called_on_charge(self):
        seen = []
        tracker = runner.BudgetTracker(
            {"maxCalls": 5},
            forward=lambda wid, metrics: seen.append((wid, metrics)),
        )
        tracker.charge("c1", {"totalCostUsd": 0.12, "usage": {"input_tokens": 10}})
        self.assertEqual(seen, [("c1", {"totalCostUsd": 0.12, "usage": {"input_tokens": 10}})])


if __name__ == "__main__":
    unittest.main()
