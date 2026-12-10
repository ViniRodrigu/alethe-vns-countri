import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "orchestrate.py"
USAGE_CLI = Path(__file__).with_name("fake_usage_cli.py")
SECURITY_CLI = Path(__file__).with_name("fake_security_cli.py")
spec = importlib.util.spec_from_file_location("refusals_v40_orchestrate", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="refusals-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        self.policy = self.root / "policy.json"
        environment = mock.patch.dict(os.environ, {
            "ALETHE_NO_REFRESH": "1",
            "CLAUDE_CONFIG_DIR": str(self.root / "claude"), "CODEX_HOME": str(self.root / "codex"),
            "ALETHE_ORCHESTRATE_POLICY": str(self.policy),
            "ALETHE_ORCHESTRATE_HOME": str(self.root / "orchestrations"),
            "ALETHE_ORCHESTRATE_PLAYBOOKS": str(self.root / "playbooks.yaml"),
            "ALETHE_ORCHESTRATE_WORKER": "", "CLAUDE_CODE_SESSION_ID": "", "ALETHE_SESSION": "",
        })
        environment.start()
        self.addCleanup(environment.stop)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def worker(self, provider="codex", **fields):
        return {"id": "one", "provider": provider, "mode": "read-only", "cwd": str(self.root),
                "task": "Read the fixture.", **fields}

    def plan(self, workers, **fields):
        path = self.root / "plan.json"
        path.write_text(json.dumps({"version": 1, "workers": workers, **fields}), encoding="utf-8")
        return path

    def resolve(self, cwd):
        return runner.validate_plan({"version": 1, "workers": [self.worker(cwd=str(cwd))]},
                                    self.root / "plan.json", policy_path=self.policy)


class QuotaExitTest(Fixture):
    def exhaust(self):
        now = dt.datetime.now(dt.timezone.utc)
        runner.save_usage(self.policy, {
            "provider": "codex", "source": "fixture", "observedAt": now.isoformat(),
            "windows": {"5h": {"usedPercent": 99, "resetsAt": (now + dt.timedelta(hours=2)).isoformat()}}})

    def blocked_plan(self):
        return self.plan([self.worker(model="gpt-5.3-codex")])

    def test_run_refusal_exits_3(self):
        self.exhaust()
        code, _, err = self.call("run", self.blocked_plan(), "--run-dir", self.root / "run", "--policy", self.policy)
        self.assertEqual(code, runner.QUOTA_REFUSAL_EXIT, err)
        self.assertIn("stop line", err)

    def test_a_run_where_every_worker_is_skipped_for_quota_exits_3(self):
        self.exhaust()

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(USAGE_CLI), "codex", str(result)], True, "jsonl", result

        # The reading crossed the line after the wave was admitted.
        with mock.patch.object(runner, "refuse_low_quota"), \
                mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.blocked_plan(), "--run-dir", self.root / "run",
                                       "--policy", self.policy)
        worker = json.loads(out)["workers"][0]
        self.assertEqual((worker["status"], worker["failureKind"]), ("skipped", "quota_low"))
        self.assertEqual(code, runner.QUOTA_REFUSAL_EXIT, err)

    def test_dry_run_and_plan_view_exit_0_and_print_the_refusal(self):
        self.exhaust()
        code, out, err = self.call("dry-run", self.blocked_plan(), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertIn("stop line", json.loads(out)["quotaRefusal"])
        code, out, err = self.call("plan-view", self.blocked_plan(), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertIn("**Run would be refused:**", out)

    def test_run_help_documents_the_exit_codes(self):
        for command in ("run", "fix"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                runner.main([command, "--help"])
            self.assertIn("exit codes:", out.getvalue())


class CwdTrustTest(Fixture):
    def outside(self):
        temporary = tempfile.TemporaryDirectory(prefix="outside-")
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                       check=True, capture_output=True)

    def test_refusal_names_the_cwd_the_roots_and_the_remedy(self):
        outside = self.outside()
        with self.assertRaises(runner.PlanError) as caught:
            self.resolve(outside)
        message = str(caught.exception)
        for part in (str(outside), str(self.root), "policy set --trust-cwd-root", "must not run it by itself",
                     "move the worker inside the checkout"):
            self.assertIn(part, message)

    def test_policy_set_trust_cwd_root_appends_and_admits_the_directory(self):
        first, second = self.outside(), self.outside()
        for root in (first, second, first):
            code, _, err = self.call("policy", "set", "--trust-cwd-root", root, "--file", self.policy)
            self.assertEqual(code, 0, err)
        self.assertEqual(runner.load_policy(self.policy)["trust"]["cwdRoots"], [str(first), str(second)])
        code, _, err = self.call("validate", self.plan([self.worker(cwd=str(second))]), "--policy", self.policy)
        self.assertEqual(code, 0, err)

    def test_trust_cwd_root_rejects_a_missing_directory_and_workers(self):
        code, _, err = self.call("policy", "set", "--trust-cwd-root", self.root / "missing", "--file", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("not a directory", err)
        with mock.patch.dict(os.environ, {runner.WORKER_ENV_FLAG: "1"}):
            code, _, err = self.call("policy", "set", "--trust-cwd-root", self.root, "--file", self.policy)
        self.assertEqual(code, 2)
        self.assertEqual(runner.load_policy(self.policy)["trust"]["cwdRoots"], [])

    def test_every_worktree_of_the_invoking_repository_is_trusted(self):
        main, sibling = self.outside() / "main", self.outside() / "sibling"
        main.mkdir()
        self.git(main, "init", "-q")
        self.git(main, "commit", "--allow-empty", "-qm", "fixture")
        linked = main / ".worktrees" / "linked"
        self.git(main, "worktree", "add", "-q", "--detach", str(linked))
        self.git(main, "worktree", "add", "-q", "--detach", str(sibling))
        for invoked_from in (main, linked, sibling):
            os.chdir(invoked_from)
            for target in (main, linked, sibling):
                with self.subTest(invoked_from=invoked_from, target=target):
                    self.assertEqual(self.resolve(target)["workers"][0]["cwd"], str(target))
            with self.assertRaisesRegex(runner.PlanError, "trust.cwdRoots"):
                self.resolve(self.root)
        os.chdir(self.root)

    def test_worktrees_are_listed_once_per_plan(self):
        repo, sibling = self.outside() / "repo", self.outside() / "sibling"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "--allow-empty", "-qm", "fixture")
        self.git(repo, "worktree", "add", "-q", "--detach", str(sibling))
        os.chdir(repo)
        workers = [self.worker(cwd=str(sibling), id=name) for name in ("a", "b")]
        with mock.patch.object(runner, "repository_worktrees", wraps=runner.repository_worktrees) as listed:
            runner.validate_plan({"version": 1, "workers": workers}, repo / "plan.json", policy_path=self.policy)
        os.chdir(self.root)
        self.assertEqual(listed.call_count, 1)


class ClaudeReviewerTest(Fixture):
    def arguments(self, mode, help_text=None):
        worker = runner.validate_plan({"version": 1, "workers": [self.worker("claude", mode=mode)]},
                                      self.root / "plan.json", policy_path=self.policy)["workers"][0]
        patches = [
            mock.patch.object(runner, "resolve_executable", side_effect=lambda name: name),
            mock.patch.object(runner, "launch_command",
                              side_effect=lambda name: [sys.executable, str(SECURITY_CLI), name]),
        ]
        if help_text is not None:
            patches.append(mock.patch.object(runner, "command_help", return_value=help_text))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return runner.build_invocation(worker, self.root, self.root, {}, threading.Lock(), 30)[0]

    def value(self, args, flag):
        return args[args.index(flag) + 1]

    def test_read_only_reviews_in_default_mode_without_edit_tools(self):
        args = self.arguments("read-only")
        self.assertEqual(self.value(args, "--permission-mode"), "default")
        self.assertEqual(self.value(args, "--disallowedTools").split(","),
                         ["Agent", "Workflow", "Edit", "Write", "MultiEdit", "NotebookEdit"])

    def test_write_workers_keep_their_edit_tools(self):
        args = self.arguments("write")
        self.assertEqual(self.value(args, "--permission-mode"), "acceptEdits")
        self.assertEqual(self.value(args, "--disallowedTools"), "Agent,Workflow")

    def test_a_cli_that_cannot_remove_tools_stays_in_plan_mode(self):
        args = self.arguments("read-only", help_text="Usage: older CLI")
        self.assertEqual(self.value(args, "--permission-mode"), "plan")


if __name__ == "__main__":
    unittest.main()
