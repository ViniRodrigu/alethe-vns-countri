import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from test_failover import Base, runner


FAKE_CLI = """
import json, sys
from pathlib import Path

worker_id, result_path = sys.argv[1], sys.argv[2]
sys.stdin.read()
if worker_id == "w1":
    Path("a.py").write_text("line1\\nline2_edited\\nline3\\n", encoding="utf-8")
    summary = "Updated a.py."
elif worker_id == "w2":
    Path("b.py").write_text("new_file\\n", encoding="utf-8")
    summary = "Wrote b.py."
else:
    summary = "Inspected."
Path(result_path).write_text(f"STATUS: DONE\\nSUMMARY: {summary}", encoding="utf-8")
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": f"STATUS: DONE\\nSUMMARY: {summary}",
    "session_id": f"s-{worker_id}",
    "usage": {"input_tokens": 10, "output_tokens": 5},
}))
"""


class BriefReportTest(Base):
    def setUp(self):
        super().setUp()
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(runner.WORKER_ENV_FLAG, None)

    def _init_repo(self, path: Path) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        (path / "a.py").write_text("line1\nline2\n", encoding="utf-8")
        for args in (
            ("init", "-q"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "add", "a.py"),
            ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init"),
        ):
            subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)
        return path

    def test_two_worker_run_brief_and_report_brief(self):
        self.set_policy()
        repo = self._init_repo(self.root / "repo")
        fake = self.root / "fake_cli.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")

        plan_path = self.root / "two_workers.json"
        plan_path.write_text(json.dumps({
            "version": 1,
            "strategy": "parallel",
            "workers": [
                {
                    "id": "w1",
                    "provider": "codex",
                    "mode": "write",
                    "isolate": True,
                    "cwd": str(repo),
                    "task": "Edit a.py.",
                    "acceptance": {"command": sys.executable, "args": ["-c", "print('ok')"]},
                },
                {
                    "id": "w2",
                    "provider": "codex",
                    "mode": "write",
                    "isolate": True,
                    "cwd": str(repo),
                    "task": "Create b.py.",
                    "acceptanceRetries": 0,
                    "acceptance": {
                        "command": sys.executable,
                        "args": ["-c", "import sys; print('first line'); print('ASSERT_FAIL_TAIL'); sys.exit(1)"],
                    },
                },
            ],
        }), encoding="utf-8")

        run_dir = self.root / "wave-run"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["id"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, run_out, err = self.call(
                "run", plan_path, "--run-dir", run_dir, "--policy", self.policy, "--brief"
            )
        self.assertEqual(code, 1, err)

        rep_code, report_out, rep_err = self.call("report", run_dir, "--format", "brief")
        self.assertEqual(rep_code, 0, rep_err)
        self.assertEqual(run_out, report_out)

        wait_code, wait_out, wait_err = self.call("wait", "--run-dir", run_dir, "--timeout", "0", "--brief")
        self.assertEqual(wait_code, 0, wait_err)
        self.assertEqual(wait_out, report_out)

        self.assertLess(len(report_out), 1500)
        self.assertIn("w1", report_out)
        self.assertIn("succeeded", report_out)
        self.assertIn("acceptance pass", report_out)
        self.assertIn("1 files +2 -1", report_out)
        self.assertIn("w2", report_out)
        self.assertIn("failed acceptance_failed", report_out)
        self.assertIn("acceptance fail", report_out)
        self.assertIn("1 files +1 -0", report_out)
        self.assertIn("  ASSERT_FAIL_TAIL", report_out)
        self.assertEqual(report_out.strip().splitlines()[-1], str(run_dir.resolve()))

    def test_graphify_hint_in_prompt_and_agy_allow_commands(self):
        self.set_policy()
        repo_with = self.root / "with_graph"
        (repo_with / "graphify-out").mkdir(parents=True)
        (repo_with / "graphify-out" / "graph.json").write_text("{}", encoding="utf-8")
        repo_without = self.root / "without_graph"
        repo_without.mkdir()

        fake = self.root / "fake_ro.py"
        fake.write_text(FAKE_CLI, encoding="utf-8")

        plan_path = self.root / "graphify_plan.json"
        plan_path.write_text(json.dumps({
            "version": 1,
            "strategy": "research",
            "workers": [
                {"id": "with-codex", "provider": "codex", "mode": "read-only", "cwd": str(repo_with), "task": "Inspect code."},
                {"id": "without-codex", "provider": "codex", "mode": "read-only", "cwd": str(repo_without), "task": "Inspect code."},
                {"id": "with-agy-ro", "provider": "agy", "mode": "read-only", "cwd": str(repo_with), "task": "Inspect code."},
                {"id": "already-mentioned", "provider": "codex", "mode": "read-only", "cwd": str(repo_with), "task": "Run graphify query first."},
            ],
        }), encoding="utf-8")

        run_dir = self.root / "graphify-run"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["id"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", plan_path, "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 0, err)

        with_prompt = (run_dir / "workers" / "with-codex" / "prompt.txt").read_text(encoding="utf-8")
        without_prompt = (run_dir / "workers" / "without-codex" / "prompt.txt").read_text(encoding="utf-8")
        agy_ro_prompt = (run_dir / "workers" / "with-agy-ro" / "prompt.txt").read_text(encoding="utf-8")
        mentioned_prompt = (run_dir / "workers" / "already-mentioned" / "prompt.txt").read_text(encoding="utf-8")

        self.assertIn("## Code map", with_prompt)
        self.assertIn('graphify query "<question>"', with_prompt)
        self.assertNotIn("## Code map", without_prompt)
        self.assertNotIn("## Code map", agy_ro_prompt)
        self.assertNotIn("## Code map", mentioned_prompt)

        agy_writer = {"provider": "agy", "mode": "write", "cwd": str(repo_with), "allowCommands": [], "allowCommandsExplicit": False}
        self.assertIn("graphify", runner.merged_allow_commands(agy_writer, repo_with))
        agy_writer_no_graph = {**agy_writer, "cwd": str(repo_without)}
        self.assertNotIn("graphify", runner.merged_allow_commands(agy_writer_no_graph, repo_without))


if __name__ == "__main__":
    unittest.main()
