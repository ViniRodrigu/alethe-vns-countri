import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_failover import Base, runner


class DelegatePlanTest(Base):
    def setUp(self):
        super().setUp()
        self.set_policy(order=("codex", "claude", "agy"))

    def validate(self, **worker):
        plan_path = self.root / "delegate-plan.json"
        base_worker = {
            "id": "u-big",
            "provider": "codex",
            "mode": "write",
            "isolate": True,
            "cwd": str(self.root),
            "task": "Coordinate the billing module.",
            "strategy": "delegate",
            "tier": "strong",
            "budget": {
                "maxCalls": 12,
                "maxReportedTokens": 2000000,
                "maxWallSeconds": 5400,
            },
        }
        base_worker.update(worker)
        for key, value in list(base_worker.items()):
            if value is None:
                base_worker.pop(key)
        raw = {
            "version": 1,
            "strategy": "economy",
            "workers": [base_worker],
        }
        plan_path.write_text(json.dumps(raw), encoding="utf-8")
        return runner.validate_plan(raw, plan_path, policy_path=self.policy)

    def test_delegate_requires_isolate_write_budget(self):
        cases = [
            ("isolate", {"isolate": False}),
            ("isolate", {"isolate": None}),
            ("mode", {"mode": "read-only", "isolate": False}),
            ("budget", {"budget": None}),
        ]
        for field, overrides in cases:
            with self.subTest(field=field, overrides=overrides):
                with self.assertRaises(runner.PlanError) as ctx:
                    self.validate(**overrides)
                message = str(ctx.exception).lower()
                self.assertIn("delegate", message)
                self.assertIn(field.lower(), message)

    def test_delegate_valid(self):
        plan = self.validate()
        worker = plan["workers"][0]
        self.assertEqual(worker["strategy"], "delegate")
        self.assertEqual(worker["budget"]["maxCalls"], 12)
        self.assertEqual(worker["budget"]["maxReportedTokens"], 2000000)
        self.assertEqual(worker["budget"]["maxWallSeconds"], 5400)
        self.assertEqual(worker["tier"], "strong")

    def test_delegate_budget_needs_calls(self):
        with self.assertRaises(runner.PlanError) as ctx:
            self.validate(budget={"maxReportedTokens": 2000000})
        self.assertIn("maxCalls", str(ctx.exception))

    def test_unknown_worker_strategy(self):
        with self.assertRaises(runner.PlanError):
            self.validate(strategy="other")

    def test_delegate_needs_resume(self):
        with self.assertRaises(runner.PlanError) as ctx:
            self.validate(
                provider="custom",
                command=sys.executable,
                args=["-c", "print('ok')"],
            )
        self.assertIn("delegate needs resume", str(ctx.exception))

    def test_delegate_rejects_resume_field(self):
        with self.assertRaises(runner.PlanError):
            self.validate(resume="sess-123")


if __name__ == "__main__":
    unittest.main()
