import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_orchestrate as core
import test_fix_v40 as fixes
import test_fix_command_v37 as original


class ReviewFixesTest(core.Fixtures):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_attachment_ancestor_link_has_no_external_side_effects(self):
        repo = self.make_repo()
        outside = self.root / "outside"
        outside.mkdir()
        source = self.root / "spec.txt"
        source.write_text("context", encoding="utf-8")
        link = repo / ".alethe"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                self.skipTest("directory links unavailable")
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)],
                                    capture_output=True)
            if result.returncode:
                self.skipTest("junctions unavailable")
        self.addCleanup(lambda: core.orchestrate._unlink_if_linked(link))
        for existing in (False, True):
            with self.subTest(existing=existing):
                if existing:
                    (outside / "attach").mkdir()
                    (outside / "attach" / source.name).write_text("preserve", encoding="utf-8")
                with mock.patch.object(core.orchestrate, "_unlink_if_linked",
                                       wraps=core.orchestrate._unlink_if_linked) as unlink:
                    with self.assertRaises(core.orchestrate.PlanError):
                        core.orchestrate._copy_attachments_to_dir([str(source)], repo, link / "attach")
                    unlink.assert_not_called()
                if existing:
                    self.assertEqual((outside / "attach" / source.name).read_text(encoding="utf-8"), "preserve")
                else:
                    self.assertFalse((outside / "attach").exists())

    def test_malformed_conservation_is_a_refusal_for_all_entry_points(self):
        plan = self.write_plan("bad-conservation", {"version": 1, "allowConserved": None, "workers": []})
        for command in ("run", "dry-run", "plan-view"):
            with self.subTest(command=command), mock.patch.object(core.orchestrate, "current_orchestration", return_value=None), \
                    mock.patch.object(core.orchestrate, "matching_orchestration", return_value=None):
                code, _, err = self.call(command, plan, "--policy", self.policy, "--allow-provider", "codex")
                self.assertEqual(code, 2, err)
                self.assertIn("allowConserved", err)

    def test_integration_enforces_effective_forbidden_and_frozen_rules(self):
        repo = self.make_repo()
        for name in ("src/secrets.py", "migrations/old.sql"):
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("original\n", encoding="utf-8")
        core.git(repo, "add", ".")
        core.git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "baseline")
        base = core.git(repo, "rev-parse", "HEAD").strip()
        wt = self.root / "worker"
        core.git(repo, "worktree", "add", "--detach", str(wt), base)
        for name in ("src/secrets.py", "src/safe.py", "migrations/old.sql", "migrations/new.sql"):
            (wt / name).write_text("changed\n", encoding="utf-8")
        run = self.root / "run"
        worker_dir = run / "workers" / "unit"
        worker_dir.mkdir(parents=True)
        guard = {"allowed": ["src/**", "migrations/**"], "forbidden": ["src/secrets.py"],
                 "frozen": ["migrations/**"]}
        (run / "state.json").write_text(json.dumps({"workers": {"unit": {"worktree": str(wt)}}}), encoding="utf-8")
        (worker_dir / "outcome.json").write_text(json.dumps({"worktree": str(wt), "baseCommit": base,
                                                              "pathGuard": guard}), encoding="utf-8")
        os.chdir(repo)
        code, _, err = self.call("integrate", "unit", "--run", run)
        self.assertEqual(code, 0, err)
        for name in ("src/secrets.py", "migrations/old.sql"):
            self.assertEqual((repo / name).read_text(encoding="utf-8"), "original\n")
        for name in ("src/safe.py", "migrations/new.sql"):
            self.assertEqual((repo / name).read_text(encoding="utf-8"), "changed\n")


