import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "orchestrate.py"
spec = importlib.util.spec_from_file_location("readonly_denial_orchestrate", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class ReadonlyDenialAndAccountVerificationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="readonly-denial-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        previous_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous_cwd)
        self.policy = self.root / "policy.json"
        runner.save_policy(
            self.policy,
            {**runner.DEFAULT_POLICY, "onboarded": True, "providerSwitch": "never"},
        )
        patcher = mock.patch.dict(
            os.environ,
            {
                "ALETHE_NO_REFRESH": "1",
                "ALETHE_ORCHESTRATE_POLICY": str(self.policy),
                "ALETHE_ORCHESTRATE_HOME": str(self.root / "orchestrations"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(runner.WORKER_ENV_FLAG, None)
        installed = mock.patch.object(
            runner, "available_builtin_providers", lambda: ["codex", "claude", "agy"]
        )
        installed.start()
        self.addCleanup(installed.stop)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def plan(self, name, **worker):
        path = self.root / f"{name}.json"
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "strategy": "economy",
                    "workers": [
                        {
                            "id": "unit",
                            "provider": "agy",
                            "mode": "read-only",
                            "cwd": str(self.root),
                            "task": "Review the code.",
                            **worker,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_agy_readonly_prompt_sentence_present_in_readonly_and_absent_in_write(self):
        help_text = "--output-format --mode --print-timeout --add-dir --settings"
        base_worker = {
            "id": "w",
            "provider": "agy",
            "model": None,
            "effort": None,
            "resume": None,
            "mcp": False,
            "task": "Review the diff.",
            "allowCommands": [],
            "allowCommandsExplicit": False,
        }
        with mock.patch.object(runner, "resolve_executable", lambda name: name), \
                mock.patch.object(runner, "launch_command", lambda executable: [executable]), \
                mock.patch.object(runner, "command_help", lambda *args: help_text):
            ro_args = runner.build_invocation({**base_worker, "mode": "read-only"}, self.root, self.root, {}, None, 60)[0]
            wr_args = runner.build_invocation({**base_worker, "mode": "write"}, self.root, self.root, {}, None, 60)[0]

        ro_prompt = next(arg for arg in ro_args if arg.startswith("--print="))
        wr_prompt = next(arg for arg in wr_args if arg.startswith("--print="))
        self.assertIn("Shell commands are denied in this run", ro_prompt)
        self.assertIn("do not stop after a denial", ro_prompt)
        self.assertNotIn("Shell commands are denied in this run", wr_prompt)

    def test_no_handoff_with_denied_actions_is_not_success(self):
        fake = self.root / "fake_agy_incomplete.py"
        fake.write_text(
            """
import json, sys
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "I tried to run a shell command to inspect the repo.",
    "session_id": "sess-agy-1",
    "denied_actions": [{"tool_name": "Shell"}],
}))
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake)], False, "json", result

        run_dir = self.root / "run-incomplete"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan("incomplete"), "--run-dir", run_dir, "--policy", self.policy)

        self.assertNotEqual(code, 0, err)
        payload = json.loads(out)
        worker = payload["workers"][0]
        self.assertNotEqual(worker["status"], "succeeded")
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(worker["failureKind"], "incomplete")
        self.assertEqual(worker["permissionDenials"], ["Shell"])

        report = runner.build_report([run_dir])
        attention = report["followUps"]["attention"]
        self.assertEqual(len(attention), 1)
        self.assertEqual(attention[0]["failureKind"], "incomplete")
        self.assertIn("denied action", attention[0]["hint"])

    def test_normal_handoff_with_denied_actions_still_succeeds(self):
        fake = self.root / "fake_agy_handoff.py"
        fake.write_text(
            """
import json, sys
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "Reviewed the files.\\nSTATUS: DONE\\nSUMMARY: Completed review without shell.",
    "session_id": "sess-agy-2",
    "permission_denials": [{"tool_name": "Bash"}],
}))
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake)], False, "json", result

        run_dir = self.root / "run-handoff-ok"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan("handoff-ok"), "--run-dir", run_dir, "--policy", self.policy)

        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "succeeded")
        self.assertEqual(worker["workerStatus"], "DONE")
        self.assertEqual(worker["permissionDenials"], ["Bash"])

    def test_verify_your_account_403_classifies_as_account_verification_with_hint_and_no_retry(self):
        calls = []
        fake = self.root / "fake_agy_verify.py"
        fake.write_text(
            """
import sys
sys.stderr.write("HTTP 403 Forbidden: Verify your account to continue.\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            calls.append(worker["provider"])
            result = worker_dir / "result.md"
            return [sys.executable, str(fake)], False, "json", result

        run_dir = self.root / "run-verify"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan("verify"), "--run-dir", run_dir, "--policy", self.policy)

        self.assertNotEqual(code, 0, err)
        self.assertEqual(calls, ["agy"])
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(worker["failureKind"], "account_verification")

        report = runner.build_report([run_dir])
        attention = report["followUps"]["attention"]
        self.assertEqual(len(attention), 1)
        self.assertEqual(attention[0]["failureKind"], "account_verification")
        self.assertEqual(
            attention[0]["hint"],
            "open Antigravity and verify the account; retrying will not help until then",
        )

    def test_agy_write_without_handoff_with_denied_actions_goes_to_finalize(self):
        repo = self.root / "repo"
        repo.mkdir()
        for args in (
            ("init", "-q"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-qm", "init"),
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

        fake = self.root / "fake_agy_write_finalize.py"
        fake.write_text(
            """
import json, sys
from pathlib import Path

worker_dir = Path(sys.argv[1])
calls_file = worker_dir / ".calls"
count = int(calls_file.read_text(encoding="utf-8")) + 1 if calls_file.exists() else 1
calls_file.write_text(str(count), encoding="utf-8")

if count == 1:
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "Edited the target file.",
        "session_id": "sess-agy-write-1",
        "denied_actions": [{"tool_name": "Shell"}],
    }
