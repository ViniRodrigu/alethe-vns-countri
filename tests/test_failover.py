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
        self.assertEqual(worker["routingNote"], "selected by role reviewer")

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
