import json
from unittest import mock

from test_failover import Base, runner


class RolesSetupTest(Base):
    def test_auto_roles_puts_lead_first(self):
        expected = {role: ["claude", "codex"] for role in
                    ("planner", "reviewer", "builder", "scout", "chore")}
        self.assertEqual(runner.auto_roles("claude", ["codex", "claude"],
                                           ["codex", "claude", "agy"]), expected)

    def test_auto_roles_without_lead_uses_order(self):
        for lead in (None, "agy"):
            with self.subTest(lead=lead):
                roles = runner.auto_roles(lead, ["claude", "codex"], ["codex", "claude", "agy"])
                self.assertEqual(list(roles), ["planner", "reviewer", "builder", "scout", "chore"])
                self.assertTrue(all(order == ["codex", "claude"] for order in roles.values()))

    def test_roles_write_updates_copy_and_reloads(self):
        self.set_policy(order=("codex", "claude", "agy"))
        with mock.patch.object(runner.routing, "lead_family", return_value="claude") as lead:
            code, out, err = self.call("roles", "--policy", self.policy, "--write",
                                       "--plan-ends", "codex=2026-12-31", "claude=2027-01-02")
        self.assertEqual((code, err), (0, ""))
        payload = json.loads(out)
        self.assertEqual(payload["lead"], "claude")
        lead.assert_called_once()
        self.assertEqual(payload["roles"]["planner"], ["claude", "codex", "agy"])
        settings = runner.playbook_settings(self.policy)
        self.assertEqual(settings["roles"], payload["roles"])
        self.assertEqual(settings["quota"]["planEnds"], payload["planEnds"])
        self.assertEqual(payload["planEnds"], {"codex": "2026-12-31", "claude": "2027-01-02"})
        self.assertIn("roles: {planner: [claude, codex, agy]", runner.read_playbooks(
            runner.user_playbooks_path(self.policy)))

    def test_roles_preview_does_not_write(self):
        payload = runner.roles_payload(self.policy, False, {"codex": "2026-12-31"})
        self.assertEqual(set(payload), {"lead", "roles", "planEnds"})
        self.assertEqual(payload["planEnds"], {"codex": "2026-12-31"})
        self.assertFalse(runner.user_playbooks_path(self.policy).exists())

    def test_plan_ends_rejects_bad_date_and_provider(self):
        for dates in ({"codex": "2026-02-30"}, {"codex": "tomorrow"}, {"custom": "2026-12-31"}):
            with self.subTest(dates=dates), self.assertRaises(runner.PlanError):
                runner.roles_payload(self.policy, True, dates)
        self.assertFalse(runner.user_playbooks_path(self.policy).exists())
        code, _, err = self.call("roles", "--policy", self.policy, "--plan-ends", "codex")
        self.assertEqual(code, 2)
        self.assertIn("provider=YYYY-MM-DD", err)

    def test_missing_roles_line_fails_without_changes(self):
        target = runner.init_playbooks(self.policy, False)
        target.write_text(runner.read_playbooks(target).replace("roles: {}\n", ""), encoding="utf-8")
        original = target.read_bytes()
        with self.assertRaisesRegex(runner.PlanError, r"add `roles: \{\}`"):
            runner.roles_payload(self.policy, True, {"codex": "2026-12-31"})
        self.assertEqual(target.read_bytes(), original)

    def test_roles_write_keeps_saved_plan_ends(self):
        runner.roles_payload(self.policy, True, {"codex": "2026-12-31"})
        payload = runner.roles_payload(self.policy, True, {"claude": "2027-01-02"})
        expected = {"codex": "2026-12-31", "claude": "2027-01-02"}
        self.assertEqual(payload["planEnds"], expected)
        self.assertEqual(runner.playbook_settings(self.policy)["quota"]["planEnds"], expected)
        runner.roles_payload(self.policy, True, {})
        self.assertEqual(runner.playbook_settings(self.policy)["quota"]["planEnds"], expected)

    def test_missing_plan_ends_line_fails_without_changes(self):
        target = runner.init_playbooks(self.policy, False)
        target.write_text(runner.read_playbooks(target).replace("  planEnds: {}\n", ""), encoding="utf-8")
        original = target.read_bytes()
        with self.assertRaisesRegex(runner.PlanError, r"add `  planEnds: \{\}` under `quota:`"):
            runner.roles_payload(self.policy, True, {})
        self.assertEqual(target.read_bytes(), original)
