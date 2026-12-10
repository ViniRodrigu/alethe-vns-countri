import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_fix_command_v37 as v37  # noqa: E402
from test_failover import Base, runner  # noqa: E402


class FixV40Test(Base):
    setUp = v37.FixCommandTest.setUp
    init_repo = v37.FixCommandTest.init_repo
    make_fake_writer = v37.FixCommandTest.make_fake_writer
    read_calls = v37.FixCommandTest.read_calls
    write_worker_plan = v37.FixCommandTest.write_worker_plan

    def initial_run(self, run_dir, plan=None, **overrides):
        self.log_path, invocation = self.make_fake_writer()
        patcher = mock.patch.object(runner, "build_invocation", side_effect=invocation)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plan_path = plan or self.write_worker_plan(**overrides)
        self.call("run", self.plan_path, "--run-dir", run_dir, "--policy", self.policy)

    def fix(self, *extra, worker="unit"):
        return self.call("fix", worker, "--notes", "use the right value", "--policy", self.policy, *extra)

    def planned(self, out):
        fix_dir = Path(out.strip().splitlines()[-1])
        return json.loads((fix_dir / "plan.json").read_text(encoding="utf-8"))["workers"][0]

    def test_acceptance_survives_a_deleted_plan_file(self):
        run_dir = self.root / "wave1"
        self.initial_run(run_dir)
        self.plan_path.unlink()
        code, out, err = self.fix("--run", run_dir, "--provider", "claude")
        self.assertEqual(code, 0, err)
        self.assertIn("acceptance pass", out)
        planned = self.planned(out)
        self.assertTrue(planned["acceptance"]["args"])
        self.assertEqual(planned["acceptanceRetries"], 0)

    def test_acceptance_is_rebuilt_from_state_when_no_plan_records_the_unit(self):
        run_dir = self.root / "wave1"
        self.initial_run(run_dir)
        self.plan_path.unlink()
        (run_dir / "plan.json").unlink()
        code, out, err = self.fix("--run", run_dir)
        self.assertEqual(code, 0, err)
        self.assertIn("acceptance pass", out)

    def test_fix_without_acceptance_is_unverified(self):
        run_dir = self.root / "wave1"
        plan = self.plan("bare", mode="write", isolate=True, task="Update value.txt.")
        self.initial_run(run_dir, plan=plan)
        code, out, err = self.fix("--run", run_dir)
        self.assertEqual(code, 2, err)
        self.assertIn("unverified: acceptance did not run for unit-fix1", out)
        self.assertIn("0/1 workers succeeded", out)
        fix_dir = Path(out.strip().splitlines()[-2])
        outcome = json.loads((fix_dir / "workers" / "unit-fix1" / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "unverified")
        state = json.loads((fix_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["workers"]["unit-fix1"]["status"], "unverified")
        self.assertEqual(state["status"], "partial")
        _, markdown, _ = self.call("report", fix_dir)
        self.assertIn("0 of 1 worker succeeded, 1 unverified", markdown)
        _, brief, _ = self.call("report", fix_dir, "--format", "brief")
        self.assertIn("unverified  acceptance none", brief)
        _, status, _ = self.call("status", fix_dir, "--policy", self.policy)
        self.assertIn("unverified: acceptance did not run", status)

    def test_finds_the_run_in_another_orchestration(self):
        home = Path(os.environ["ALETHE_ORCHESTRATE_HOME"])
        _, out, _ = self.call("new", "first")
        first = Path(json.loads(out)["folder"])
        self.initial_run(first / "01-wave")
        self.call("new", "second")
        code, out, err = self.fix()
        self.assertEqual(code, 0, err)
        fix_dir = Path(out.strip().splitlines()[-1])
        self.assertEqual(fix_dir.parent, first.resolve())
        # The fake writer expects the unfixed value, so put it back before fixing the fix.
        outcome = json.loads((fix_dir / "workers" / "unit-fix1" / "outcome.json").read_text(encoding="utf-8"))
        (Path(outcome["worktree"]) / "value.txt").write_text("wrong\n", encoding="utf-8")
        code, out, err = self.fix(worker="unit-fix1")
        self.assertEqual(code, 0, err)
        self.assertIn("unit-fix1-fix1", out)
        code, _, err = self.fix(worker="nobody")
        self.assertEqual(code, 2)
        self.assertIn("looked in", err)
        self.assertIn(str(home), err)

    def test_allow_path_widens_only_this_fix(self):
        run_dir = self.root / "wave1"
        self.initial_run(run_dir, allowedPaths=["value.txt"])
        code, out, err = self.fix("--run", run_dir, "--allow-path", "docs/**", "--allow-path", "extra.txt")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.planned(out)["allowedPaths"], ["value.txt", "docs/**", "extra.txt"])
        code, out, err = self.fix("--run", run_dir)
        self.assertEqual(self.planned(out)["allowedPaths"], ["value.txt"])

    def test_detach_starts_a_background_fix_that_wait_finishes(self):
        run_dir = self.root / "wave1"
        self.initial_run(run_dir)
        real_popen = runner.subprocess.Popen
        spawned = []

        def popen(args, *rest, **kwargs):
            if "--_background" not in args:
                return real_popen(args, *rest, **kwargs)
            spawned.append(args)
            return mock.Mock(pid=os.getpid())

        with mock.patch.object(runner.subprocess, "Popen", side_effect=popen):
            code, out, err = self.fix("--run", run_dir, "--detach")
        self.assertEqual(code, 0, err)
        started = json.loads(out)
        self.addCleanup(shutil.rmtree, started["runDir"], True)
        self.assertIn("wait", started["wait"])
        self.assertIn(started["runDir"], started["wait"])
        self.assertEqual(len(self.read_calls(self.log_path)), 1)

        # Run what the background process would, in this process.
        stdin = mock.Mock(buffer=mock.Mock(read=lambda size: b"1"))
        with mock.patch.object(runner.sys, "stdin", stdin):
            code, _, err = self.call(*spawned[0][2:])
        self.assertEqual(code, 0, err)
        outcome_path = Path(started["runDir"]) / "workers" / "unit-fix1" / "outcome.json"
        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertTrue(outcome["acceptance"]["passed"])


if __name__ == "__main__":
    unittest.main()
