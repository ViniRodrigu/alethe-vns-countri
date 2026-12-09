import json
import sys
import unittest
from pathlib import Path

TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from test_failover import Base, runner


class SubplanTest(Base):
    def setUp(self):
        super().setUp()
        self.set_policy(order=("codex", "claude", "agy"))
        self.policy_dict = runner.load_policy(self.policy)
        self.parent = self._make_parent()
        self.available, _ = runner.split_delegate_budget(self.parent["budget"])

    def _make_parent(self):
        plan_path = self.root / "parent-plan.json"
        raw = {
            "version": 1,
            "strategy": "economy",
            "workers": [
                {
                    "id": "u-big",
                    "provider": "codex",
                    "mode": "write",
                    "isolate": True,
                    "cwd": str(self.root),
                    "task": "Delegate billing work.",
                    "strategy": "delegate",
                    "tier": "strong",
                    "allowedPaths": ["app/Billing/"],
                    "budget": {
                        "maxCalls": 12,
                        "maxReportedTokens": 2000000,
                        "maxWallSeconds": 5400,
                    },
                }
            ],
        }
        plan_path.write_text(json.dumps(raw), encoding="utf-8")
        return runner.validate_plan(raw, plan_path, policy_path=self.policy)["workers"][0]

    def _child(self, **overrides):
        worker = {
            "id": "c1",
            "provider": "codex",
            "mode": "write",
            "isolate": True,
            "cwd": str(self.root),
            "task": "Implement invoice.",
            "allowedPaths": ["app/Billing/Invoice.php"],
        }
        worker.update(overrides)
        for key, value in list(worker.items()):
            if value is None:
                worker.pop(key)
        return worker

    def _subplan(self, workers=None, **extra):
        return {
            "version": 1,
            "strategy": "parallel",
            "workers": workers if workers is not None else [self._child()],
            **extra,
        }

    def test_split_budget(self):
        children, reserve = runner.split_delegate_budget(
            {"maxCalls": 12, "maxReportedTokens": 2000000, "maxWallSeconds": 5400}
        )
        self.assertEqual(
            children,
            {"maxCalls": 11, "maxReportedTokens": 1700000, "maxWallSeconds": 4590},
        )
        self.assertEqual(
            reserve,
            {"maxCalls": 1, "maxReportedTokens": 300000, "maxWallSeconds": 810},
        )

    def test_split_budget_one_call(self):
        with self.assertRaises(runner.PlanError) as ctx:
            runner.split_delegate_budget({"maxCalls": 1})
        self.assertIn("no calls left for children", str(ctx.exception))

    def test_split_budget_reserves_cost(self):
        children, reserve = runner.split_delegate_budget(
            {"maxCalls": 4, "maxReportedCostUsd": 1.0}
        )
        self.assertEqual(children, {"maxCalls": 3, "maxReportedCostUsd": 0.85})
        self.assertEqual(reserve, {"maxCalls": 1, "maxReportedCostUsd": 0.15})

        with self.assertRaises(runner.PlanError) as ctx:
            runner.split_delegate_budget({"maxCalls": 4, "maxReportedCostUsd": 0.01})
        self.assertIn("maxReportedCostUsd", str(ctx.exception))

    def test_subplan_rejects(self):
        cases = [
            ("outside_allowed_paths", self._subplan([self._child(allowedPaths=["src/"])])),
            ("child_delegate", self._subplan([self._child(strategy="delegate", budget={"maxCalls": 2})])),
            ("child_strong_tier", self._subplan([self._child(tier="strong")])),
            ("child_not_isolated", self._subplan([self._child(isolate=False)])),
            ("budget_exceeds_available", self._subplan(budget={"maxCalls": 12})),
            ("raw_not_dict", ["not", "a", "dict"]),
        ]
        for label, raw in cases:
            with self.subTest(case=label):
                with self.assertRaises(runner.PlanError):
                    runner.validate_subplan(
                        raw, self.parent, self.available, self.policy_dict, self.policy, self.root
                    )

    def test_subplan_forces_cwd(self):
        raw = self._subplan(
            [self._child(cwd="C:/outro")],
            cwd="C:/outro",
        )
        plan = runner.validate_subplan(
            raw, self.parent, self.available, self.policy_dict, self.policy, self.root
        )
        self.assertEqual(plan["workers"][0]["cwd"], str(self.root))

    def test_subplan_paths_inside(self):
        raw = self._subplan([self._child(allowedPaths=["app/Billing/Invoice.php"])])
        plan = runner.validate_subplan(
            raw, self.parent, self.available, self.policy_dict, self.policy, self.root
        )
        self.assertEqual(plan["workers"][0]["pathGuard"]["allowed"], ["app/Billing/Invoice.php"])

    def test_subplan_inherits_budget(self):
        raw = self._subplan()
        plan = runner.validate_subplan(
            raw, self.parent, self.available, self.policy_dict, self.policy, self.root
        )
        self.assertEqual(plan["budget"], self.available)


if __name__ == "__main__":
    unittest.main()
