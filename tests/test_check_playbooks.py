import importlib.util
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
CHECKER = ROOT / "tools" / "check_playbooks.py"


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class ConditionPatternTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("check_playbooks", CHECKER)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        cls.pattern = checker.condition_pattern(["claude", "codex"])

    def test_price_and_spend_conditions_take_dollars_with_up_to_two_decimals(self):
        for token in ("price-above:5", "price-above:2.5", "price-above:0.25", "spent-above:20",
                      "not spent-above:2.5", "not price-above:15", "budget-low", "claude-opus-above:50"):
            self.assertRegex(token, self.pattern)
        for token in ("price-above:", "price-above:x", "price-above:1.234", "spent-above:.5", "spent-above:5.",
                      "price-above:-1", "cost-above:5", "not  price-above:5"):
            self.assertNotRegex(token, self.pattern)


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class BundledPlaybooksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("check_playbooks", CHECKER)
        cls.checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.checker)
        cls.data = yaml.safe_load(cls.checker.BUNDLED.read_text(encoding="utf-8"))

    def test_bundled_playbooks_pass_checker(self):
        self.assertEqual(self.checker.check(self.checker.BUNDLED), 0)

    def test_review_then_audit_playbook_present_and_valid(self):
        playbooks = self.data["playbooks"]
        self.assertIn("review-then-audit", playbooks)
        pick_ids = [entry["playbook"] for entry in self.data.get("pickOrder", [])]
        self.assertIn("review-then-audit", pick_ids)
        phases = {phase["id"]: phase for phase in playbooks["review-then-audit"]["phases"]}
        self.assertIn("execute", phases)
        self.assertIn("audit", phases)
        self.assertFalse(phases["execute"].get("readOnly"))
        self.assertIn(phases["execute"].get("tier"), ("cheap", "standard"))
        self.assertTrue(phases["audit"].get("readOnly"))
        self.assertEqual(phases["audit"].get("tier"), "strong")


if __name__ == "__main__":
    unittest.main()
