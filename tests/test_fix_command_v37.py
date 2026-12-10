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

from test_failover import Base, FAKE, runner  # noqa: E402
import handoff  # noqa: E402


FAKE_WRITER = """
import json, pathlib, sys
provider, result = sys.argv[1], sys.argv[2]
prompt = sys.stdin.read()
log_file = pathlib.Path(sys.argv[3])
with log_file.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"provider": provider, "cwd": str(pathlib.Path.cwd()), "prompt": prompt}) + "\\n")
target = pathlib.Path("value.txt")
if "## Review findings to fix" in prompt:
    assert target.read_text(encoding="utf-8").strip() == "wrong", f"expected wrong, got {target.read_text(encoding='utf-8')!r}"
    target.write_text("right\\n", encoding="utf-8")
else:
    target.write_text("wrong\\n", encoding="utf-8")
open(result, "w", encoding="utf-8").write("STATUS: DONE\\nSUMMARY: Updated value on " + provider + ".")
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": "STATUS: DONE\\nSUMMARY: Updated value on " + provider + ".",
    "session_id": "s",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}))
"""


class FixCommandTest(Base):
    def setUp(self):
        Base.setUp(self)
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("ALETHE_ORCHESTRATE_WORKER", None)
        self.init_repo()
        self.set_policy()

    def init_repo(self):
        subprocess.run(["git", "init"], cwd=self.root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.root, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.root, check=True)
        (self.root / "value.txt").write_text("initial\n", encoding="utf-8")
        subprocess.run(["git", "add", "value.txt"], cwd=self.root, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def make_fake_writer(self):
        script = self.root / "fake_writer.py"
        script.write_text(FAKE_WRITER, encoding="utf-8")
        log_path = self.root / "calls.jsonl"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(script), worker["provider"], str(result), str(log_path)], True, "jsonl", result

        return log_path, invocation

    def read_calls(self, log_path: Path):
        return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def write_worker_plan(self, name="initial", **worker_overrides):
        acceptance_script = (
            "import pathlib, sys; "
            "sys.exit(0 if pathlib.Path('value.txt').read_text(encoding='utf-8').strip() == 'right' else 1)"
        )
        return self.plan(
            name,
            mode="write",
            isolate=True,
            task="Update value.txt to the right value.",
            acceptance={"command": sys.executable, "args": ["-c", acceptance_script]},
            acceptanceRetries=0,
            **worker_overrides,
        )

    def test_review_fix_brief_contains_heading_and_notes(self):
        brief = handoff.review_fix_brief("Original task.", "Line 1\n```code```")
        self.assertIn("Original task.", brief)
        self.assertIn("## Review findings to fix", brief)
        self.assertIn("Your previous changes are still in this checkout.", brief)
        self.assertIn("Line 1\n```code```", brief)
        self.assertIn("````", brief)

    def test_fix_reuses_worktree_runs_acceptance_and_prints_brief(self):
        log_path, invocation = self.make_fake_writer()
        run_dir = self.root / "wave1"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, _ = self.call("run", self.write_worker_plan(), "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 1)
        initial_calls = self.read_calls(log_path)
        self.assertEqual(len(initial_calls), 1)
        worktree_cwd = initial_calls[0]["cwd"]

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call(
                "fix", "unit", "--notes", "use the right value", "--run", run_dir, "--policy", self.policy
            )
        self.assertEqual(code, 0, err)
        self.assertIn("status: done", out)
        self.assertIn("unit-fix1", out)
        self.assertIn("acceptance pass", out)

        all_calls = self.read_calls(log_path)
        self.assertEqual(len(all_calls), 2)
        fix_call = all_calls[1]
        self.assertEqual(fix_call["cwd"], worktree_cwd)
        self.assertIn("## Review findings to fix", fix_call["prompt"])
        self.assertIn("use the right value", fix_call["prompt"])
        self.assertEqual((Path(worktree_cwd) / "value.txt").read_text(encoding="utf-8").strip(), "right")

    def test_fix_notes_at_file_reads_utf8_file(self):
        log_path, invocation = self.make_fake_writer()
        run_dir = self.root / "wave-file"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            self.call("run", self.write_worker_plan("file-plan"), "--run-dir", run_dir, "--policy", self.policy)

        notes_file = self.root / "findings.md"
        notes_file.write_text("use the right value — café\n", encoding="utf-8")

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call(
                "fix", "unit", "--notes", f"@{notes_file}", "--run", run_dir, "--policy", self.policy
            )
        self.assertEqual(code, 0, err)
        fix_call = self.read_calls(log_path)[1]
        self.assertIn("use the right value — café", fix_call["prompt"])

    def test_fix_unknown_worker_exits_2(self):
        _, invocation = self.make_fake_writer()
        run_dir = self.root / "wave-unknown"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            self.call("run", self.write_worker_plan("unknown-plan"), "--run-dir", run_dir, "--policy", self.policy)

        code, _, err = self.call(
            "fix", "missing-worker", "--notes", "fix it", "--run", run_dir, "--policy", self.policy
        )
        self.assertEqual(code, 2)
        self.assertIn("not found", err)

    def test_fix_read_only_worker_exits_2(self):
        fake = self.root / "ro.py"
        fake.write_text(FAKE.replace('if provider == "codex":', 'if False:'), encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        run_dir = self.root / "wave-ro"
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", self.plan("ro-plan"), "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 0, err)

        code, _, err = self.call("fix", "unit", "--notes", "fix it", "--run", run_dir, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("read-only", err)

    def test_fix_spare_lead_routes_claude_worker_to_auto(self):
        runner.save_policy(
            self.policy,
            {
                **runner.DEFAULT_POLICY,
                "onboarded": True,
                "spareLead": True,
                "providerSwitch": "automatic",
                "providerOrder": ["codex", "claude", "agy"],
            },
        )
        self.reading("codex", 10)
        self.reading("claude", 20)
        self.reading("agy", 30)

        log_path, invocation = self.make_fake_writer()
        run_dir = self.root / "wave-spare"
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), \
                mock.patch.object(runner, "build_invocation", side_effect=invocation):
            self.call(
                "run",
                self.write_worker_plan("spare-plan", provider="claude"),
                "--run-dir",
                run_dir,
                "--policy",
                self.policy,
            )
            code, out, err = self.call(
                "fix", "unit", "--notes", "use the right value", "--run", run_dir, "--policy", self.policy
            )
        self.assertEqual(code, 0, err)
        fix_run_dir = Path(out.strip().splitlines()[-1])
        fix_plan = json.loads((fix_run_dir / "plan.json").read_text(encoding="utf-8"))
        fix_worker = fix_plan["workers"][0]
        self.assertEqual(fix_worker["requestedProvider"], "auto")
        self.assertEqual(fix_worker["provider"], "codex")


if __name__ == "__main__":
    unittest.main()
