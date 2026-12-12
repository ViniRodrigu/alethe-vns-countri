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


SCRIPT = Path(__file__).resolve().parents[1] / "skills/alethe/scripts/orchestrate.py"
spec = importlib.util.spec_from_file_location("quota_v40_runner", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class QuotaV40Test(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.policy = self.root / "policy.json"
        patcher = mock.patch.dict(os.environ, {
            "ALETHE_NO_REFRESH": "1", "CODEX_HOME": str(self.root / "codex"),
            "ALETHE_ORCHESTRATE_HOME": str(self.root / "orchestrations"),
            "ALETHE_ORCHESTRATE_PLAYBOOKS": str(self.root / "playbooks.yaml"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = dt.datetime.now(dt.timezone.utc)
        self.plan_path = self.root / "plan.json"
        self.raw = {"version": 1, "strategy": "economy", "workers": [{
            "id": "unit", "provider": "codex", "mode": "read-only", "cwd": str(Path.cwd()),
            "task": "Inspect the code.", "model": "gpt-5.1-codex-mini", "effort": "low"}]}
        self.plan_path.write_text(json.dumps(self.raw), encoding="utf-8")

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = runner.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def reading(self, used=20, age=0):
        return {"provider": "codex", "observedAt": (self.now - dt.timedelta(minutes=age)).isoformat(),
                "source": "fixture", "windows": {"5h": {"usedPercent": used,
                "resetsAt": (self.now + dt.timedelta(hours=2)).isoformat()}}}

    def test_usage_explicit_refresh(self):
        def probe(path):
            runner.save_usage(path, self.reading(31))
            return self.reading(31)
        with mock.patch.object(runner, "probe_codex_quota", side_effect=probe) as refresh:
            code, out, err = self.call("usage", "--refresh-codex", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        refresh.assert_called_once()
        self.assertEqual(json.loads(out)["providers"]["codex"]["windows"]["5h"]["usedPercent"], 31)

    def test_probe_uses_minimal_read_only_worker(self):
        playbooks = runner.parse_playbooks_yaml(runner.bundled_playbooks_path().read_text(encoding="utf-8"))
        playbooks["profile"] = "savings"
        playbooks["tiers"]["cheap"]["codex"] = {"model": "base-cheap", "effort": "low"}
        playbooks["profiles"]["savings"]["tiers"]["cheap"] = {
            "codex": {"model": "account-cheap", "effort": "medium"}}
        reading = self.reading()
        reading["observedAt"] = (self.now + dt.timedelta(seconds=1)).isoformat()
        for override in (None, {"model": "policy-cheap", "effort": "low"}):
            with self.subTest(override=override):
                policy = {**runner.DEFAULT_POLICY, "modelTiers": {"cheap": {"codex": override}} if override else {}}
                self.policy.write_text(json.dumps(policy), encoding="utf-8")
                with mock.patch.object(runner, "loaded_playbooks", return_value=("", playbooks)), \
                     mock.patch.object(runner, "build_invocation", return_value=(["mock-codex"], True, "jsonl", self.root / "result")) as build, \
                     mock.patch.object(runner.subprocess, "run", return_value=mock.Mock(stdout=b"", returncode=0)), \
                     mock.patch.object(runner, "codex_quota", return_value=reading):
                    self.assertEqual(runner.probe_codex_quota(self.policy), reading)
                worker = build.call_args.args[0]
                expected = override or {"model": "account-cheap", "effort": "medium"}
                self.assertEqual((worker["model"], worker["effort"]), (expected["model"], expected["effort"]))
                self.assertEqual((worker["tier"], worker["mode"], worker["mcp"]), ("cheap", "read-only", False))

    def test_probe_does_not_relabel_an_old_reading_as_fresh(self):
        with mock.patch.object(runner, "build_invocation", return_value=(["mock"], True, "jsonl", self.root / "result")), \
             mock.patch.object(runner.subprocess, "run", return_value=mock.Mock(stdout=b"")), \
             mock.patch.object(runner, "codex_quota", return_value=self.reading(age=30)):
            self.assertIsNone(runner.probe_codex_quota(self.policy))

    def test_automatic_refresh_at_ten_minutes_and_only_for_codex(self):
        runner.save_usage(self.policy, self.reading(age=11))
        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "0"}), \
             mock.patch.object(runner, "probe_codex_quota", return_value=self.reading()) as probe:
            runner.refresh_wave_codex(self.raw, self.policy)
            self.assertEqual(probe.call_count, 1)
            runner.refresh_wave_codex({"workers": [{"provider": "claude"}]}, self.policy)
            self.assertEqual(probe.call_count, 1)
        runner.save_usage(self.policy, self.reading(age=1))
        with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "0"}), \
             mock.patch.object(runner, "probe_codex_quota") as probe:
            runner.refresh_wave_codex(self.raw, self.policy)
            probe.assert_not_called()

    def test_no_fresh_reading_warns_and_preserves_stop_line(self):
        for force in (False, True):
            for used in (20, 99):
                with self.subTest(force=force, used=used):
                    runner.save_usage(self.policy, self.reading(used, age=30))
                    before = runner.usage_payload(self.policy, refresh=False)["providers"]["codex"]
                    err = io.StringIO()
                    with mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "0"}), \
                         mock.patch.object(runner, "probe_codex_quota", return_value=None) as probe, \
                         contextlib.redirect_stderr(err):
                        runner.refresh_wave_codex(self.raw, self.policy, force=force)
                    probe.assert_called_once()
                    self.assertEqual(err.getvalue().count("warning:"), 1)
                    self.assertIn("previous quota reading", err.getvalue())
                    self.assertEqual(runner.usage_payload(self.policy, refresh=False)["providers"]["codex"], before)
                    self.assertEqual(runner.quota_refusal(self.raw["workers"], self.policy) is not None, used == 99)

    def test_probe_error_warns_in_wave(self):
        err = io.StringIO()
        with mock.patch.object(runner, "probe_codex_quota", side_effect=runner.PlanError("probe timed out")), \
             contextlib.redirect_stderr(err):
            runner.refresh_wave_codex(self.raw, self.policy, force=True)
        self.assertEqual(err.getvalue().count("warning:"), 1)
        self.assertIn("probe timed out", err.getvalue())

    def test_usage_explicit_refresh_reports_missing_fresh_reading(self):
        with mock.patch.object(runner, "probe_codex_quota", return_value=None):
            code, out, err = self.call("usage", "--refresh-codex", "--policy", self.policy)
        self.assertEqual(code, 0)
        self.assertIn("Codex printed no fresh rate-limit information", err)
        self.assertEqual(err.count("warning:"), 1)
        self.assertIn("codex", json.loads(out)["providers"])

    def test_partial_token_counts_survive_missing_completion(self):
        values = [{"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"input_tokens": total, "cached_input_tokens": 95, "output_tokens": 10}}}}
                  for total in (100, 200)]
        values.append({"type": "error", "message": "usage limit reached"})
        usage = runner.extract_metrics(values)["usage"]
        self.assertEqual(usage["inputTokens"], 105)
        self.assertEqual(usage["cacheReadTokens"], 95)

    def test_completed_turns_plus_partial_usage_are_not_dropped(self):
        values = [{"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 3}},
                  {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 2}}]
        self.assertEqual(runner.reported_total_tokens(runner.extract_metrics(values)["usage"]), 35)

    def test_failed_worker_contributes_observed_delta_and_cached_weight(self):
        first, last = self.reading(20, age=1), self.reading(70)
        outcomes = [{"id": "unit", "status": "failed", "failureKind": "usage_limit", "metrics": {
            "usage": {"inputTokens": 5, "cacheReadTokens": 950, "outputTokens": 10}}}]
        samples = runner.quota_samples(self.raw["workers"], outcomes, {"codex": first}, {"codex": last}, self.now)
        self.assertEqual(samples[0]["perWorker"]["5h"], 50)
        self.assertEqual(samples[0]["weightedTokensPerWorker"], 110)
        runner.save_usage(self.policy, last)
        runner.save_quota_samples(self.policy, samples)
        forecast, warnings = runner.quota_forecast(self.raw["workers"], self.policy, runner.usage_payload(self.policy, refresh=False))
        self.assertEqual(forecast["codex"]["windows"]["5h"]["projectedPercent"], 50)
        self.assertEqual(forecast["codex"]["projectedWeightedTokens"], 110)
        self.assertTrue(warnings)

    def test_write_brief_default_and_explicit_budget(self):
        def brief(task, mode="write"):
            return runner.load_task({"task": task, "mode": mode}, self.root, None)
        self.assertIn(runner.TEST_BUDGET_NOTE, brief("Fix the bug."))
        self.assertIn(runner.TEST_BUDGET_NOTE, brief("Run only tests affected by the change."))
        self.assertNotIn(runner.TEST_BUDGET_NOTE, brief("Test budget: one execution."))
        self.assertNotIn(runner.TEST_BUDGET_NOTE, brief("Run tests at most twice."))
        self.assertNotIn(runner.TEST_BUDGET_NOTE, brief("Inspect code.", "read-only"))

    def test_empty_policy_conservation_argument_clears_list(self):
        self.policy.write_text(json.dumps({**runner.DEFAULT_POLICY, "conserveProviders": ["claude"]}), encoding="utf-8")
        code, out, err = self.call("policy", "set", "--file", self.policy, "--conserve-providers", "")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["policy"]["conserveProviders"], [])

    def test_per_wave_pin_keeps_saved_policy_and_reports_exception(self):
        policy = {**runner.DEFAULT_POLICY, "conserveProviders": ["claude"]}
        self.policy.write_text(json.dumps(policy), encoding="utf-8")
        self.raw["workers"][0].update(provider="claude", model="haiku")
        self.raw["allowConserved"] = ["claude"]
        plan = runner.validate_plan(self.raw, self.plan_path, policy, policy_path=self.policy)
        self.assertEqual(plan["workers"][0]["provider"], "claude")
        self.assertEqual(runner.load_policy(self.policy)["conserveProviders"], ["claude"])
        self.assertEqual(runner.plan_payload(plan, self.plan_path, self.policy)["allowConserved"], ["claude"])

    def test_cli_pin_refresh_and_brief_show_resolved_model_effort_and_warning(self):
        self.policy.write_text(json.dumps({**runner.DEFAULT_POLICY, "conserveProviders": ["codex"]}), encoding="utf-8")
        self.raw["workers"][0]["model"] = "unknown-model-for-fixture"
        self.plan_path.write_text(json.dumps(self.raw), encoding="utf-8")
        with mock.patch.object(runner, "probe_codex_quota", return_value=self.reading()) as probe:
            code, out, err = self.call("dry-run", self.plan_path, "--policy", self.policy,
                                      "--allow-provider", "codex", "--refresh-codex", "--brief")
        self.assertEqual(code, 0, err)
        probe.assert_called_once()
        self.assertIn("unknown-model-for-fixture", out)
        self.assertIn("low", out)
        self.assertIn("known `models` list", out)

    def test_journal_records_structured_wave_exception(self):
        runner.add_note(self.root, "Wave allows conserved providers: claude", "change", {"allowConserved": ["claude"]})
        self.assertEqual(runner.read_journal(self.root)[0]["allowConserved"], ["claude"])

    def test_unknown_model_warning_belongs_to_plan_not_cost_advisory(self):
        self.raw["workers"][0]["model"] = "unknown-model-for-fixture"
        plan = runner.validate_plan(self.raw, self.plan_path, runner.DEFAULT_POLICY, policy_path=self.policy)
        preview = runner.plan_payload(plan, self.plan_path, self.policy)
        advisory = runner.preview_usage_cost(preview["workers"], self.policy)
        self.assertTrue(any("known `models` list" in warning for warning in preview["warnings"]))
        self.assertFalse(any("known `models` list" in warning for warning in advisory["warnings"]))

    def test_run_records_exception_without_changing_policy(self):
        self.raw["workers"][0]["cwd"] = str(self.root)
        self.plan_path.write_text(json.dumps(self.raw), encoding="utf-8")
        policy = {**runner.DEFAULT_POLICY, "conserveProviders": ["codex"],
                  "trust": {"cwdRoots": [str(self.root)]}}
        self.policy.write_text(json.dumps(policy), encoding="utf-8")
        fake = Path(__file__).with_name("fake_usage_cli.py")
        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), "codex", str(result)], True, "jsonl", result
        target = self.root / "wave"
        runner.save_usage(self.policy, self.reading(age=30))
        with mock.patch.dict(os.environ, {runner.WORKER_ENV_FLAG: "", "ALETHE_NO_REFRESH": "0"}), \
             mock.patch.object(runner, "refresh_usage", return_value={}), \
             mock.patch.object(runner, "codex_quota", return_value=None), \
             mock.patch.object(runner, "probe_codex_quota", return_value=None) as probe, \
             mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, out, err = self.call("run", self.plan_path, "--policy", self.policy,
                                      "--run-dir", target, "--allow-provider", "codex")
        self.assertEqual(code, 0, err)
        probe.assert_called_once()
        self.assertEqual(err.count("continuing with the previous quota reading"), 1)
        self.assertEqual(json.loads(out)["workers"][0]["status"], "succeeded")
        self.assertEqual(runner.read_json(target / "plan.json")["allowConserved"], ["codex"])
        self.assertEqual(runner.read_journal(target)[0]["allowConserved"], ["codex"])
        self.assertEqual(runner.load_policy(self.policy)["conserveProviders"], ["codex"])

    def test_crash_after_stdout_retains_usage_in_outcome(self):
        self.raw["workers"][0]["cwd"] = str(self.root)
        self.plan_path.write_text(json.dumps(self.raw), encoding="utf-8")
        self.policy.write_text(json.dumps({**runner.DEFAULT_POLICY, "trust": {"cwdRoots": [str(self.root)]}}), encoding="utf-8")
        fake = Path(__file__).with_name("fake_usage_cli.py")
        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), "codex", str(result)], True, "jsonl", result
        with mock.patch.dict(os.environ, {runner.WORKER_ENV_FLAG: ""}), \
             mock.patch.object(runner, "build_invocation", side_effect=invocation), \
             mock.patch.object(runner, "classify_result", side_effect=RuntimeError("fixture crash")):
            code, out, err = self.call("run", self.plan_path, "--policy", self.policy,
                                      "--run-dir", self.root / "crash")
        self.assertEqual(code, 1, err)
        outcome = json.loads(out)["workers"][0]
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(runner.reported_total_tokens(outcome["metrics"]["usage"]), 150)


if __name__ == "__main__":
    unittest.main()
