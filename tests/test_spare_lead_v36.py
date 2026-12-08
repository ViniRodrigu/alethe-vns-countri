import datetime as dt
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
SCRIPTS_DIR = ROOT / "skills" / "alethe" / "scripts"
for path in (TESTS_DIR, SCRIPTS_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import routing  # noqa: E402
from test_failover import Base, runner  # noqa: E402

hook_spec = importlib.util.spec_from_file_location("spare_lead_hook", SCRIPTS_DIR / "hook.py")
hook = importlib.util.module_from_spec(hook_spec)
hook_spec.loader.exec_module(hook)


def make_usage(readings, threshold=80, stop_at=95):
    return {
        "criticalThreshold": threshold,
        "stopAt": stop_at,
        "providers": readings,
    }


def fresh(used, blocked=False):
    return {
        "missing": False,
        "stale": False,
        "blocked": blocked,
        "windows": {"5h": {"usedPercent": used, "reset": False}},
    }


def stale(used=0):
    return {
        "missing": False,
        "stale": True,
        "blocked": False,
        "windows": {"5h": {"usedPercent": used, "reset": False}},
    }


class PickProviderSpareLeadTest(unittest.TestCase):
    def test_spares_lead_with_headroom_and_prefixes_reason(self):
        usage = make_usage({"claude": fresh(20), "agy": fresh(0)})
        provider, reason, headroom = routing.pick_provider(
            ["claude", "agy"], usage, [], ["claude", "agy"], last_resort=["claude"]
        )
        self.assertEqual(provider, "agy")
        self.assertEqual(headroom, 80)
        self.assertTrue(reason.startswith("claude spared (spareLead); "), reason)

    def test_falls_back_to_lead_as_last_resort_when_others_blocked_or_stale(self):
        usage = make_usage({"claude": fresh(20), "agy": fresh(95, blocked=True), "codex": stale(10)})
        provider, reason, headroom = routing.pick_provider(
            ["codex", "claude", "agy"], usage, [], ["codex", "claude", "agy"], last_resort=["claude"]
        )
        self.assertEqual(provider, "claude")
        self.assertEqual(headroom, 60)
        self.assertTrue(reason.startswith("claude used as last resort (spareLead): "), reason)

    def test_unknown_and_past_threshold_fallbacks_put_last_resort_after_others(self):
        usage_unknown = make_usage({"claude": stale(10), "codex": stale(10)})
        provider, reason, headroom = routing.pick_provider(
            ["claude", "codex"], usage_unknown, [], ["claude", "codex"], last_resort=["claude"]
        )
        self.assertEqual(provider, "codex")
        self.assertIsNone(headroom)
        self.assertIn("quota unknown", reason)

        usage_past = make_usage({"claude": fresh(85), "codex": fresh(90)})
        provider, reason, headroom = routing.pick_provider(
            ["claude", "codex"], usage_past, [], ["claude", "codex"], last_resort=["claude"]
        )
        self.assertEqual(provider, "codex")
        self.assertEqual(headroom, -10)
        self.assertIn("past 80%", reason)

        usage_only_lead = make_usage({"claude": fresh(85), "codex": fresh(95, blocked=True)})
        provider, reason, headroom = routing.pick_provider(
            ["claude", "codex"], usage_only_lead, [], ["claude", "codex"], last_resort=["claude"]
        )
        self.assertEqual(provider, "claude")
        self.assertEqual(headroom, -5)
        self.assertTrue(reason.startswith("claude used as last resort (spareLead): "), reason)

    def test_empty_last_resort_matches_previous_behavior(self):
        cases = [
            (["claude", "agy"], make_usage({"claude": fresh(20), "agy": fresh(0)}), ["claude"], ["claude", "agy"]),
            (["claude", "agy"], make_usage({"claude": fresh(85), "agy": fresh(10)}), ["claude"], ["claude", "agy"]),
            (["claude", "codex"], make_usage({"claude": stale(), "codex": stale()}), ["claude"], ["claude", "codex"]),
            (["claude", "codex"], make_usage({"claude": fresh(85), "codex": fresh(90)}), ["claude"], ["claude", "codex"]),
        ]
        for candidates, usage, first_choice, order in cases:
            with self.subTest(candidates=candidates, first_choice=first_choice):
                self.assertEqual(
                    routing.pick_provider(candidates, usage, first_choice, order),
                    routing.pick_provider(candidates, usage, first_choice, order, last_resort=()),
                )


class SpareLeadPolicyAndDryRunTest(Base):
    def test_policy_set_and_show_spare_lead(self):
        code, out, err = self.call("policy", "show", "--file", self.policy)
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["policy"]["spareLead"])

        code, out, err = self.call("policy", "set", "--spare-lead", "on", "--file", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["policy"]["spareLead"])

        code, out, err = self.call("policy", "show", "--file", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["policy"]["spareLead"])

        code, out, err = self.call("policy", "set", "--spare-lead", "off", "--file", self.policy)
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["policy"]["spareLead"])

        with self.assertRaises(runner.PlanError):
            runner.validate_policy({**runner.DEFAULT_POLICY, "spareLead": "yes"})

    def test_dry_run_provider_auto_with_spare_lead_and_claude_lead_picks_agy(self):
        runner.save_policy(self.policy, {
            **runner.DEFAULT_POLICY,
            "onboarded": True,
            "spareLead": True,
            "providerOrder": ["claude", "agy", "codex"],
        })
        self.reading("claude", 20)
        self.reading("agy", 0)
        self.reading("codex", 50)
        plan_path = self.plan("spare-lead-dry-run", provider="auto")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            code, out, err = self.call("dry-run", plan_path, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["provider"], "agy")
        self.assertIn("claude spared (spareLead)", worker["routingNote"])

    def test_explicit_role_mapping_wins_unless_only_lead(self):
        self.assertEqual(
            routing.spare_lead_choices({"spareLead": True}, "claude", ["codex"]),
            (["codex"], ("claude",)),
        )
        self.assertEqual(
            routing.spare_lead_choices({"spareLead": True}, "claude", ["claude"]),
            ([], ("claude",)),
        )


