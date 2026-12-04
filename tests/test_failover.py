import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "orchestrate.py"
spec = importlib.util.spec_from_file_location("failover_orchestrate", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

FAKE = """
import json, sys
provider, result = sys.argv[1], sys.argv[2]
sys.stdin.read()
if provider == "codex":
    sys.stderr.write("You've hit your usage limit. Try again at 18:00.\\n")
    sys.exit(1)
open(result, "w").write("STATUS: DONE\\nSUMMARY: Finished on " + provider + ".")
print(json.dumps({"type": "result", "subtype": "success", "result": "STATUS: DONE\\nSUMMARY: Finished on " + provider + ".",
                  "session_id": "s", "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""


class Base(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="failover-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        previous_cwd = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous_cwd)
        self.policy = self.root / "policy.json"
        (self.root / "codex").mkdir()
        patcher = mock.patch.dict(os.environ, {
            "ALETHE_NO_REFRESH": "1",
            "CODEX_HOME": str(self.root / "codex"),
            "ALETHE_ORCHESTRATE_POLICY": str(self.policy),
            "ALETHE_ORCHESTRATE_HOME": str(self.root / "orchestrations"),
            "ALETHE_ORCHESTRATE_PLAYBOOKS": str(self.root / "alethe-playbooks.yaml"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        installed = mock.patch.object(runner, "available_builtin_providers", lambda: ["codex", "claude", "agy"])
        installed.start()
        self.addCleanup(installed.stop)
        self.now = dt.datetime.now(dt.timezone.utc)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def set_policy(self, switch="automatic", order=("codex", "claude", "agy")):
        runner.save_policy(self.policy, {**runner.DEFAULT_POLICY, "onboarded": True, "providerSwitch": switch,
                                         "providerOrder": list(order)})

    def reading(self, provider, used):
        runner.save_usage(self.policy, {"provider": provider, "source": "fixture", "observedAt": self.now.isoformat(),
            "windows": {"5h": {"usedPercent": used, "resetsAt": (self.now + dt.timedelta(hours=2)).isoformat()}}})

    def plan(self, name, **worker):
        path = self.root / (name + ".json")
        path.write_text(json.dumps({"version": 1, "strategy": "economy", "workers": [
            {"id": "unit", "provider": "codex", "mode": "read-only", "cwd": str(self.root), "task": "Read the fixture.",
             **worker}]}), encoding="utf-8")
        return path


class QuotaFailoverTest(Base):
    def monthly_cap(self, value=10, billing="api"):
        text = runner.read_playbooks(runner.bundled_playbooks_path())
        (self.root / "alethe-playbooks.yaml").write_text(
            text.replace("budget:\n", f"budget:\n  monthlyUsd: {{codex: {value}}}\n", 1), encoding="utf-8")
        self.policy.with_name("alethe-prices.json").write_text(
            json.dumps({"billing": {"codex": billing}}), encoding="utf-8")
        self.policy.with_name("alethe-spend.jsonl").write_text(json.dumps({
            "provider": "codex", "at": self.now.isoformat(), "usd": 10}) + "\n", encoding="utf-8")

    def test_playbook_rejects_bad_monthly_cap(self):
        for value in ("0", "-1", "true", "nope", "null", ".inf", ".nan"):
            with self.subTest(value=value):
                self.monthly_cap(value)
                with self.assertRaises(runner.PlanError):
                    runner.playbook_settings(self.policy)

    def test_auto_skips_provider_over_monthly_cap(self):
        self.monthly_cap()
        policy, usage, worker = self.routing_fixture(codex=1, claude=30)
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "codex"), "claude")
        worker["provider"] = "agy"
        self.assertEqual(runner.failover_target(worker, usage, policy, [], True), "claude")

    def test_explicit_provider_at_monthly_cap_moves_with_reason(self):
        self.monthly_cap()
        policy, usage, _ = self.routing_fixture(codex=1, claude=30)
        path = self.plan("monthly-explicit")
        plan = runner.validate_plan(runner.read_json(path), path, policy, policy_path=self.policy)
        workers = runner.apply_quota_failover(plan["workers"], policy, self.policy, usage)
        self.assertEqual(workers[0]["provider"], "claude")
        self.assertIn("codex reached its monthly cap of $10", workers[0]["routingNote"])

    def test_subscription_and_unsaved_billing_ignore_monthly_caps(self):
        for billing in ("subscription", None):
            with self.subTest(billing=billing):
                self.monthly_cap(billing=billing or "subscription")
                if billing is None:
                    self.policy.with_name("alethe-prices.json").unlink()
                policy, usage, worker = self.routing_fixture(codex=1, claude=30)
                self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "codex"), "codex")

    def test_invalid_playbooks_monthly_caps_ignored(self):
        self.monthly_cap()
        path = self.root / "alethe-playbooks.yaml"
        path.write_text(path.read_text(encoding="utf-8").replace(
            "profile: base", "profile: missing"), encoding="utf-8")
        with self.assertRaises(runner.PlanError):
            runner.playbook_settings(self.policy)
        policy, usage, worker = self.routing_fixture(codex=1, claude=30)
        policy["leadProvider"] = "codex"
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "codex"), "codex")
        worker["provider"] = "agy"
        self.assertEqual(runner.failover_target(worker, usage, policy, [], True), "codex")
        self.assertEqual(usage["monthlyCaps"], {})
        with mock.patch.object(runner.freellmapi, "detect", return_value={"installed": False, "hasKey": False}), \
                mock.patch.object(runner, "probe_provider", side_effect=lambda p: {"provider": p, "installed": False}):
            code, out, err = self.call("doctor", "--no-refresh", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["playbooks"]["valid"])

    def test_unreadable_prices_monthly_caps_ignored(self):
        self.monthly_cap()
        with mock.patch.object(runner, "load_prices", side_effect=OSError("unreadable")):
            policy, usage, worker = self.routing_fixture(codex=1, claude=30)
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "codex"), "codex")

    def test_worker_cost_appends_ledger_line(self):
        self.set_policy()
        fake = self.root / "cost.py"
        fake.write_text(FAKE.replace('if provider == "codex":', 'if False:').replace(
            '"session_id": "s",', '"session_id": "s", "total_cost_usd": 0.25,'), encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", self.plan("cost"), "--run-dir", self.root / "cost",
                                     "--policy", self.policy)
        self.assertEqual(code, 0, err)
        lines = self.policy.with_name("alethe-spend.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["provider"], "codex")
        self.assertEqual(entry["usd"], 0.25)
        self.assertIsNotNone(runner.timestamp(entry["at"]))

    def test_worker_without_cost_does_not_create_ledger(self):
        self.set_policy()
        fake = self.root / "no-cost.py"
        fake.write_text(FAKE.replace('if provider == "codex":', 'if False:'), encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", self.plan("no-cost"), "--run-dir", self.root / "no-cost",
                                     "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertFalse(self.policy.with_name("alethe-spend.jsonl").exists())

    def routing_fixture(self, **readings):
        self.set_policy()
        for provider, used in readings.items():
            self.reading(provider, used)
        return (runner.load_policy(self.policy), runner.usage_payload(self.policy, refresh=False),
                {"id": "unit", "provider": "codex", "mode": "read-only"})

    def test_auto_unit_goes_to_lead_family_with_headroom(self):
        policy, usage, worker = self.routing_fixture(claude=32, codex=10)
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "claude"), "claude")
        self.assertIn("first choice", worker["routingReason"])

    def test_auto_unit_moves_when_lead_past_threshold(self):
        policy, usage, worker = self.routing_fixture(claude=82, codex=40)
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "claude"), "codex")

    def test_explicit_roles_beat_lead_family(self):
        policy, usage, worker = self.routing_fixture(claude=10, codex=50)
        worker["roleProviders"] = ["codex"]
        self.assertEqual(runner.choose_provider("auto", worker, policy, usage, "claude"), "codex")

    def test_choose_provider_without_usage_keeps_v31_order(self):
        policy, _, worker = self.routing_fixture()
        self.assertEqual(runner.choose_provider("auto", worker, policy), policy["providerOrder"][0])

    def test_auto_with_model_still_errors(self):
        policy, usage, worker = self.routing_fixture(codex=10)
        for field in ("model", "effort"):
            with self.subTest(field=field), self.assertRaisesRegex(
                runner.PlanError, "worker unit cannot combine provider auto with model or effort"
            ):
                runner.choose_provider("auto", {**worker, field: "x"}, policy, usage, "claude")

    def test_explicit_provider_with_room_is_not_moved(self):
        policy, usage, _ = self.routing_fixture(codex=50, claude=10)
        path = self.plan("explicit")
        plan = runner.validate_plan(runner.read_json(path), path, policy, policy_path=self.policy)
        workers = runner.apply_quota_failover(plan["workers"], policy, self.policy, usage)
        self.assertEqual(workers[0]["provider"], "codex")
        self.assertIsNone(workers[0]["routingNote"])

    def test_failover_prefers_most_headroom_over_order(self):
        policy, usage, worker = self.routing_fixture(codex=97, agy=75, claude=20)
        policy["providerOrder"] = ["agy", "claude"]
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "fixture"}, clear=True), mock.patch.object(
            runner, "available_builtin_providers", return_value=["codex", "claude", "agy"]
        ):
            # The lead is the blocked current provider, so alternatives compete on headroom.
            self.assertEqual(runner.failover_target(worker, usage, policy, [], True), "claude")

    def test_refresh_usage_survives_corrupt_usage_file(self):
        self.policy.with_name("alethe-usage.json").write_text("{", encoding="utf-8")
        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "0"}), \
                mock.patch.object(runner, "codex_quota", return_value=None) as codex, \
                mock.patch.object(runner, "probe_claude_quota", return_value=None) as claude, \
                mock.patch.object(runner, "probe_agy_quota", return_value=None) as agy:
            result = runner.refresh_usage(self.policy)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"codex", "claude", "agy"})
        for probe in (codex, claude, agy):
            probe.assert_called_once()

    def test_doctor_no_refresh_flag(self):
        with mock.patch.object(runner, "refresh_usage", return_value={"codex": "refreshed"}) as refresh, \
                mock.patch.object(runner.freellmapi, "detect", return_value={"installed": False, "hasKey": False}), \
                mock.patch.object(runner, "probe_provider", side_effect=lambda provider: {
                    "provider": provider, "installed": False,
                }):
            code, out, err = self.call("doctor", "--no-refresh", "--policy", self.policy)
            self.assertEqual(code, 0, err)
            refresh.assert_not_called()
            self.assertEqual(json.loads(out)["refresh"], {})
            code, out, err = self.call("doctor", "--policy", self.policy)
            self.assertEqual(code, 0, err)
            refresh.assert_called_once_with(self.policy)
            self.assertEqual(json.loads(out)["refresh"], {"codex": "refreshed"})

    def test_lead_provider_policy_is_optional_and_validated(self):
        self.assertNotIn("leadProvider", runner.validate_policy({}))
        for provider in runner.BUILTIN_PROVIDERS:
            with self.subTest(provider=provider):
                runner.save_policy(self.policy, {"leadProvider": provider})
                self.assertEqual(runner.load_policy(self.policy)["leadProvider"], provider)
        for value in (None, "auto", "custom", "unknown", "", 1, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(runner.PlanError, "policy.leadProvider"):
                runner.validate_policy({"leadProvider": value})

    def test_validate_plan_uses_lead_policy_and_reports_routing_reason(self):
        policy, _, _ = self.routing_fixture(codex=10, claude=32)
        policy["leadProvider"] = "claude"
        path = self.plan("auto", provider="auto")
        with mock.patch.object(runner, "usage_payload", wraps=runner.usage_payload) as usage:
            plan = runner.validate_plan(runner.read_json(path), path, policy, policy_path=self.policy)
        usage.assert_called_once_with(self.policy, refresh=False)
        worker = plan["workers"][0]
        self.assertEqual(worker["provider"], "claude")
        self.assertEqual(worker["routingNote"], worker["routingReason"])
        self.assertIn("first choice", worker["routingNote"])

    def test_refresh_usage_environment_opt_out_does_no_work(self):
        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "1"}), \
                mock.patch.object(runner, "available_builtin_providers") as available, \
                mock.patch.object(runner, "usage_payload") as usage, \
                mock.patch.object(runner.quota, "refresh_stale") as refresh:
            self.assertEqual(runner.refresh_usage(self.policy), {})
        available.assert_not_called()
        usage.assert_not_called()
        refresh.assert_not_called()

    def test_commands_refresh_before_validating(self):
        path = self.plan("refresh-order")
        for command in (("dry-run",), ("validate",), ("run",), ("run", "--detach")):
            with self.subTest(command=command):
                events = []

                def validate(*args, **kwargs):
                    events.append("validate")
                    raise runner.PlanError("fixture stops before execution")

                with mock.patch.object(runner, "refresh_usage", side_effect=lambda path: events.append("refresh")), \
                        mock.patch.object(runner, "validate_plan", side_effect=validate), \
                        mock.patch.object(runner.subprocess, "Popen", side_effect=AssertionError("no real CLI")):
                    code, _, err = self.call(*command, path, "--policy", self.policy)
                self.assertEqual(code, 2, err)
                self.assertIn("fixture stops before execution", err)
                self.assertEqual(events, ["refresh", "validate"])

    def test_dry_run_moves_a_unit_off_a_provider_past_the_critical_line(self):
        self.set_policy()
        self.reading("codex", 85)
        self.reading("claude", 10)
        code, out, err = self.call("dry-run", self.plan("low"), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["provider"], "claude")
        self.assertIn("moved from codex to claude", worker["routingNote"])

    def test_ask_mode_keeps_the_unit_where_the_plan_put_it(self):
        self.set_policy(switch="ask")
        self.reading("codex", 85)
        self.reading("claude", 10)
        code, out, err = self.call("dry-run", self.plan("ask"), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["workers"][0]["provider"], "codex")

    def test_a_blocked_provider_moves_even_to_a_provider_with_unknown_quota(self):
        self.set_policy()
        self.reading("codex", 97)
        fake = self.root / "fake.py"
        fake.write_text(FAKE, encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan("blocked"), "--run-dir", self.root / "blocked", "--policy",
                                       self.policy, "--strategy", "economy")
        # claude has no reading: still better than stopping, so the run is not refused.
        self.assertNotIn("stop line", err)
        plan = json.loads((self.root / "blocked" / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["workers"][0]["provider"], "claude")

    def test_role_order_wins_for_auto_and_for_failover(self):
        (self.root / "alethe-playbooks.yaml").write_text(
            runner.read_playbooks(runner.bundled_playbooks_path()).replace(
                "roles: {}", "roles:\n  reviewer: [agy, claude]"), encoding="utf-8")
        self.set_policy()
        code, out, err = self.call("dry-run", self.plan("role", provider="auto", role="reviewer"), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["provider"], "agy")
        self.assertEqual(worker["routingNote"], "agy quota unknown; no provider has fresh headroom")

    def run_handoff_fixture(self, behavior="continue", isolate=True, quota_low=False, **worker):
        self.set_policy(order=("codex", "claude"))
        repo = self.root / "repo"
        repo.mkdir()
        for args in (("init", "-q"), ("-c", "user.name=Test", "-c", "user.email=test@example.com",
                                    "commit", "--allow-empty", "-qm", "fixture")):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        if quota_low:
            self.reading("codex", 97)
        fake = self.root / "handoff_cli.py"
        fake.write_text('''
import json, sys
from pathlib import Path
provider, result, behavior = sys.argv[1:]
prompt = sys.stdin.read()
if provider == "codex":
    Path("a.txt").write_text("partial", encoding="utf-8")
    sys.stderr.write("You've hit your usage limit.\\n")
    sys.exit(1)
if behavior == "quota_low":
    Path("a.txt").write_text("fresh", encoding="utf-8")
    Path("b.txt").write_text("done", encoding="utf-8")
elif behavior == "always_bad":
    Path("bad.txt").write_text("bad", encoding="utf-8")
elif behavior == "restart" and "## Previous attempt" in prompt:
    Path("bad.txt").write_text("bad", encoding="utf-8")
elif behavior == "restart":
    assert "## Clean restart" in prompt
    assert not Path("a.txt").exists() and not Path("bad.txt").exists()
    Path("a.txt").write_text("fresh", encoding="utf-8")
    Path("b.txt").write_text("done", encoding="utf-8")
else:
    assert Path("a.txt").exists()
    assert "## Previous attempt (codex:" in prompt
    Path("b.txt").write_text("done", encoding="utf-8")
Path("prompt.txt").write_text(prompt, encoding="utf-8")
Path(result).write_text("STATUS: DONE\\nSUMMARY: Finished.", encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "result": "STATUS: DONE\\nSUMMARY: Finished."}))
''', encoding="utf-8")
        path = self.plan("handoff-plan", mode="write", isolate=isolate, cwd=str(repo), task="Finish the fixture.",
                         acceptance={"command": sys.executable, "args": ["-c",
                             "from pathlib import Path; assert Path('a.txt').exists() and Path('b.txt').exists()"]},
                         **worker)
        workers = self.root / "handoff-run" / "workers"

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result),
                    "quota_low" if quota_low else behavior], True, "jsonl", result

        # Let the first worker hit stopAt at runtime rather than during plan routing.
        with mock.patch.object(runner, "build_invocation", side_effect=invocation), \
                mock.patch.object(runner, "apply_quota_failover", side_effect=lambda workers, *a: workers), \
                mock.patch.object(runner, "refuse_low_quota"):
            code, _, err = self.call("run", path, "--run-dir", workers.parent, "--policy", self.policy)
        outcome = json.loads((workers / "unit" / "outcome.json").read_text(encoding="utf-8"))
        return code, err, outcome, workers, repo

    def test_isolated_unit_continues_in_the_same_worktree_after_usage_limit(self):
        code, err, outcome, workers, _ = self.run_handoff_fixture()
        self.assertEqual(code, 0, err)
        self.assertEqual((outcome["status"], outcome["provider"]), ("succeeded", "claude"))
        first = json.loads((workers / "unit.attempt-1-codex" / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(outcome["worktree"], first["worktree"])
        patch = (workers / "unit" / "diff.patch").read_text(encoding="utf-8")
        self.assertIn("a.txt", patch)
        self.assertIn("b.txt", patch)
        prompt = (Path(outcome["worktree"]) / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("## Previous attempt (codex:", prompt)
        self.assertIn("- a.txt", prompt)
        package = json.loads((workers / "unit.handoff-1.json").read_text(encoding="utf-8"))
        self.assertIn("a.txt", package["touched"])
        self.assertTrue(outcome["failover"][0]["continued"])

    def test_continued_attempt_that_fails_acceptance_restarts_clean_once(self):
        code, err, outcome, workers, _ = self.run_handoff_fixture("restart")
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertTrue((workers / "unit.attempt-2-claude-continued" / "outcome.json").is_file())
        self.assertTrue(outcome["failover"][-1]["restarted"])
        prompt = (workers / "unit" / "prompt.txt").read_text(encoding="utf-8")
        self.assertTrue(prompt.startswith("Finish the fixture."))
        self.assertNotIn("## Previous attempt", prompt)
        self.assertIn("## Clean restart", prompt)

    def test_restart_happens_only_once(self):
        _, _, outcome, workers, _ = self.run_handoff_fixture("always_bad", acceptanceRetries=0)
        self.assertEqual((outcome["status"], outcome["failureKind"]), ("failed", "acceptance_failed"))
        self.assertEqual(sum(bool(step.get("restarted")) for step in outcome["failover"]), 1)
        self.assertTrue((workers / "unit.attempt-2-claude-continued" / "outcome.json").is_file())
        self.assertEqual(len(list(workers.glob("unit.attempt-*"))), 2)

    def test_non_isolated_unit_gets_handoff_without_reset(self):
        with mock.patch.object(runner, "run_git", wraps=runner.run_git) as git:
            code, err, outcome, workers, repo = self.run_handoff_fixture(isolate=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertTrue((repo / "a.txt").is_file())
        self.assertTrue((workers / "unit.handoff-1.json").is_file())
        self.assertFalse(any(call.args[1][0] in ("reset", "clean") for call in git.call_args_list))

    def test_quota_low_skip_builds_no_handoff(self):
        code, err, outcome, workers, _ = self.run_handoff_fixture(quota_low=True)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["provider"], "claude")
        self.assertFalse(list(workers.glob("*.handoff-*.json")))
        self.assertNotIn("continued", outcome["failover"][0])
        self.assertEqual(outcome["failover"][0]["reason"], "codex reached quota.stopAt before it started")

    def test_a_unit_that_hits_its_usage_limit_mid_run_finishes_on_the_next_provider(self):
        self.set_policy()
        fake = self.root / "fake.py"
        fake.write_text(FAKE, encoding="utf-8")

        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), worker["provider"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan("mid"), "--run-dir", self.root / "mid", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(out)["workers"][0]
        self.assertEqual(worker["status"], "succeeded")
        self.assertEqual(worker["provider"], "claude")
        outcome = json.loads((self.root / "mid" / "workers" / "unit" / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual([(step["from"], step["to"]) for step in outcome["failover"]], [("codex", "claude")])
        self.assertTrue((self.root / "mid" / "workers" / "unit.attempt-1-codex" / "outcome.json").is_file())


class ProfileTest(Base):
    def test_profile_switch_writes_the_user_copy(self):
        code, out, err = self.call("profile", "savings", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["active"], "savings")
        self.assertIn("profile: savings", (self.root / "alethe-playbooks.yaml").read_text(encoding="utf-8"))
        code, _, err = self.call("profile", "nope", "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("unknown profile", err)


class AllowCommandsTest(unittest.TestCase):
    def test_backslash_paths_and_their_control_characters_become_forward_slashes(self):
        normalize = runner.normalize_allowed_command
        self.assertEqual(normalize("php storage\x07pp\\private\\suite.php", "x"), "php storage/app/private/suite.php")
        self.assertEqual(normalize(r"C:\tools\run.cmd --x", "x"), "C:/tools/run.cmd --x")
        self.assertEqual(normalize(r"php vendor\bin\pest", "x"), "php vendor/bin/pest")
        self.assertEqual(normalize(r"php artisan test --filter Tests\Feature\InvoiceTest", "x"),
                         r"php artisan test --filter Tests\Feature\InvoiceTest")
        with self.assertRaises(runner.PlanError):
            normalize("php\x00 -v", "x")

    def test_project_commands_follow_the_manifests(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(runner.project_commands(root), [])
            (root / "artisan").write_text("<?php\n", encoding="utf-8")
            (root / "composer.json").write_text(json.dumps({"require-dev": {"pestphp/pest": "^3", "laravel/pint": "^1"}}),
                                                encoding="utf-8")
            (root / "package.json").write_text(json.dumps({"scripts": {"build": "vite build", "dev": "vite"}}),
                                               encoding="utf-8")
            (root / "pnpm-lock.yaml").write_text("", encoding="utf-8")
            commands = runner.project_commands(root)
        for expected in ("php -v", "php artisan test", "php vendor/bin/pest", "php vendor/bin/pint --test",
                         "node -v", "pnpm run build"):
            self.assertIn(expected, commands)
        self.assertNotIn("pnpm run dev", commands)
        self.assertFalse(any("\\" in command for command in commands))

    def test_agy_writer_without_a_list_gets_the_project_checks_plus_its_acceptance(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "artisan").write_text("<?php\n", encoding="utf-8")
            worker = {"id": "w", "provider": "agy", "mode": "write", "model": None, "effort": None, "resume": None,
                      "mcp": False, "task": "Do it.", "allowCommands": ['php artisan test --filter "A|B"'],
                      "allowCommandsExplicit": False}
            help_text = "--output-format --mode --print-timeout --add-dir --settings"
            with mock.patch.object(runner, "resolve_executable", lambda name: name), \
                    mock.patch.object(runner, "launch_command", lambda executable: [executable]), \
                    mock.patch.object(runner, "command_help", lambda *args: help_text):
                args = runner.build_invocation(worker, root, root, {}, None, 60)[0]
                allow = json.loads(Path(args[args.index("--settings") + 1]).read_text(encoding="utf-8"))["permissions"]["allow"]
                self.assertEqual(allow[0], 'command(php artisan test --filter "A|B")')
                self.assertIn("command(php artisan test)", allow)
                explicit = runner.build_invocation({**worker, "allowCommandsExplicit": True}, root, root, {}, None, 60)[0]
                allow = json.loads(Path(explicit[explicit.index("--settings") + 1]).read_text(encoding="utf-8"))["permissions"]["allow"]
                self.assertEqual(allow, ['command(php artisan test --filter "A|B")'])


if __name__ == "__main__":
    unittest.main()
