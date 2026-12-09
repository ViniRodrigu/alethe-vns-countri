import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.test_orchestrate import Fixtures, git, orchestrate, remove_tree


class AttachmentsTest(Fixtures):
    def setUp(self):
        super().setUp()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def test_validate_accepts_and_rejects_attachments(self):
        repo = self.make_repo()
        ext_file = self.outside / "spec.md"
        ext_file.write_text("hello spec\n", encoding="utf-8")
        rel_dir = repo.parent / "sibling"
        rel_dir.mkdir()
        rel_file = rel_dir / "notes.txt"
        rel_file.write_text("notes\n", encoding="utf-8")

        # Valid isolated with absolute and relative-to-cwd paths
        plan = self.write_plan("valid_iso", {
            "version": 1,
            "workers": [
                self.worker("w1", "write", ["write", "a.txt"], "text", repo, isolate=True,
                            attachments=[str(ext_file), "../sibling/notes.txt"]),
            ],
        })
        code, out, err = self.call("validate", plan, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["valid"])

        # Reject non-array
        bad_type = self.write_plan("bad_type", {
            "version": 1,
            "workers": [self.worker("w1", "read-only", ["claude"], "json", repo, attachments=str(ext_file))],
        })
        code, _, err = self.call("validate", bad_type, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("attachments must be an array", err)

        # Reject missing file
        missing = self.write_plan("missing", {
            "version": 1,
            "workers": [self.worker("w1", "read-only", ["claude"], "json", repo,
                                    attachments=[str(self.outside / "nope.txt")])],
        })
        code, _, err = self.call("validate", missing, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("does not exist", err)

        # Reject > 20 attachments
        many = []
        for idx in range(21):
            p = self.outside / f"f{idx}.txt"
            p.write_text("x", encoding="utf-8")
            many.append(str(p))
        too_many = self.write_plan("too_many", {
            "version": 1,
            "workers": [self.worker("w1", "write", ["write", "a.txt"], "text", repo, isolate=True, attachments=many)],
        })
        code, _, err = self.call("validate", too_many, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("at most 20", err)

        # Reject > 2 MB for isolated
        huge = self.outside / "huge.bin"
        huge.write_bytes(b"a" * (2 * 1024 * 1024 + 1))
        too_big = self.write_plan("too_big", {
            "version": 1,
            "workers": [self.worker("w1", "write", ["write", "a.txt"], "text", repo, isolate=True,
                                    attachments=[str(huge)])],
        })
        code, _, err = self.call("validate", too_big, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("2 MB", err)

        # Reject >= 200 KB for non-isolated, accept for isolated
        medium = self.outside / "medium.txt"
        medium.write_bytes(b"b" * (200 * 1024))
        non_iso = self.write_plan("non_iso_big", {
            "version": 1,
            "workers": [self.worker("w1", "read-only", ["claude"], "json", repo, attachments=[str(medium)])],
        })
        code, _, err = self.call("validate", non_iso, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("200 KB", err)

        iso_med = self.write_plan("iso_med", {
            "version": 1,
            "workers": [self.worker("w1", "write", ["write", "a.txt"], "text", repo, isolate=True,
                                    attachments=[str(medium)])],
        })
        code, _, err = self.call("validate", iso_med, "--policy", self.policy)
        self.assertEqual(code, 0, err)

    def test_isolated_copies_attachment_and_excludes_from_changes(self):
        repo = self.make_repo()
        ext_file = self.outside / "context.md"
        ext_file.write_text("important external context\n", encoding="utf-8")
        run_dir = self.root / "run-iso"
        plan = self.write_plan("iso_run", {
            "version": 1,
            "workers": [
                self.worker("w1", "write", ["writes", "src/out.txt"], "text", repo,
                            isolate=True, allowedPaths=["src/out.txt"], attachments=[str(ext_file)]),
            ],
        })
        code, _, err = self.call("run", plan, "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 0, err)

        worker_dir = run_dir / "workers" / "w1"
        outcome = json.loads((worker_dir / "outcome.json").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome.get("scopeViolations"), [])

        worktree = Path(outcome["worktree"])
        copied = worktree / ".alethe-attachments" / "context.md"
        self.assertTrue(copied.is_file())
        self.assertEqual(copied.read_text(encoding="utf-8"), "important external context\n")

        prompt = (worker_dir / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("Attached file context.md is at .alethe-attachments/context.md", prompt)

        diff_text = (worker_dir / "diff.patch").read_text(encoding="utf-8")
        self.assertIn("src/out.txt", diff_text)
        self.assertNotIn(".alethe-attachments", diff_text)

    def test_non_isolated_inlines_attachment_into_prompt(self):
        repo = self.make_repo()
        ext_file = self.outside / "brief_ref.txt"
        ext_file.write_text("inline body line 1\ninline body line 2\n", encoding="utf-8")
        run_dir = self.root / "run-non-iso"
        plan = self.write_plan("non_iso_run", {
            "version": 1,
            "workers": [
                self.worker("r1", "read-only", ["claude"], "json", repo, attachments=[str(ext_file)]),
            ],
        })
        code, _, err = self.call("run", plan, "--run-dir", run_dir, "--policy", self.policy)
        self.assertEqual(code, 0, err)

        prompt = (run_dir / "workers" / "r1" / "prompt.txt").read_text(encoding="utf-8")
        self.assertIn("Attachment: brief_ref.txt", prompt)
        self.assertIn("inline body line 1", prompt)
        self.assertFalse((repo / ".alethe-attachments").exists())

    def test_outside_path_warning_appears_and_disappears_when_attached(self):
        repo = self.make_repo()
        ext_win = self.outside / "win_ref.txt"
        ext_win.write_text("data\n", encoding="utf-8")
        ext_other = self.outside / "other_ref.txt"
        ext_other.write_text("other\n", encoding="utf-8")
        api_route = "/api/v1/users"
        inside_file = repo / "README.md"

        task_file = self.root / "task.md"
        task_file.write_text(
            f"Read {ext_win} and {ext_other} and {api_route} and {inside_file} and https://example.com/a/b.\n",
            encoding="utf-8",
        )

        # Without attachments: existing outside paths warn; inside path, URL, and non-existent API route do not
        plan_no_att = self.write_plan("warn_plan", {
            "version": 1,
            "workers": [
                {
                    "id": "w1",
                    "provider": "custom",
                    "mode": "write",
                    "cwd": str(repo),
                    "command": self.worker("w1", "write", ["write", "a.txt"], "text", repo)["command"],
                    "args": self.worker("w1", "write", ["write", "a.txt"], "text", repo)["args"],
                    "outputFormat": "text",
                    "isolate": True,
                    "taskFile": str(task_file),
                }
            ],
        })
        code, out, err = self.call("validate", plan_no_att, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        warnings = json.loads(out)["warnings"]
        self.assertTrue(any(f"worker w1 cites {ext_win}, outside its checkout; an isolated worker cannot read it: add it to attachments" in w for w in warnings), warnings)
        self.assertTrue(any(f"worker w1 cites {ext_other}, outside its checkout; an isolated worker cannot read it: add it to attachments" in w for w in warnings), warnings)
        self.assertFalse(any(api_route in w for w in warnings), warnings)
        self.assertFalse(any("README.md" in w for w in warnings), warnings)
        self.assertFalse(any("example.com" in w for w in warnings), warnings)

        code, dry_out, err = self.call("dry-run", plan_no_att, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        dry_warnings = json.loads(dry_out)["warnings"]
        self.assertTrue(any(str(ext_win) in w for w in dry_warnings), dry_warnings)
        self.assertFalse(any(api_route in w for w in dry_warnings), dry_warnings)

        # With ext_win attached: warning for ext_win disappears, ext_other remains
        plan_with_att = self.write_plan("warn_plan_att", {
            "version": 1,
            "workers": [
                {
                    "id": "w1",
                    "provider": "custom",
                    "mode": "write",
                    "cwd": str(repo),
                    "command": self.worker("w1", "write", ["write", "a.txt"], "text", repo)["command"],
                    "args": self.worker("w1", "write", ["write", "a.txt"], "text", repo)["args"],
                    "outputFormat": "text",
                    "isolate": True,
                    "taskFile": str(task_file),
                    "attachments": [str(ext_win)],
                }
            ],
        })
        code, out, err = self.call("validate", plan_with_att, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        warnings_after = json.loads(out)["warnings"]
        self.assertFalse(any(str(ext_win) in w for w in warnings_after), warnings_after)
        self.assertTrue(any(str(ext_other) in w for w in warnings_after), warnings_after)

    def test_is_attachment_path_strips_only_literal_dot_slash(self):
        self.assertTrue(orchestrate.is_attachment_path(".alethe-attachments/spec.md"))
        self.assertTrue(orchestrate.is_attachment_path("./.alethe-attachments/spec.md"))
        self.assertTrue(orchestrate.is_attachment_path("././.alethe-attachments/spec.md"))
        self.assertTrue(orchestrate.is_attachment_path(r".\.alethe-attachments\spec.md"))
        self.assertTrue(orchestrate.is_attachment_path(".alethe-attachments"))
        self.assertFalse(orchestrate.is_attachment_path("alethe-attachments/spec.md"))
        self.assertFalse(orchestrate.is_attachment_path("src/.alethe-attachments/spec.md"))

    def test_case_insensitive_attachment_name_collision_rejected(self):
        repo = self.make_repo()
        dir_a = self.outside / "a"
        dir_b = self.outside / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        file_upper = dir_a / "Report.txt"
        file_lower = dir_b / "report.txt"
        file_upper.write_text("upper\n", encoding="utf-8")
        file_lower.write_text("lower\n", encoding="utf-8")

        plan = self.write_plan("case_collision", {
            "version": 1,
            "workers": [
                self.worker("w1", "read-only", ["claude"], "json", repo,
                            attachments=[str(file_upper), str(file_lower)]),
            ],
        })
        code, _, err = self.call("validate", plan, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("duplicate attachment filename", err)

    def test_attachment_outside_trust_roots_rejected(self):
        repo = self.make_repo()
        untrusted_dir = Path(tempfile.mkdtemp(prefix="alethe-untrusted-"))
        self.addCleanup(remove_tree, untrusted_dir)
        secret = untrusted_dir / "secret.txt"
        secret.write_text("secret\n", encoding="utf-8")

        plan = self.write_plan("untrusted_att", {
            "version": 1,
            "workers": [
                self.worker("w1", "read-only", ["claude"], "json", repo, attachments=[str(secret)]),
            ],
        })
        code, _, err = self.call("validate", plan, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("outside the allowed trust roots", err)

    def test_apply_worker_attachments_replaces_symlinks_and_junctions(self):
        repo = self.make_repo()
        ext_file = self.outside / "safe.txt"
        ext_file.write_text("safe content\n", encoding="utf-8")
        escape_dir = self.outside / "escape-target"
        escape_dir.mkdir()
        escape_file = escape_dir / "safe.txt"
        escape_file.write_text("original\n", encoding="utf-8")

        att_dir = repo / orchestrate.ATTACHMENTS_DIR
        created_link = False
        try:
            os.symlink(escape_dir, att_dir, target_is_directory=True)
            created_link = True
        except OSError:
            if os.name == "nt":
                res = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(att_dir), str(escape_dir)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
                )
                created_link = res.returncode == 0
        if not created_link:
            self.skipTest("cannot create directory symlink or junction in this environment")

        worker = {"task": "Do work.", "isolate": True, "provider": "custom", "attachments": [str(ext_file)]}
        orchestrate.apply_worker_attachments(worker, repo)
        self.assertFalse(orchestrate.linked_path(att_dir))
        self.assertTrue((att_dir / "safe.txt").is_file())
        self.assertEqual((att_dir / "safe.txt").read_text(encoding="utf-8"), "safe content\n")
        self.assertEqual(escape_file.read_text(encoding="utf-8"), "original\n")

    def test_argument_transport_prompt_limit_and_token_budget_with_attachments(self):
        repo = self.make_repo()
        big_inline = self.outside / "big_inline.txt"
        big_inline.write_text("x" * (orchestrate.ARGUMENT_PROMPT_LIMIT + 100), encoding="utf-8")

        arg_plan = self.write_plan("arg_limit", {
            "version": 1,
            "workers": [
                self.worker("w1", "read-only", ["claude"], "json", repo,
                            promptTransport="argument", attachments=[str(big_inline)]),
            ],
        })
        code, _, err = self.call("validate", arg_plan, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn(str(orchestrate.ARGUMENT_PROMPT_LIMIT), err)

        med_inline = self.outside / "med_inline.txt"
        med_inline.write_text("y" * 4000, encoding="utf-8")
        budget_plan = self.write_plan("token_budget", {
            "version": 1,
            "budget": {"maxEstimatedPromptTokens": 300},
            "workers": [
                self.worker("w1", "read-only", ["claude"], "json", repo, attachments=[str(med_inline)]),
            ],
        })
        code, _, err = self.call("validate", budget_plan, "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("maxEstimatedPromptTokens", err)

    def test_agy_non_isolated_copies_attachments_to_worker_dir_with_add_dir(self):
        repo = self.make_repo()
        ext_file = self.outside / "context.md"
        ext_file.write_text("agy external context\n", encoding="utf-8")
        worker_dir = self.root / "worker-agy"
        worker_dir.mkdir()

        worker = {
            "id": "a1",
            "provider": "agy",
            "mode": "read-only",
            "model": None,
            "effort": None,
            "resume": None,
            "isolate": False,
            "task": "Review the code.",
            "attachments": [str(ext_file)],
        }
        updated_task = orchestrate.apply_worker_attachments(worker, repo, worker_dir)
        copied = worker_dir / orchestrate.ATTACHMENTS_DIR / "context.md"
        self.assertTrue(copied.is_file())
        self.assertIn(str(copied), updated_task)
        self.assertNotIn("agy external context", updated_task)

        with mock.patch.object(orchestrate, "resolve_executable", return_value=sys.executable), \
             mock.patch.object(orchestrate, "launch_command", return_value=[sys.executable]), \
             mock.patch.object(orchestrate, "command_help", return_value="--add-dir --disable-slash-commands"):
            args, stdin_prompt, _, _ = orchestrate.build_invocation(
                {**worker, "task": updated_task}, repo, worker_dir, {}, threading.Lock(), 60
            )
        self.assertFalse(stdin_prompt)
        add_dir_indices = [i for i, a in enumerate(args) if a == "--add-dir"]
        add_dirs = [args[i + 1] for i in add_dir_indices]
        self.assertIn(str(worker_dir), add_dirs)


if __name__ == "__main__":
    unittest.main()