else:
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "STATUS: DONE\\nSUMMARY: Finalized after denied shell.",
        "session_id": "sess-agy-write-1",
    }
print(json.dumps(payload))
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), str(worker_dir)], False, "json", result

        run_dir = self.root / "run-write-finalize"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call(
                "run",
                self.plan("write-finalize", mode="write", isolate=True, cwd=str(repo)),
                "--run-dir",
                run_dir,
                "--policy",
                self.policy,
            )

        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "succeeded")
        self.assertIsNone(worker["failureKind"])
        self.assertEqual(worker["workerStatus"], "DONE")
        self.assertEqual(worker["finalize"]["status"], "succeeded")

    def test_claude_readonly_without_handoff_with_denied_actions_is_not_incomplete(self):
        fake = self.root / "fake_claude_ro.py"
        fake.write_text(
            """
import json
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "Plan ready for review.",
    "session_id": "sess-claude-ro-1",
    "permission_denials": [{"tool_name": "ExitPlanMode"}],
}))
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake)], False, "json", result

        run_dir = self.root / "run-claude-ro"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call(
                "run",
                self.plan("claude-ro", provider="claude", mode="read-only"),
                "--run-dir",
                run_dir,
                "--policy",
                self.policy,
            )

        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "succeeded")
        self.assertIsNone(worker["failureKind"])

    def test_verify_your_account_before_permission_denied_and_rate_limited(self):
        fake = self.root / "fake_agy_verify_masked.py"
        fake.write_text(
            """
import sys
sys.stderr.write("Permission denied: quota check failed; Verify your account to continue.\\n")
sys.exit(1)
""",
            encoding="utf-8",
        )

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake)], False, "json", result

        run_dir = self.root / "run-verify-masked"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call(
                "run",
                self.plan("verify-masked"),
                "--run-dir",
                run_dir,
                "--policy",
                self.policy,
            )

        self.assertNotEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "failed")
        self.assertEqual(worker["failureKind"], "account_verification")


if __name__ == "__main__":
    unittest.main()
