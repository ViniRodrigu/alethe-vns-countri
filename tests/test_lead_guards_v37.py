import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from test_failover import Base, runner  # noqa: E402


class LeadGuardsTest(Base):
    def setUp(self):
        super().setUp()
        had_worker = "ALETHE_ORCHESTRATE_WORKER" in os.environ
        prev_worker = os.environ.pop("ALETHE_ORCHESTRATE_WORKER", None)
        if had_worker:
            self.addCleanup(os.environ.__setitem__, "ALETHE_ORCHESTRATE_WORKER", prev_worker)
        config_dir = self.root / "config"
        config_dir.mkdir()
        self.policy = config_dir / "policy.json"
        env_patch = mock.patch.dict(os.environ, {"ALETHE_ORCHESTRATE_POLICY": str(self.policy)})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".git").mkdir()

    def write_transcript(self, name: str, entries) -> Path:
        path = self.root / name
        lines = [json.dumps(entry) for entry in entries]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def assistant_usage_entry(self, input_tokens=0, cache_read=0, cache_creation=0):
        return {
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": input_tokens,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_creation,
                    "output_tokens": 100,
                },
            },
        }

    def prompt_event(self, transcript_path: Path) -> str:
        return json.dumps({
            "hook_event_name": "UserPromptSubmit",
            "cwd": str(self.repo),
            "session_id": "sess-lead-guards",
            "transcript_path": str(transcript_path),
        })

    def edit_event(self, tool_name: str, file_path: Path, **tool_input) -> str:
        return json.dumps({
            "hook_event_name": "PreToolUse",
            "cwd": str(self.repo),
            "session_id": "sess-lead-guards",
            "tool_name": tool_name,
            "tool_input": {"file_path": str(file_path), **tool_input},
        })

    def test_context_warn_200k_triggers_and_50k_does_not(self):
        high = self.write_transcript("high.jsonl", [
            self.assistant_usage_entry(10000, 30000, 10000),
            self.assistant_usage_entry(50000, 140000, 10000),
        ])
        out_high = runner.hook_output(self.prompt_event(high))
        self.assertIn(
            "Lead context ~200k tokens: every tool call re-reads it. "
            "Keep this turn short and delegate; at the next milestone ask the user to /compact "
            "or start a fresh session with a handoff note.",
            out_high,
        )

        low = self.write_transcript("low.jsonl", [
            self.assistant_usage_entry(20000, 20000, 10000),
        ])
        out_low = runner.hook_output(self.prompt_event(low))
        self.assertNotIn("Lead context ~", out_low)

    def test_context_warn_disabled_and_missing_file(self):
        high = self.write_transcript("high-disabled.jsonl", [
            self.assistant_usage_entry(100000, 100000, 0),
        ])
        code, _, err = self.call("policy", "set", "--lead-context-warn", "0")
        self.assertEqual(code, 0, err)
        out_disabled = runner.hook_output(self.prompt_event(high))
        self.assertNotIn("Lead context ~", out_disabled)

        code, _, err = self.call("policy", "set", "--lead-context-warn", "150000")
        self.assertEqual(code, 0, err)
        missing = self.root / "does-not-exist.jsonl"
        out_missing = runner.hook_output(self.prompt_event(missing))
        self.assertNotIn("Lead context ~", out_missing)

    def test_edit_guard_deny_and_exemptions(self):
        code, _, err = self.call("policy", "set", "--lead-edit-guard", "deny")
        self.assertEqual(code, 0, err)

        py_file = self.repo / "app.py"
        ten_lines = "\n".join(f"x_{i} = {i}" for i in range(10)) + "\n"
        out = runner.hook_output(self.edit_event("Write", py_file, content=ten_lines))
        payload = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(payload["hookEventName"], "PreToolUse")
        self.assertEqual(payload["permissionDecision"], "deny")
        self.assertIn("alethe leadEditGuard:", payload["permissionDecisionReason"])

        # 1-line Edit passes
        out_edit = runner.hook_output(self.edit_event("Edit", py_file, old_string="x = 1", new_string="x = 2"))
        self.assertEqual(out_edit, "")

        # .md file passes
        md_file = self.repo / "README.md"
        out_md = runner.hook_output(self.edit_event("Write", md_file, content=ten_lines))
        self.assertEqual(out_md, "")

        # File outside any git repo passes
        outside_dir = self.root / "outside"
        outside_dir.mkdir()
        outside_py = outside_dir / "script.py"
        out_outside = runner.hook_output(self.edit_event("Write", outside_py, content=ten_lines))
        self.assertEqual(out_outside, "")

        # Worker env passes
        with mock.patch.dict(os.environ, {"ALETHE_ORCHESTRATE_WORKER": "1"}):
            out_worker = runner.hook_output(self.edit_event("Write", py_file, content=ten_lines))
            self.assertEqual(out_worker, "")

    def test_edit_guard_off_warn_and_policy_persistence(self):
        py_file = self.repo / "module.py"
        ten_lines = "\n".join(f"y_{i} = {i}" for i in range(10)) + "\n"

        # Default is off -> passes
        out_off = runner.hook_output(self.edit_event("Write", py_file, content=ten_lines))
        self.assertEqual(out_off, "")

        # warn -> additionalContext only
        code, _, err = self.call("policy", "set", "--lead-edit-guard", "warn")
        self.assertEqual(code, 0, err)
        out_warn = runner.hook_output(self.edit_event("Write", py_file, content=ten_lines))
        payload = json.loads(out_warn)["hookSpecificOutput"]
        self.assertEqual(payload["hookEventName"], "PreToolUse")
        self.assertIn("alethe leadEditGuard:", payload["additionalContext"])
        self.assertNotIn("permissionDecision", payload)

        # policy set --lead-edit-guard ask persists
        code, _, err = self.call("policy", "set", "--lead-edit-guard", "ask")
        self.assertEqual(code, 0, err)
        code, out_show, err = self.call("policy", "show")
        self.assertEqual(code, 0, err)
        shown = json.loads(out_show)["policy"]
        self.assertEqual(shown["leadEditGuard"], "ask")
        self.assertEqual(shown["leadContextWarnTokens"], 150000)

    def test_hooks_json_includes_edit_tools_matcher(self):
        hooks_path = Path(__file__).resolve().parent.parent / "hooks" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        matchers = [entry.get("matcher", "") for entry in data["hooks"]["PreToolUse"]]
        joined = "|".join(matchers)
        for tool in ("Agent", "Task", "Edit", "Write", "MultiEdit", "NotebookEdit"):
            self.assertIn(tool, joined)


if __name__ == "__main__":
    unittest.main()
