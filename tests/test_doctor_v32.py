import json
import os
import subprocess
import sys
from unittest import mock

from test_failover import Base, SCRIPT, runner


class DoctorV32Test(Base):
    def test_inventory_lists_names_only(self):
        payload = runner.api_key_inventory({"OPENAI_API_KEY": "sk-x"}, ["codex"])
        self.assertEqual(payload, {"present": ["OPENAI_API_KEY"], "notes": []})
        self.assertNotIn("sk-x", json.dumps(payload))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-x"}), \
                mock.patch.object(runner, "probe_provider", side_effect=lambda p: {
                    "provider": p, "installed": False, "launch": None}), \
                mock.patch.object(runner.freellmapi, "detect", return_value={"installed": False, "hasKey": False}):
            doctor = runner.doctor_payload(self.policy)
        self.assertIn("OPENAI_API_KEY", doctor["apiKeys"]["present"])
        self.assertNotIn("sk-x", json.dumps(doctor))

    def test_key_without_cli_goes_to_notes(self):
        payload = runner.api_key_inventory({"ANTHROPIC_API_KEY": "secret"}, ["codex"])
        self.assertEqual(payload["notes"], ["ANTHROPIC_API_KEY found; no worker uses it yet"])

    def test_blank_key_is_absent(self):
        for value in ("", " \t\n"):
            with self.subTest(value=value):
                self.assertEqual(runner.api_key_inventory({"OPENAI_API_KEY": value}, []),
                                 {"present": [], "notes": []})

    def test_openrouter_always_noted(self):
        payload = runner.api_key_inventory({"OPENROUTER_API_KEY": "secret"}, ["openrouter"])
        self.assertEqual(payload["present"], ["OPENROUTER_API_KEY"])
        self.assertEqual(payload["notes"], ["OPENROUTER_API_KEY found; no worker uses it yet"])

    def test_inventory_families_and_freellmapi_exception(self):
        env = {name: "secret" for name in runner.KNOWN_KEY_ENV}
        payload = runner.api_key_inventory(env, iter(["claude", "codex", "agy"]))
        self.assertEqual(payload["present"], list(runner.KNOWN_KEY_ENV))
        self.assertEqual(payload["notes"], ["OPENROUTER_API_KEY found; no worker uses it yet"])
        self.assertEqual(runner.api_key_inventory({"FREELLMAPI_API_KEY": "secret"}, [])["notes"], [])

    def test_doctor_cwd_scope(self):
        project = self.root / "project"
        project.mkdir()
        subprocess.run(["git", "init", str(project)], check=True, capture_output=True)
        (project / "package.json").write_text(json.dumps({"scripts": {"test": "test"}}), encoding="utf-8")
        with mock.patch.object(runner, "probe_provider", side_effect=lambda p: {
                "provider": p, "installed": False, "launch": None}), \
                mock.patch.object(runner.freellmapi, "detect", return_value={"installed": False, "hasKey": False}):
            code, out, err = self.call("doctor", "--no-refresh", "--policy", self.policy, "--cwd", project)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["mode"]["scope"], str(project.resolve()))
            self.assertEqual(payload["projectCommands"], runner.project_commands(project))
            self.assertTrue(payload["projectCommands"])
            nested = project / "nested"
            nested.mkdir()
            os.chdir(nested)
            self.assertEqual(runner.doctor_payload(self.policy)["mode"]["scope"], str(project.resolve()))
            os.chdir(self.root)
            self.assertEqual(runner.doctor_payload(self.policy)["mode"]["scope"], str(self.root.resolve()))

    def test_main_reconfigures_stdout_utf8(self):
        # A non-ASCII project path makes successful UTF-8 decoding meaningful.
        project = self.root / "projet\u00e9"
        project.mkdir()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "doctor", "--no-refresh", "--policy", str(self.policy),
             "--cwd", str(project)],
            env={**os.environ, "PYTHONIOENCODING": "cp1252"}, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(json.loads(result.stdout.decode("utf-8"))["mode"]["scope"], str(project.resolve()))

    def test_main_reconfigures_both_streams(self):
        with mock.patch.object(runner.sys, "stdout") as out, mock.patch.object(runner.sys, "stderr") as err:
            self.assertEqual(runner.main(["strategies"]), 0)
        out.reconfigure.assert_called_once_with(encoding="utf-8")
        err.reconfigure.assert_called_once_with(encoding="utf-8")
