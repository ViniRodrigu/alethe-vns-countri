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

    def test_unit_budget_deducts_submaster_and_reserves_cost_for_audit(self):
        subplan = self._write_subplan_fixture(
            "cost-reserve",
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
        self.set_policy(order=("claude", "codex"))
        repo = self.init_repo("cost-reserve-repo")
        plan_path = self.root / "cost-reserve.json"
        plan_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "strategy": "economy",
                    "budget": {"maxReportedCostUsd": 1.0},
                    "workers": [
                        {
                            "id": "u-big",
                            "provider": "claude",
                            "mode": "write",
                            "isolate": True,
                            "cwd": str(repo),
                            "allowedPaths": ["src/"],
                            "strategy": "delegate",
                            "tier": "strong",
                            "budget": {
                                "maxCalls": 4,
                                "maxReportedTokens": 1000,
                                "maxReportedCostUsd": 1.0,
                                "maxWallSeconds": 100,
                            },
                            "task": "Implement the billing module.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        run_dir = self.root / "cost-reserve-run"

        def invocation(w, cwd, wd, *args):
            result = wd / "result.md"
            if w["id"] != "u-big":
                return [
                    sys.executable, str(FAKE_CLI), "child-write", f"src/{w['id']}.txt",
                    "--tokens", "85", "--cost", "0.17",
                ], True, "jsonl", result
            if w.get("resume"):
                return [
                    sys.executable, str(FAKE_CLI), "delegate-ok",
                    "--tokens", "20", "--cost", "0.02",
                ], True, "jsonl", result
            return [
                sys.executable, str(FAKE_CLI), "delegate-ok",
                "--subplan", str(subplan), "--tokens", "900", "--cost", "0.80",
            ], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        worker_dir = run_dir / "workers" / "u-big"
        outcome = json.loads((worker_dir / "outcome.json").read_text(encoding="utf-8"))
        self.assertNotEqual(code, 0, err)
        self.assertEqual(outcome["delegate"]["childrenBudget"]["maxCalls"], 2)
        self.assertEqual(outcome["delegate"]["childrenBudget"]["maxReportedTokens"], 85)
        self.assertEqual(outcome["delegate"]["childrenBudget"]["maxReportedCostUsd"], 0.17)
        self.assertEqual(outcome["delegate"]["auditReserve"]["maxReportedCostUsd"], 0.03)
        self.assertTrue((worker_dir / "audit-prompt.txt").is_file())
        self.assertEqual(outcome["status"], "partial")
        p2_outcome = json.loads((worker_dir / "children" / "workers" / "p2" / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(p2_outcome["status"], "skipped")
        self.assertEqual(p2_outcome["failureKind"], "budget")

    def test_nested_admit_gates_on_parent_and_outer_budget(self):
        subplan = self._write_subplan_fixture(
            "outer-gate",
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
        self.set_policy(order=("claude", "codex"))
        repo = self.init_repo("outer-gate-repo")
        orch = self.root / "outer-orch"
        orch.mkdir()
        runner.atomic_write_json(
            orch / runner.ORCHESTRATION_BUDGET_FILE,
            {"version": 1, "limits": {"maxCalls": 2}},
        )
        plan_path = self.root / "outer-gate.json"
        plan_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "strategy": "economy",
                    "workers": [
                        {
                            "id": "u-big",
                            "provider": "claude",
                            "mode": "write",
                            "isolate": True,
                            "cwd": str(repo),
                            "allowedPaths": ["src/"],
                            "strategy": "delegate",
                            "tier": "strong",
                            "budget": {"maxCalls": 10},
                            "task": "Implement the billing module.",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        run_dir = orch / "01-wave"
        invoked = []

        def invocation(w, cwd, wd, *args):
            invoked.append(w["id"])
            result = wd / "result.md"
            if w["id"] != "u-big":
                return [sys.executable, str(FAKE_CLI), "child-write", f"src/{w['id']}.txt"], True, "jsonl", result
            return [sys.executable, str(FAKE_CLI), "delegate-ok", "--subplan", str(subplan)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, _ = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        self.assertNotEqual(code, 0)
        self.assertNotIn("p2", invoked)
        p2_outcome = json.loads(
            (run_dir / "workers" / "u-big" / "children" / "workers" / "p2" / "outcome.json").read_text(encoding="utf-8")
        )
        self.assertEqual(p2_outcome["status"], "skipped")
        self.assertEqual(p2_outcome["failureKind"], "budget")
        self.assertIn("orchestration budget maxCalls 2 exhausted", p2_outcome["error"])

        # Also verify parent_tracker wall-clock limit gates child admit().
        parent_tracker = runner.BudgetTracker({"maxCalls": 5, "maxWallSeconds": 1}, max_concurrent=1, workers=1)
        parent_tracker.started_clock -= 5.0
        child_tracker = runner.BudgetTracker({"maxCalls": 5}, parents=[parent_tracker], parent_prefix="u/")
        refusal, _ = child_tracker.admit("c1")
        self.assertIn("maxWallSeconds 1 exhausted", refusal or "")
        self.assertEqual(parent_tracker.calls, 0)

    def test_retried_child_forwards_all_attempts_to_parent(self):
        flag = self.root / "retry-pass.flag"
        flaky_acc = {
            "command": sys.executable,
            "args": [
                "-c",
                f"from pathlib import Path; import sys; p = Path({str(flag)!r}); "
                "first = not p.exists(); p.write_text('1'); sys.exit(1 if first else 0)",
            ],
        }
        subplan = self._write_subplan_fixture(
            "retry-child",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "acceptance": flaky_acc,
                    "acceptanceRetries": 1,
                    "task": "Write p1.",
                }
            ],
            maxConcurrent=1,
        )
        code, err, outcome, worker_dir = self._run_delegate(
            "retry-child",
            "delegate-ok",
            extra_cli_args=("--subplan", str(subplan), "--tokens", "40", "--cost", "0.04"),
            budget={"maxCalls": 5},
            child_invocations={
                "p1": ["child-write", "src/p1.txt", "ok\n", "--tokens", "100", "--cost", "0.05"],
            },
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        child_state = json.loads((worker_dir / "children" / "state.json").read_text(encoding="utf-8"))
        parent_state = json.loads((worker_dir.parent.parent / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(child_state["budgetUsage"]["calls"], 2)
        self.assertEqual(child_state["budgetUsage"]["reportedTokens"], 200)
        self.assertAlmostEqual(child_state["budgetUsage"]["reportedCostUsd"], 0.10, places=6)
        self.assertEqual(parent_state["budgetUsage"]["calls"], 4)
        self.assertEqual(parent_state["budgetUsage"]["reportedTokens"], 280)
        self.assertAlmostEqual(parent_state["budgetUsage"]["reportedCostUsd"], 0.18, places=6)

    def test_exception_after_charged_first_does_not_double_charge(self):
        with mock.patch.object(runner, "run_delegate_subwave", side_effect=RuntimeError("boom")):
            code, _, outcome, worker_dir = self._run_delegate(
                "exc-charge",
                "delegate-ok",
                extra_cli_args=("--tokens", "100", "--cost", "0.25"),
            )
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        state = json.loads((worker_dir.parent.parent / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["budgetUsage"]["calls"], 1)
        self.assertEqual(state["budgetUsage"]["reportedTokens"], 100)
        self.assertAlmostEqual(state["budgetUsage"]["reportedCostUsd"], 0.25, places=6)

    def test_stop_during_subplan_retry_marks_stopped(self):
        stop_file = self.root / "stop-retry-run" / runner.STOP_FILE
        code, _, outcome, worker_dir = self._run_delegate(
            "stop-retry",
            "delegate-bad-scope",
            extra_cli_args=("--stop-on-retry", str(stop_file)),
        )
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["failureKind"], "stopped")
        self.assertEqual(outcome["error"], "stopped on request")
        state = json.loads((worker_dir.parent.parent / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["status"], "stopped")

    def test_nested_failover_and_worktree_setup_respect_parent_stop(self):
        parent_stop = self.root / "parent-stop-flag"
        fail_and_stop_acc = {
            "command": sys.executable,
            "args": [
                "-c",
                f"from pathlib import Path; import sys; Path({str(parent_stop)!r}).write_text('stop\\n'); sys.exit(1)",
            ],
        }
        subplan = self._write_subplan_fixture(
            "nested-failover-stop",
            [
                {
                    "id": "p1",
                    "provider": "claude",
                    "mode": "write",
                    "isolate": True,
                    "allowedPaths": ["src/p1.txt"],
                    "acceptance": fail_and_stop_acc,
                    "acceptanceRetries": 1,
                    "task": "Write p1.",
                }
            ],
            maxConcurrent=1,
        )
        repo = self.init_repo("nested-failover-stop-repo")
        subplan_obj = json.loads(subplan.read_text(encoding="utf-8"))
        subplan_obj["workers"][0]["cwd"] = str(repo)
        subplan.write_text(json.dumps(subplan_obj), encoding="utf-8")

        parent_run_dir = self.root / "parent-failover-stop"
        parent_run_dir.mkdir(parents=True)
        children_dir = parent_run_dir / "workers" / "u" / "children"
        parent_tracker = runner.BudgetTracker({"maxCalls": 5})
        nested = runner.NestedRun(parent_tracker, "u", parent_run_dir, parent_stop)

        def invocation(w, cwd, wd, *args):
            return [sys.executable, str(FAKE_CLI), "child-write", "src/p1.txt"], True, "jsonl", wd / "result.md"

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            runner.run_batch(subplan, children_dir, self.policy, None, nested=nested)
        self.assertFalse((children_dir / "workers" / "p1.attempt-1-claude-fix").exists())
        child_state = json.loads((children_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(child_state["budgetUsage"]["calls"], 1)

        # worktreeSetup must also stop on parentStopFile.
        setup_dir = self.root / "setup-wd"
        setup_dir.mkdir()
        records = runner.run_worktree_setup(
            [{"command": sys.executable, "args": ["-c", "print('ran')"], "timeoutSeconds": 10}],
            self.root,
            setup_dir,
            stop_path=self.root / "missing-stop",
            parent_stop_path=parent_stop,
        )
        self.assertEqual(records, [])

    def test_stop_and_clean_cover_children(self):
        import time

        orch = self.root / "orphan-orch"
        wave = orch / "01-wave"
        children = wave / "workers" / "u-big" / "children"
        (wave / "workers" / "u-big").mkdir(parents=True)
        (children / "workers" / "p1").mkdir(parents=True)
        child_wt = self.root / "child-wt"
        child_wt.mkdir()

        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        start_time = runner.process_start_time(proc.pid)

        runner.atomic_write_json(
            wave / "state.json",
            {
                "version": 1,
                "status": "running",
                "runnerPid": 99999999,
                "workers": {
                    "u-big": {"id": "u-big", "provider": "claude", "status": "running", "pid": 99999998},
                },
            },
        )
        runner.atomic_write_json(
            children / "state.json",
            {
                "version": 1,
                "status": "running",
                "runnerPid": 99999999,
                "workers": {
                    "p1": {
                        "id": "p1",
                        "provider": "claude",
                        "status": "running",
                        "pid": proc.pid,
                        "processStartTime": start_time,
                        "worktree": str(child_wt),
                    },
                },
            },
        )

        payload = runner.stop_payload(orch)
        self.assertIn(str(children), payload["stopping"])
        proc.wait(timeout=10)
        child_state = json.loads((children / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(child_state["status"], "interrupted")
        self.assertEqual(child_state["workers"]["p1"]["status"], "interrupted")

        self.assertEqual(runner.cleanup_refusal(orch, time.time() + 100, []), "unfinished wave")

        runner.atomic_write_json(
            wave / "state.json",
            {
                "version": 1,
                "status": "done",
                "workers": {"u-big": {"id": "u-big", "provider": "claude", "status": "succeeded"}},
            },
        )
        runner.atomic_write_json(
            children / "state.json",
            {
                "version": 1,
                "status": "done",
                "workers": {
                    "p1": {
                        "id": "p1",
                        "provider": "claude",
                        "status": "succeeded",
                        "worktree": str(child_wt),
                    }
                },
            },
        )
        self.assertEqual(runner.cleanup_refusal(orch, time.time() + 100, []), "open worktree")

    def test_invalid_utf8_subplan_retries_and_succeeds(self):
        code, err, outcome, worker_dir = self._run_delegate("bad-utf8", "delegate-bad-utf8")
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        retry_prompt = worker_dir / "subplan-retry-prompt.txt"
        self.assertTrue(retry_prompt.is_file())
        self.assertIn("cannot read .alethe/subplan.json", retry_prompt.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in outcome["children"]], ["p1"])
        self.assertIn("src/p1.txt", (worker_dir / "diff.patch").read_text(encoding="utf-8"))

    def test_delegate_ignoring_status_cleans_subplan_and_warns(self):
        code, err, outcome, worker_dir = self._run_delegate("direct-done", "delegate-direct-done")
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["scopeViolations"], [])
        self.assertFalse((Path(outcome["worktree"]) / runner.SUBPLAN_FILE).exists())
        diff_text = (worker_dir / "diff.patch").read_text(encoding="utf-8")
        self.assertIn("src/direct.txt", diff_text)
        self.assertNotIn("subplan.json", diff_text)
        report = runner.build_report([worker_dir.parent.parent])
        worker = report["runs"][0]["workers"][0]
        self.assertIn("delegate unit completed without delegating any children", runner.concerns(worker))

    def test_audit_prompt_caps_large_conflict_and_files(self):
        many_files = [f"src/module_{i:03d}/component_{i:03d}.py" for i in range(300)]
        huge_conflict = "error: patch failed: " + ("x" * 40000)
        prompt = runner.format_audit_prompt(
            [
                {
                    "id": "p1",
                    "status": "succeeded",
                    "acceptance": "passed",
                    "files": many_files,
                    "conflict": huge_conflict,
                    "summary": "edited many files",
                }
            ]
        )
        self.assertLess(len(prompt), runner.ARGUMENT_PROMPT_LIMIT)
        self.assertLess(runner.argument_length(prompt), runner.ARGUMENT_PROMPT_LIMIT)
        self.assertIn("children/workers/p1/diff.patch", prompt)
        self.assertIn("truncated", prompt)


if __name__ == "__main__":
    unittest.main()
