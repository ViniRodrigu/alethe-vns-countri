import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "handoff.py"
spec = importlib.util.spec_from_file_location("handoff", SCRIPT)
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)


class HandoffTest(unittest.TestCase):
    def test_touched_paths_from_short_status(self):
        h = handoff.build_handoff("codex", "codex stopped on its usage limit", "diff --git a/x b/x\n", " M src/a.py\n?? src/new.py\nR  old.py -> new_name.py\n M src/a.py\n", "done half")
        self.assertEqual(h["touched"], ["src/a.py", "src/new.py", "new_name.py"])
        self.assertEqual((h["from"], h["diffTruncated"], h["lastMessage"]), ("codex", False, "done half"))

    def test_large_diff_is_dropped_and_flagged(self):
        h = handoff.build_handoff("codex", "r", "x" * (handoff.MAX_DIFF_BYTES + 1), "", None)
        self.assertIsNone(h["diff"]); self.assertTrue(h["diffTruncated"]); self.assertEqual(h["lastMessage"], "")

    def test_last_message_keeps_the_tail(self):
        h = handoff.build_handoff("codex", "r", None, "", "a" * 10 + "b" * handoff.MAX_MESSAGE_CHARS)
        self.assertEqual(h["lastMessage"], "b" * handoff.MAX_MESSAGE_CHARS); self.assertIsNone(h["diff"])

    def test_continuation_brief_carries_task_files_diff_and_instruction(self):
        h = handoff.build_handoff("codex", "codex stopped on its usage limit", "diff --git a/x b/x", "?? a.txt\n", "half")
        text = handoff.continuation_brief("Do the thing.", h)
        self.assertTrue(text.startswith("Do the thing."))
        for part in ("## Previous attempt (codex: codex stopped on its usage limit)", "- a.txt", "```diff\ndiff --git a/x b/x", "do not redo it", "half"):
            self.assertIn(part, text)

    def test_continuation_brief_with_truncated_diff(self):
        h = handoff.build_handoff("codex", "r", "x" * (handoff.MAX_DIFF_BYTES + 1), "", "")
        text = handoff.continuation_brief("T", h)
        self.assertIn("larger than 200 KB", text); self.assertNotIn("```diff", text)

    def test_restart_brief(self):
        text = handoff.restart_brief("T", "FAILED (failures=1)")
        self.assertTrue(text.startswith("T")); self.assertIn("## Clean restart", text); self.assertIn("FAILED (failures=1)", text)

    def test_fix_brief_contains_command_and_tail(self):
        long_tail = "x" * 100 + "y" * handoff.MAX_MESSAGE_CHARS
        text = handoff.fix_brief("Do the thing.", "php vendor/bin/pint --test", long_tail)
        self.assertTrue(text.startswith("Do the thing."))
        self.assertIn("## Acceptance check failed", text)
        self.assertIn("Your previous changes are still in this checkout.", text)
        self.assertIn("`php vendor/bin/pint --test`", text)
        self.assertIn("```\n" + "y" * handoff.MAX_MESSAGE_CHARS + "\n```", text)
        self.assertNotIn("xy", text)  # the head of the tail was cut


if __name__ == "__main__":
    unittest.main()
