import contextlib
import io
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from test_failover import Base, runner


class FrictionsTest(Base):
    def test_run_git_retries_once_on_empty_stderr(self):
        failed = subprocess.CompletedProcess([], 128, b"", b"")
        succeeded = subprocess.CompletedProcess([], 0, b"repository\n", b"")
        args = ["rev-parse", "--show-toplevel"]
        with mock.patch.object(runner, "internal_git", side_effect=[failed, succeeded]) as git:
            self.assertEqual(runner.run_git(self.root, args), b"repository\n")
        self.assertEqual(git.call_count, 2)
        for call in git.call_args_list:
            self.assertEqual(call.args, (self.root, args, None, runner.GIT_TIMEOUT_SECONDS))
        with mock.patch.object(runner, "internal_git", side_effect=[failed, failed]) as git:
            with self.assertRaisesRegex(
                runner.PlanError,
                r"git rev-parse --show-toplevel failed \(exit 128\): no output",
            ):
                runner.run_git(self.root, args)
        self.assertEqual(git.call_count, 2)

    def test_run_git_does_not_retry_with_stderr(self):
        failure = subprocess.CompletedProcess([], 1, b"", b"fatal: unavailable\n")
        with mock.patch.object(runner, "internal_git", return_value=failure) as git:
            with self.assertRaisesRegex(
                runner.PlanError, r"git status failed \(exit 1\): fatal: unavailable"
            ):
                runner.run_git(self.root, ["status"])
        git.assert_called_once()

    def test_worker_environment_sets_utf8(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            environment = runner.worker_environment()
        self.assertEqual(environment["PYTHONUTF8"], "1")
        self.assertEqual(environment["PYTHONIOENCODING"], "utf-8")
        with mock.patch.dict(os.environ, {"PYTHONUTF8": "0", "PYTHONIOENCODING": "ascii"}):
            environment = runner.worker_environment()
        self.assertEqual(environment["PYTHONUTF8"], "0")
        self.assertEqual(environment["PYTHONIOENCODING"], "ascii")

    def test_worker_contract_mentions_utf8(self):
        task = runner.load_task({"task": "Read the project."}, self.root)
        self.assertIn(
            "On Windows read text files as UTF-8 (`Get-Content -Encoding UTF8` or Python "
            "with `encoding='utf-8'`).",
            task,
        )

    def test_wait_accepts_run_dir_and_long_timeout(self):
        elapsed = [0.0]

        def sleep(seconds):
            elapsed[0] += seconds

        with mock.patch.object(runner, "MAX_WAIT_SECONDS", 1), \
                mock.patch.object(runner, "POLL_SECONDS", 10), \
                mock.patch.object(runner.time, "monotonic", side_effect=lambda: elapsed[0]), \
                mock.patch.object(runner.time, "sleep", side_effect=sleep) as sleeping, \
                mock.patch.object(runner, "report_target", return_value=([], None)) as target, \
                mock.patch.object(runner, "build_report", return_value={"runs": [{"status": "running"}]}):
            code, out, err = self.call("wait", "--run-dir", self.root, "--timeout", "3")
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["done"])
        self.assertEqual(elapsed[0], 3)
        self.assertEqual([call.args[0] for call in sleeping.call_args_list], [1, 1, 1])
        self.assertTrue(target.call_args_list)
        for call in target.call_args_list:
            self.assertEqual(call.args, ([self.root],))

    def test_wait_finishes_early_and_keeps_positional_folder(self):
        with mock.patch.object(runner, "report_target", return_value=([], None)) as target, \
                mock.patch.object(runner, "build_report", return_value={"runs": [{"status": "completed"}]}), \
                mock.patch.object(runner.time, "sleep") as sleeping:
            code, out, err = self.call("wait", self.root, "--timeout", "1000")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["done"])
        target.assert_called_once_with([self.root])
        sleeping.assert_not_called()

    def test_wait_rejects_both_folder_forms(self):
        code, _, err = self.call("wait", self.root, "--run-dir", self.root)
        self.assertEqual(code, 2)
        self.assertIn("folder", err)
        self.assertIn("--run-dir", err)

    def test_wait_rejects_negative_timeout(self):
        code, _, err = self.call("wait", self.root, "--timeout", "-1")
        self.assertEqual(code, 2)
        self.assertIn("--timeout", err)

    def test_wait_help_describes_timeout(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as exit_status:
            runner.main(["wait", "--help"])
        self.assertEqual(exit_status.exception.code, 0)
        self.assertIn("seconds to wait, 0-540", out.getvalue())

    def test_new_accepts_title_flag(self):
        code, out, err = self.call("new", "--title", "CLI friction fixture")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["title"], "CLI friction fixture")
        meta = runner.read_json(Path(payload["folder"]) / runner.ORCHESTRATION_FILE)
        self.assertEqual(meta["title"], payload["title"])

    def test_new_accepts_positional_title(self):
        code, out, err = self.call("new", "Positional title")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["title"], "Positional title")

    def test_new_rejects_both_title_forms(self):
        code, _, err = self.call("new", "One", "--title", "Two")
        self.assertEqual(code, 2)
        self.assertIn("--title", err)

    def test_new_requires_a_title(self):
        code, _, err = self.call("new")
        self.assertEqual(code, 2)
        self.assertIn("title", err)


if __name__ == "__main__":
    import unittest

    unittest.main()
