import json
import unittest
from unittest import mock

from test_failover import Base, runner


NOTE = "strong reserved for review and fixes; ran on standard"


class StrongTierTest(Base):
    def normalized(self, **worker):
        path = self.plan("strong", mode="write", tier="strong", **worker)
        return runner.validate_plan(
            runner.read_json(path), path, policy_path=self.policy
        )["workers"][0]

    def test_strong_write_without_review_role_runs_on_standard(self):
        for role in (None, "builder"):
            with self.subTest(role=role):
                worker = self.normalized(**({"role": role} if role else {}))
                self.assertEqual(worker["tier"], "standard")
                self.assertEqual(worker["tierNote"], NOTE)
                expected = runner.playbook_settings(self.policy)["tiers"]["standard"]["codex"]
                self.assertEqual(worker["model"], expected.get("model"))
                self.assertEqual(worker["effort"], expected.get("effort"))

    def test_reviewer_and_fixer_keep_strong(self):
        self.assertEqual(runner.STRONG_ROLES, {"reviewer", "fixer"})
        for role in ("reviewer", "fixer"):
            with self.subTest(role=role):
                worker = self.normalized(role=role)
                self.assertEqual(worker["tier"], "strong")
                self.assertIsNone(worker["tierNote"])

    def test_allow_strong_flag_keeps_strong(self):
        path = self.plan("override", mode="write", tier="strong")
        code, out, err = self.call("dry-run", path, "--allow-strong", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["tier"], "strong")
        self.assertIsNone(worker["tierNote"])

    def test_why_citing_user_keeps_strong(self):
        for why in ("The user requested strong execution.", "USER explicitly requested this."):
            with self.subTest(why=why):
                worker = self.normalized(why=why)
                self.assertEqual(worker["tier"], "strong")
                self.assertIsNone(worker["tierNote"])
        worker = self.normalized(why="Investigate username handling.")
        self.assertEqual(worker["tier"], "standard")

    def test_read_only_strong_untouched(self):
        path = self.plan("read", mode="read-only", tier="strong")
        worker = runner.validate_plan(runner.read_json(path), path, policy_path=self.policy)["workers"][0]
        self.assertEqual(worker["tier"], "strong")
        self.assertIsNone(worker["tierNote"])

    def test_spend_strong_promotion_still_applies(self):
        # This checkout has no quota promotion hook: verify that resolving a later
        # promotion does not reapply the validation-only restriction.
        worker = self.normalized()
        settings = runner.playbook_settings(self.policy)
        self.assertEqual(settings["quota"]["whenSpare"], "spend-strong")
        promoted = runner.resolve_model_tier(
            {**worker, "tier": "strong", "model": None, "effort": None},
            runner.load_policy(self.policy), settings,
        )
        self.assertEqual(promoted["tier"], "strong")
        self.assertEqual(promoted["effort"], settings["tiers"]["strong"]["codex"]["effort"])

    def test_report_preserves_tier_note(self):
        path = self.plan("report", mode="write", tier="strong")
        plan = runner.validate_plan(runner.read_json(path), path, policy_path=self.policy)
        folder = self.root / "report-run"
        folder.mkdir()
        runner.atomic_write_json(folder / "plan.json", runner.plan_payload(plan, path, self.policy))
        runner.atomic_write_json(folder / "state.json", {
            "status": "completed", "strategy": "economy", "workers": {
                "unit": {"id": "unit", "provider": "codex", "status": "succeeded"}
            },
        })
        report = runner.build_report([folder])
        self.assertEqual(report["runs"][0]["workers"][0]["tierNote"], NOTE)
        self.assertIn(NOTE, runner.render_markdown(report))

    def test_dry_run_includes_tier_note(self):
        path = self.plan("preview", mode="write", tier="strong")
        code, out, err = self.call("dry-run", path, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["workers"][0]["tierNote"], NOTE)

    def test_cli_forwards_override_to_validate_and_run(self):
        path = self.plan("cli", mode="write", tier="strong")
        with mock.patch.object(runner, "validate_plan", wraps=runner.validate_plan) as validate:
            code, _, err = self.call("validate", path, "--allow-strong", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(validate.call_args.kwargs["allow_strong"])
        for detached, target in ((False, "run_batch"), (True, "detach_run")):
            with self.subTest(detached=detached), mock.patch.object(
                runner, target, return_value={} if detached else 0
            ) as run:
                args = ["run", path, "--allow-strong", "--policy", self.policy]
                if detached:
                    args.append("--detach")
                code, _, err = self.call(*args)
                self.assertEqual(code, 0, err)
                self.assertTrue(run.call_args.kwargs["allow_strong"])


if __name__ == "__main__":
    unittest.main()
