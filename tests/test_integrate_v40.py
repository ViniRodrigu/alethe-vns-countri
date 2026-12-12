import json
import os
import stat
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_orchestrate import Fixtures, git, orchestrate  # noqa: E402


class IntegrateTest(Fixtures):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        os.chdir(self.repo)
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        self.worktree = self.root / "worker-checkout"
        git(self.repo, "worktree", "add", "--detach", str(self.worktree), self.base)
        self.run_dir = self.root / "run"
        self.worker_dir = self.run_dir / "workers" / "w1"
        self.worker_dir.mkdir(parents=True)
        self.write_json(self.run_dir / "state.json", {
            "startedAt": "2026-12-12T00:00:00Z", "workers": {"w1": {"worktree": str(self.worktree)}},
        })
        self.write_json(self.worker_dir / "outcome.json", {
            "worktree": str(self.worktree), "baseCommit": self.base,
        })
        self.write_json(self.run_dir / "plan.json", {
            "workers": [{"id": "w1", "allowedPaths": ["README.md", "src/**"]}],
        })

    @staticmethod
    def write_json(path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def integrate(self, *extra):
        return self.call("integrate", "w1", "--run", self.run_dir, *extra)

    def test_regenerates_patch_with_allowed_untracked_and_marks_used(self):
        (self.worktree / "README.md").write_text("updated\n", encoding="utf-8")
        (self.worktree / "src").mkdir()
        (self.worktree / "src" / "new file.bin").write_bytes(b"\x00\xff\x01")
        (self.worktree / "outside.txt").write_text("excluded", encoding="utf-8")
        attachment = self.worktree / ".alethe" / "attach" / "secret.txt"
        attachment.parent.mkdir(parents=True)
        attachment.write_text("context", encoding="utf-8")
        (self.worker_dir / "diff.patch").write_text("stale patch", encoding="utf-8")
        before = git(self.worktree, "status", "--porcelain")
        subdir = self.repo / "subdir"
        subdir.mkdir()
        os.chdir(subdir)
        code, _, err = self.integrate()
        self.assertEqual(code, 0, err)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "updated\n")
        self.assertEqual((self.repo / "src" / "new file.bin").read_bytes(), b"\x00\xff\x01")
        self.assertFalse((self.repo / "outside.txt").exists())
        self.assertFalse((self.repo / ".alethe" / "attach").exists())
        self.assertEqual(git(self.worktree, "status", "--porcelain"), before)
        self.assertEqual(json.loads((self.worker_dir / "mark.json").read_text(encoding="utf-8"))["mark"], "used")

    def test_check_does_not_change_target_or_mark(self):
        (self.worktree / "README.md").write_text("updated\n", encoding="utf-8")
        before = git(self.repo, "status", "--porcelain")
        code, out, err = self.integrate("--check")
        self.assertEqual(code, 0, err)
        self.assertIn("applies", out)
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "base\n")
        self.assertFalse((self.worker_dir / "mark.json").exists())

    def test_no_mark_and_committed_worker_changes_against_recorded_base(self):
        (self.worktree / "README.md").write_text("committed worker change\n", encoding="utf-8")
        git(self.worktree, "add", "README.md")
        git(self.worktree, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "worker")
        code, _, err = self.integrate("--no-mark")
        self.assertEqual(code, 0, err)
        self.assertIn("committed worker", (self.repo / "README.md").read_text(encoding="utf-8"))
        self.assertFalse((self.worker_dir / "mark.json").exists())

    def diverge(self):
        (self.worktree / "README.md").write_text("worker version\n", encoding="utf-8")
        (self.repo / "README.md").write_text("lead version\n", encoding="utf-8")
        git(self.repo, "add", "README.md")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "lead")

    def test_conflict_reports_file_and_never_marks_used(self):
        self.diverge()
        code, _, err = self.integrate()
        self.assertEqual(code, 1, err)
        self.assertIn("README.md", err)
        self.assertIn("README.md", git(self.repo, "diff", "--name-only", "--diff-filter=U"))
        self.assertFalse((self.worker_dir / "mark.json").exists())

    def test_conflict_check_leaves_checkout_and_index_unchanged(self):
        self.diverge()
        before = git(self.repo, "status", "--porcelain")
        code, _, err = self.integrate("--check")
        self.assertNotEqual(code, 0)
        self.assertIn("README.md", err)
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual((self.repo / "README.md").read_text(encoding="utf-8"), "lead version\n")

    def test_default_lookup_uses_fix_lookup(self):
        (self.worktree / "README.md").unlink()
        with mock.patch.object(orchestrate, "find_fix_run", wraps=orchestrate.find_fix_run) as lookup:
            with mock.patch.object(orchestrate, "current_folder", return_value=self.run_dir.parent), \
                    mock.patch.object(orchestrate, "wave_dirs", return_value=[self.run_dir]):
                code, _, err = self.call("integrate", "w1")
        self.assertEqual(code, 0, err)
        lookup.assert_called_once_with("w1", None)
        self.assertFalse((self.repo / "README.md").exists())

    def test_missing_worktree_is_actionable(self):
        self.write_json(self.worker_dir / "outcome.json", {"worktree": str(self.root / "missing")})
        code, _, err = self.integrate()
        self.assertEqual(code, 2)
        self.assertIn("worktree", err)
        self.assertFalse((self.worker_dir / "mark.json").exists())

    def test_attachment_paths_are_excluded_even_when_tracked_and_scope_is_broad(self):
        self.write_json(self.run_dir / "plan.json", {"workers": [{"id": "w1", "allowedPaths": ["**"]}]})
        for folder in (".alethe/attach", ".alethe-attachments"):
            attached = self.worktree / folder / "spec.md"
            attached.parent.mkdir(parents=True)
            attached.write_text("reference", encoding="utf-8")
            git(self.worktree, "add", "--", f"{folder}/spec.md")
        (self.worktree / "README.md").write_text("updated\n", encoding="utf-8")
        code, _, err = self.integrate()
        self.assertEqual(code, 0, err)
        self.assertFalse((self.repo / ".alethe" / "attach").exists())
        self.assertFalse((self.repo / ".alethe-attachments").exists())


