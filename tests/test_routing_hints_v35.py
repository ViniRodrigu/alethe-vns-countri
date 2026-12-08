import json
import unittest
from unittest import mock

from test_failover import Base, runner


class PinnedProviderHintTest(Base):
    def warnings(self, **worker):
        # "ask" keeps quota failover from moving the unit before the hint is considered
        self.set_policy(switch="ask")
        path = self.plan("hint", **worker)
        code, out, err = self.call("dry-run", path, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        preview = json.loads(out)
        return preview, [line for line in preview["warnings"] if "is pinned" in line]

    def test_pinned_provider_with_less_room_gets_a_hint(self):
        self.reading("codex", 85)
        self.reading("agy", 10)
        preview, hints = self.warnings(provider="codex")
        self.assertEqual(preview["workers"][0]["provider"], "codex")
        self.assertEqual(len(hints), 1)
        self.assertTrue(hints[0].startswith("unit: provider codex is pinned; the router would pick agy ("))
        self.assertTrue(hints[0].endswith("); use provider auto to let quota decide"))

    def test_pinned_model_hint_says_auto_does_not_take_it(self):
        self.reading("codex", 85)
        self.reading("agy", 10)
        _, hints = self.warnings(provider="codex", model="some-model")
        self.assertIn("drop model and effort", hints[0])

    def test_validate_reports_the_hint(self):
        self.set_policy(switch="ask")
        self.reading("codex", 85)
        self.reading("agy", 10)
        code, out, err = self.call("validate", self.plan("hint"), "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(any("is pinned" in line for line in json.loads(out)["warnings"]))

    def test_pinned_provider_with_most_room_has_no_hint(self):
        self.reading("codex", 85)
        self.reading("claude", 50)
        self.reading("agy", 10)
        self.assertEqual(self.warnings(provider="agy")[1], [])

    def test_small_difference_has_no_hint(self):
        self.reading("codex", 30)
        self.reading("agy", 15)
        self.assertEqual(self.warnings(provider="codex")[1], [])

    def test_unknown_pinned_quota_has_no_hint(self):
        self.reading("agy", 10)
        self.assertEqual(self.warnings(provider="codex")[1], [])

    def test_auto_has_no_hint(self):
        self.reading("codex", 85)
        self.reading("agy", 10)
        self.assertEqual(self.warnings(provider="auto")[1], [])

    def test_resumed_session_has_no_hint(self):
        self.reading("codex", 85)
        self.reading("agy", 10)
        self.assertEqual(self.warnings(provider="codex", resume="session-1")[1], [])


class UnusedAgyModelsTest(Base):
    def cache(self, *models):
        runner.agy_models_path(self.policy).write_text(
            json.dumps({"models": [{"id": name, "name": name} for name in models]}), encoding="utf-8")

    def used_models(self):
        data = runner.loaded_playbooks(self.policy)[1]
        layers = [data, *data["profiles"].values()]
        return sorted({providers["agy"]["model"] for layer in layers
                       for providers in layer.get("tiers", {}).values() if providers.get("agy", {}).get("model")})

    def test_model_no_tier_uses_is_returned(self):
        self.cache(*self.used_models(), "brand-new-model")
        self.assertEqual(runner.unused_agy_models(self.policy), ["brand-new-model"])

    def test_every_listed_model_used_is_empty(self):
        self.assertTrue(self.used_models())
        self.cache(*self.used_models())
        self.assertEqual(runner.unused_agy_models(self.policy), [])

    def test_silent_without_cache_or_agy(self):
        self.assertEqual(runner.unused_agy_models(self.policy), [])
        self.cache("brand-new-model")
        with mock.patch.object(runner, "available_builtin_providers", lambda: ["codex"]):
            self.assertEqual(runner.unused_agy_models(self.policy), [])

    def test_usage_reports_the_list_and_keeps_json_on_stdout(self):
        self.cache("brand-new-model")
        code, out, err = self.call("usage", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["unusedAgyModels"], ["brand-new-model"])
        self.assertIn("Antigravity lists models no tier uses: brand-new-model; edit tiers", err)

    def test_doctor_reports_the_list(self):
        self.cache("brand-new-model")
        with mock.patch.object(runner.freellmapi, "detect", return_value={"installed": False, "hasKey": False}), \
                mock.patch.object(runner, "probe_provider",
                                           side_effect=lambda p: {"provider": p, "installed": False}):
            code, out, err = self.call("doctor", "--no-refresh", "--policy", self.policy)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["unusedAgyModels"], ["brand-new-model"])
        self.assertIn(runner.unused_agy_line(["brand-new-model"]), payload["hints"])


if __name__ == "__main__":
    unittest.main()