class SpareLeadHookGuardTest(Base):
    def _pre_tool_event(self, subagent_type, description):
        return json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": subagent_type, "description": description},
            "cwd": str(self.root),
            "session_id": "spare-lead-test",
        })

    def test_hook_guards_implementation_agent_at_low_claude_quota_and_allows_explore(self):
        clean_env = {k: v for k, v in os.environ.items() if k != "ALETHE_ORCHESTRATE_WORKER"}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            runner.save_policy(self.policy, {
                **runner.DEFAULT_POLICY,
                "onboarded": True,
                "spareLead": True,
                "agentGuard": "ask",
            })
            self.reading("claude", 10)
            self.reading("agy", 0)

            impl_raw = hook.hook_output(self._pre_tool_event("general-purpose", "implement feature"))
            self.assertTrue(impl_raw)
            impl_out = json.loads(impl_raw)["hookSpecificOutput"]
            self.assertEqual(impl_out["permissionDecision"], "ask")
            self.assertIn("spareLead", impl_out["permissionDecisionReason"])
            self.assertIn("alethe worker", impl_out["permissionDecisionReason"])

            runner.save_policy(self.policy, {
                **runner.DEFAULT_POLICY,
                "onboarded": True,
                "spareLead": True,
                "agentGuard": "deny",
            })
            deny_raw = hook.hook_output(self._pre_tool_event("coder", "fix bug"))
            deny_out = json.loads(deny_raw)["hookSpecificOutput"]
            self.assertEqual(deny_out["permissionDecision"], "deny")
            self.assertIn("spareLead", deny_out["permissionDecisionReason"])

            runner.save_policy(self.policy, {
                **runner.DEFAULT_POLICY,
                "onboarded": True,
                "spareLead": True,
                "agentGuard": "warn",
            })
            warn_raw = hook.hook_output(self._pre_tool_event("coder", "refactor module"))
            warn_out = json.loads(warn_raw)["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", warn_out)
            self.assertIn("spareLead", warn_out["additionalContext"])

            explore_raw = hook.hook_output(self._pre_tool_event("Explore", "search codebase"))
            if explore_raw:
                explore_out = json.loads(explore_raw)["hookSpecificOutput"]
                self.assertNotIn("permissionDecision", explore_out)
                self.assertNotIn("spareLead", explore_out.get("additionalContext", ""))


if __name__ == "__main__":
    unittest.main()
