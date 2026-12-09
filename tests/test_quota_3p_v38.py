import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "orchestrate.py"
spec = importlib.util.spec_from_file_location("quota_3p_orchestrate", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class Quota3pTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="quota-3p-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        previous_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous_cwd)
        self.policy = self.root / "policy.json"
        self.codex = self.root / "codex"
        self.codex.mkdir()
        patcher = mock.patch.dict(os.environ, {
            "ALETHE_NO_REFRESH": "1",
            "CODEX_HOME": str(self.codex),
            "ALETHE_ORCHESTRATE_POLICY": str(self.policy),
            "ALETHE_ORCHESTRATE_HOME": str(self.root / "orchestrations"),
            "ALETHE_ORCHESTRATE_PLAYBOOKS": str(self.root / "alethe-playbooks.yaml"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = dt.datetime.now(dt.timezone.utc)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def save_agy_reading(self, used_5h=0, used_week=12, used_3p_5h=100, used_3p_week=50):
        soon = (self.now + dt.timedelta(hours=2)).isoformat()
        later = (self.now + dt.timedelta(days=2)).isoformat()
        runner.save_usage(self.policy, {
            "provider": "agy",
            "source": "fixture",
            "observedAt": self.now.isoformat(),
            "windows": {
                "5h": {"usedPercent": used_5h, "resetsAt": soon},
                "week": {"usedPercent": used_week, "resetsAt": later},
                "3p-5h": {"usedPercent": used_3p_5h, "resetsAt": soon},
                "3p-week": {"usedPercent": used_3p_week, "resetsAt": later},
            },
        })

    def write_agy_plan(self, name, model):
        path = self.root / f"{name}.json"
        path.write_text(json.dumps({
            "version": 1,
            "strategy": "economy",
            "workers": [{
                "id": "scout",
                "provider": "agy",
                "mode": "read-only",
                "cwd": str(self.root),
                "task": "Read the fixture.",
                "model": model,
            }],
        }), encoding="utf-8")
        return path

    def test_quota_windows_for_distinguishes_agy_first_party_and_3p(self):
        self.assertEqual(runner.quota_windows_for("agy", "claude-opus-4-6"), ("3p-5h", "3p-week"))
        self.assertEqual(runner.quota_windows_for("agy", "gemini-4-hydrogen-medium"), ("5h", "week"))
        self.assertEqual(runner.quota_windows_for("agy", "gemini-4-argon-high"), ("5h", "week", "argon"))

    def test_dry_run_reports_3p_block_for_claude_model_only(self):
        self.save_agy_reading(used_5h=0, used_week=12, used_3p_5h=100, used_3p_week=50)

        claude_plan = self.write_agy_plan("agy-claude", "claude-opus-4-6")
        code, out, err = self.call("dry-run", claude_plan, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        preview = json.loads(out)
        self.assertIsNotNone(preview["quotaRefusal"])
        self.assertIn("3p-5h", preview["quotaRefusal"])
        self.assertIn("100%", preview["quotaRefusal"])
        self.assertTrue(any("3p-5h" in warning and "100%" in warning for warning in preview["warnings"]))

        gemini_plan = self.write_agy_plan("agy-gemini", "gemini-4-hydrogen-medium")
        code, out, err = self.call("dry-run", gemini_plan, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        preview = json.loads(out)
        self.assertIsNone(preview["quotaRefusal"])
        self.assertFalse(any("3p-5h" in warning for warning in preview["warnings"]))

    def test_quota_lines_show_agy_3p_windows(self):
        self.save_agy_reading(used_5h=0, used_week=12, used_3p_5h=0, used_3p_week=50)
        usage = runner.usage_payload(self.policy, refresh=False)
        text = runner.quota_lines(usage)
        self.assertIn("Antigravity 5h 0%", text)
        self.assertIn("week 12%", text)
        self.assertIn("3p-5h 0%", text)
        self.assertIn("3p-week 50%", text)

    def test_passive_quota_text_keeps_agy_room_to_spare_when_only_3p_is_low(self):
        self.save_agy_reading(used_5h=0, used_week=12, used_3p_5h=100, used_3p_week=50)
        usage = runner.usage_payload(self.policy, refresh=False)
        text = runner.passive_quota_text(usage, {"billing": {}}, {"prefer": ["codex", "claude", "agy"]})
        agy_sentence = next(part for part in text.split(". ") if part.startswith("Antigravity "))
        self.assertIn("room to spare, hand it bounded units", agy_sentence)

    def test_dry_run_ignores_quota_refusal_cache_errors(self):
        plan = self.write_agy_plan("agy-gemini", "gemini-4-hydrogen-medium")
        for exc in (OSError("cache unreadable"), runner.PlanError("corrupt cache")):
            with mock.patch.object(runner, "quota_refusal", side_effect=exc):
                code, out, err = self.call("dry-run", plan, "--policy", self.policy)
            self.assertEqual(code, 0, err)
            preview = json.loads(out)
            self.assertIsNone(preview["quotaRefusal"])


if __name__ == "__main__":
    unittest.main()
