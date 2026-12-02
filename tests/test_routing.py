import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "routing.py"
spec = importlib.util.spec_from_file_location("routing", SCRIPT)
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)


def usage(**providers):
    # providers: name -> (used_week, stale, blocked)
    out = {}
    for name, (week, stale, blocked) in providers.items():
        out[name] = {"windows": {"week": {"usedPercent": week, "reset": False, "blocked": blocked}},
                     "missing": False, "stale": stale, "blocked": blocked, "ageMinutes": 1}
    return {"criticalThreshold": 80, "stopAt": 95, "providers": out}


class RoutingTest(unittest.TestCase):
    def test_lead_family_with_headroom_wins(self):
        u = usage(claude=(32, False, False), codex=(10, False, False))
        p, reason, h = routing.pick_provider(["codex", "claude"], u, ["claude"], ["codex", "claude"])
        self.assertEqual((p, h), ("claude", 48))
        self.assertIn("first choice", reason)

    def test_lead_past_threshold_goes_to_most_headroom(self):
        u = usage(claude=(82, False, False), codex=(40, False, False), agy=(70, False, False))
        p, reason, h = routing.pick_provider(["codex", "agy", "claude"], u, ["claude"], ["codex", "agy", "claude"])
        self.assertEqual((p, h), ("codex", 40))
        self.assertIn("claude past 80%", reason)

    def test_tie_within_five_points_prefers_tie_order(self):
        u = usage(codex=(30, False, False), agy=(27, False, False))
        p, _, _ = routing.pick_provider(["agy", "codex"], u, [], ["codex", "agy"])
        self.assertEqual(p, "codex")

    def test_unknown_beats_negative_when_no_one_has_room(self):
        u = usage(claude=(85, False, False), codex=(10, True, False))
        self.assertEqual(routing.pick_provider(["claude", "codex"], u, ["claude"], [])[0], "codex")

    def test_least_negative_when_all_known_past_threshold(self):
        u = usage(claude=(90, False, False), codex=(84, False, False))
        p, reason, h = routing.pick_provider(["claude", "codex"], u, ["claude"], [])
        self.assertEqual((p, h), ("codex", -4))
        self.assertIn("least used", reason)

    def test_all_blocked_returns_none(self):
        u = usage(claude=(96, False, True), codex=(97, False, True))
        self.assertEqual(routing.pick_provider(["claude", "codex"], u, ["claude"], [])[0], None)

    def test_uninstalled_provider_with_reading_is_never_picked(self):
        u = usage(agy=(1, False, False), codex=(60, False, False))
        self.assertEqual(routing.pick_provider(["codex"], u, ["agy"], ["agy"])[0], "codex")

    def test_lead_family_detection(self):
        avail = ["codex", "claude", "agy"]
        self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {}, avail), "claude")
        self.assertEqual(routing.lead_family({"CODEX_THREAD_ID": "x"}, {}, avail), "codex")
        self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {"leadProvider": "agy"}, avail), "agy")
        self.assertEqual(routing.lead_family({}, {"providerOrder": ["kimi", "codex"]}, avail), "codex")
        self.assertIsNone(routing.lead_family({"CLAUDECODE": "1"}, {}, ["codex"]))
        self.assertEqual(routing.lead_family({"CLAUDECODE": "1"}, {"providerOrder": ["codex"]}, ["codex"]), "codex")


if __name__ == "__main__":
    unittest.main()