class FixChainTest(fixes.Base):
    setUp = original.FixCommandTest.setUp
    init_repo = original.FixCommandTest.init_repo
    make_fake_writer = original.FixCommandTest.make_fake_writer
    write_worker_plan = original.FixCommandTest.write_worker_plan
    initial_run = fixes.FixV40Test.initial_run
    fix = fixes.FixV40Test.fix

    def outcome(self, run, worker="unit"):
        return json.loads((run / "workers" / worker / "outcome.json").read_text(encoding="utf-8"))

    def test_fix_of_fix_preserves_exclusions_and_original_committed_base(self):
        run = self.root / "wave"
        self.initial_run(run, allowedPaths=["value.txt"], forbiddenPaths=["src/secrets.py"])
        initial = self.outcome(run)
        wt = Path(initial["worktree"])
        core.git(wt, "add", "value.txt")
        core.git(wt, "commit", "-qm", "worker change")
        code, out, err = self.fix("--run", run)
        self.assertEqual(code, 0, err)
        fixed_run = Path(out.strip().splitlines()[-1])
        fixed = self.outcome(fixed_run, "unit-fix1")
        self.assertEqual(fixed["baseCommit"], initial["baseCommit"])
        self.assertIn("initial", core.git(wt, "show", fixed["baseCommit"] + ":value.txt"))
        saved = json.loads((fixed_run / "plan.json").read_text(encoding="utf-8"))["workers"][0]
        self.assertEqual(saved["forbiddenPaths"], ["src/secrets.py"])
        (wt / "value.txt").write_text("wrong\n", encoding="utf-8")
        code, out, err = self.fix("--run", fixed_run, worker="unit-fix1")
        self.assertEqual(code, 0, err)
        last = self.outcome(Path(out.strip().splitlines()[-1]), "unit-fix1-fix1")
        self.assertEqual(last["pathGuard"]["forbidden"], ["src/secrets.py"])
        self.assertEqual(last["baseCommit"], initial["baseCommit"])

    def test_integrating_original_then_fix_applies_only_delta(self):
        run = self.root / "wave"
        self.initial_run(run)
        os.chdir(self.root)
        code, _, err = self.call("integrate", "unit", "--run", run)
        self.assertEqual(code, 0, err)
        code, out, err = self.fix("--run", run)
        self.assertEqual(code, 0, err)
        fixed_run = Path(out.strip().splitlines()[-1])
        fixed = self.outcome(fixed_run, "unit-fix1")
        self.assertTrue(fixed["integrationBase"])
        code, _, err = self.call("integrate", "unit-fix1", "--run", fixed_run)
        self.assertEqual(code, 0, err)
        self.assertEqual((self.root / "value.txt").read_text(encoding="utf-8"), "right\n")
        self.assertFalse(core.git(self.root, "diff", "--name-only", "--diff-filter=U"))

    def test_automatic_retry_preserves_base_after_worker_commit(self):
        run = self.root / "retry"
        base = core.git(self.root, "rev-parse", "HEAD").strip()
        _, invocation = self.make_fake_writer()
        calls = []

        def committing_invocation(worker, cwd, worker_dir, *args):
            calls.append(worker.copy())
            if len(calls) == 2:
                self.assertEqual(worker["baseCommit"], base)
            command, stdin, fmt, result = invocation(worker, cwd, worker_dir, *args)
            if len(calls) == 2:
                script = Path(command[1])
                script.write_text(original.FAKE_WRITER.replace(
                    'if "## Review findings to fix" in prompt:', 'if True:'), encoding="utf-8")
            if len(calls) == 1:
                # Commit the original edit before the acceptance retry archives its directory.
                command = [sys.executable, "-c", "import subprocess,sys; "
                           "r=subprocess.run(sys.argv[1:]); "
                           "subprocess.run(['git','add','value.txt'],check=True); "
                           "subprocess.run(['git','commit','-qm','worker'],check=True); sys.exit(r.returncode)", *command]
            return command, stdin, fmt, result

        with mock.patch.object(fixes.runner, "build_invocation", side_effect=committing_invocation):
            plan = self.write_worker_plan()
            raw = json.loads(plan.read_text(encoding="utf-8"))
            raw["workers"][0]["acceptanceRetries"] = 1
            plan.write_text(json.dumps(raw), encoding="utf-8")
            code, _, err = self.call("run", plan,
                                     "--run-dir", run, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.outcome(run)["baseCommit"], base)


if __name__ == "__main__":
    unittest.main()