class AttachAliasTest(Fixtures):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        os.chdir(self.repo)
        self.external = self.root / "external.txt"
        self.external.write_text("external context\n", encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, **extra):
        plan = self.repo / "plan.json"
        plan.write_text(json.dumps({"version": 1, "workers": [self.worker(
            "w1", "write", ["writes", "src/result.txt"], "text", self.repo,
            isolate=True, allowedPaths=["src/**"], **extra,
        )]}), encoding="utf-8")
        return plan

    def test_external_attach_copied_read_only_and_excluded_from_scope_and_diff(self):
        plan = self.plan(attach=[str(self.external)])
        code, _, err = self.call("validate", plan, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        worker = json.loads(plan.read_text(encoding="utf-8"))["workers"][0]
        worktree = orchestrate.prepare_worktree(worker, "attachment-test")
        before = orchestrate.checkout_snapshot(worktree)
        prompt = orchestrate.apply_worker_attachments(worker, worktree)
        copied = worktree / ".alethe" / "attach" / self.external.name
        self.assertEqual(copied.read_text(encoding="utf-8"), "external context\n")
        self.assertFalse(copied.stat().st_mode & stat.S_IWRITE)
        self.assertIn(".alethe/attach/external.txt", prompt)
        (worktree / "src").mkdir()
        (worktree / "src" / "result.txt").write_text("result", encoding="utf-8")
        self.assertEqual(orchestrate.path_guard_violations(
            {"allowed": ["src/**"], "forbidden": [], "frozen": []},
            before, orchestrate.checkout_snapshot(worktree)), [])
        worker_dir = self.root / "worker-result"
        worker_dir.mkdir()
        diff_path, error = orchestrate.capture_diff(worktree, worker_dir, True)
        self.assertIsNone(error)
        patch = diff_path.read_text(encoding="utf-8")
        self.assertNotIn(".alethe/attach", patch)
        self.assertIn("src/result.txt", patch)
        # Reusing the worktree must also replace a read-only copy on Windows.
        orchestrate.apply_worker_attachments(worker, worktree)

    def test_legacy_trust_check_stays_and_warning_suggests_attach(self):
        code, _, err = self.call("validate", self.plan(attachments=[str(self.external)]), "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("trust roots", err)
        plan = self.plan()
        raw = json.loads(plan.read_text(encoding="utf-8"))
        raw["workers"][0]["task"] = f"Read {self.external}"
        plan.write_text(json.dumps(raw), encoding="utf-8")
        code, out, err = self.call("validate", plan, "--policy", self.policy)
        self.assertEqual(code, 0, err)
        self.assertTrue(any("outside its checkout" in warning and "attach" in warning
                            for warning in json.loads(out)["warnings"]))

    def test_attach_limits_and_combined_duplicate_filenames(self):
        huge = self.root / "huge.bin"
        with huge.open("wb") as handle:
            handle.truncate(2 * 1024 * 1024 + 1)
        code, _, err = self.call("validate", self.plan(attach=[str(huge)]), "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("2 MB", err)
        code, _, err = self.call("validate", self.plan(attach=[str(self.external)] * 21), "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("at most 20", err)
        (self.repo / self.external.name).write_text("local", encoding="utf-8")
        code, _, err = self.call("validate", self.plan(
            attachments=[self.external.name], attach=[str(self.external)]), "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("duplicate attachment filename", err)

    def test_external_relative_attach_still_requires_trust_and_paths_are_ignored(self):
        code, _, err = self.call("validate", self.plan(attach=["../external.txt"]), "--policy", self.policy)
        self.assertEqual(code, 2)
        self.assertIn("trust roots", err)
        self.assertTrue(orchestrate.is_attachment_path("./.alethe/attach/spec.md"))
        self.assertFalse(orchestrate.is_attachment_path("src/.alethe/attach/spec.md"))
