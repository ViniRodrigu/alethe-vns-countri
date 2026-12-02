import datetime as dt
import json
from unittest import mock

from test_failover import Base, runner


class PlanViewTest(Base):
    def test_table_lists_each_unit(self):
        preview = {"playbook": "build", "strategy": "balanced", "workers": [
            {"id": "build", "provider": "codex", "model": "gpt-5", "effort": "high",
             "tier": "standard", "why": "Implement the change", "routingNote": "moved from claude",
             "tierNote": "strong reserved for review and fixes; ran on standard"},
            {"id": "review", "provider": "claude", "why": "Review the change"},
        ]}
        text = runner.render_plan_view(preview, {"providers": {}}, None)
        self.assertTrue(text.startswith("**Playbook:** build · **Strategy:** balanced\n"))
        self.assertIn("| Unit | AI | Model | Effort | Why |", text)
        self.assertIn("| build | Codex | gpt-5 | high | Implement the change — moved from claude"
                      " — strong reserved for review and fixes; ran on standard |", text)
        self.assertIn("| review | Claude | default | default | Review the change |", text)
        self.assertNotIn("**Master keeps:**", text)

    def test_quota_line_format(self):
        reset = dt.datetime(2026, 12, 3, 11, 28, tzinfo=dt.timezone.utc)
        usage = {"providers": {"codex": {"windows": {
            "5h": {"usedPercent": 12, "resetsAt": (reset + dt.timedelta(hours=2)).isoformat()},
            "week": {"usedPercent": 86, "resetsAt": reset.isoformat()},
        }}}}
        text = runner.render_plan_view({"strategy": "economy", "workers": []}, usage, "Integration")
        expected = "Codex 5h 12% · week 86% (resets " + reset.astimezone().strftime("%a %H:%M") + ")"
        self.assertIn("**Quota:**\n" + expected, text)
        self.assertTrue(text.rstrip().endswith("**Master keeps:** Integration"))

    def test_unknown_window(self):
        usage = {"providers": {"codex": {"windows": {}}, "claude": {"windows": {
            "5h": {"usedPercent": None},
        }}}}
        text = runner.render_plan_view({"strategy": "economy", "workers": []}, usage, None)
        self.assertIn("**Playbook:** none · **Strategy:** economy", text)
        self.assertIn("Codex unknown", text)
        self.assertIn("Claude 5h unknown", text)

    def test_cli_prints_markdown(self):
        self.set_policy()
        path = self.plan("visible", mode="write", tier="strong", why="Implement the fixture")
        with mock.patch.object(runner, "usage_payload", wraps=runner.usage_payload) as usage:
            code, out, err = self.call("plan-view", path, "--policy", self.policy,
                                       "--strategy", "balanced", "--allow-strong", "--master", "Integration")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("**Playbook:** none · **Strategy:** balanced\n"))
        self.assertIn("| unit | Codex |", out)
        self.assertIn("**Quota:**", out)
        self.assertIn("**Master keeps:** Integration", out)
        self.assertNotIn("strong reserved for review", out)
        usage.assert_called()
        code, dry, err = self.call("dry-run", path, "--policy", self.policy,
                                   "--strategy", "balanced", "--allow-strong")
        self.assertEqual((code, err), (0, ""))
        preview = json.loads(dry)
        self.assertEqual(out.rstrip(), runner.render_plan_view(
            preview, runner.usage_payload(self.policy, refresh=False), "Integration").rstrip())
