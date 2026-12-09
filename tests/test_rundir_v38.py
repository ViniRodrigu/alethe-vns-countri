import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_failover import Base, runner


FAKE_CLI = """
import json, sys
from pathlib import Path

worker_id, result_path = sys.argv[1], sys.argv[2]
sys.stdin.read()
Path(result_path).write_text("STATUS: DONE\\nSUMMARY: Ok.", encoding="utf-8")
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": "STATUS: DONE\\nSUMMARY: Ok.",
    "session_id": f"s-{worker_id}",
    "usage": {"input_tokens": 5, "output_tokens": 3},
}))
"""


class RunDirFallbackTest(Base):
    def setUp(self):
        super().setUp()
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(runner.WORKER_ENV_FLAG, None)
        self.set_policy()
        self.fake = self.root / "fake_cli.py"
        self.fake.write_text(FAKE_CLI, encoding="utf-8")

    def _run_plan(self, plan_path: Path, *extra: str):
        def invocation(worker, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(self.fake), worker["id"], str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            return self.call("run", plan_path, "--policy", self.policy, *extra)

    def _write_plan(self, name: str, cwd: Path, title: str = "Test plan") -> Path:
        path = self.root / f"{name}.json"
        path.write_text(json.dumps({
            "version": 1,
            "title": title,
            "strategy": "economy",
            "workers": [{
                "id": "unit",
                "provider": "codex",
                "mode": "read-only",
                "cwd": str(cwd),
                "task": "Read the fixture.",
            }],
        }), encoding="utf-8")
        return path

    def test_no_current_reuses_matching_cwd_and_sets_current(self):
        code, out, err = self.call("new", "Older task")
        self.assertEqual(code, 0, err)
        older = Path(json.loads(out)["folder"])
        meta = json.loads((older / runner.ORCHESTRATION_FILE).read_text(encoding="utf-8"))
        self.assertEqual(Path(meta["cwd"]).resolve(), self.root.resolve())
        # Backdate older so newer always sorts first even within the same second.
        meta["createdAt"] = "2026-01-01T00:00:00+00:00"
        runner.atomic_write_json(older / runner.ORCHESTRATION_FILE, meta)

        code, out, err = self.call("new", "Recent task")
        self.assertEqual(code, 0, err)
        recent = Path(json.loads(out)["folder"])

        # Clear the current marker to simulate compaction/loss.
        pointer = runner.current_pointer_path()
        if pointer.exists():
            pointer.unlink()
        self.assertIsNone(runner.current_folder())

        plan_path = self._write_plan("match_cwd", self.root, title="Unrelated title")
        code, out, err = self._run_plan(plan_path)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        run_dir = Path(payload["runDir"])
        self.assertEqual(run_dir.parent.resolve(), recent.resolve())
        self.assertEqual(runner.current_folder().resolve(), recent.resolve())
        self.assertIn(str(recent), err)
        self.assertIn("use <folder>", err)

    def test_no_current_falls_back_to_title_when_cwd_missing_or_unmatched(self):
        legacy = runner.orchestrations_home() / "20260101-000000-legacy-task"
        legacy.mkdir(parents=True)
        runner.atomic_write_json(legacy / runner.ORCHESTRATION_FILE, {
            "version": 1,
            "title": "Legacy title",
            "playbook": None,
            "why": None,
            "lead": None,
            "createdAt": "2026-01-01T00:00:00+00:00",
        })
        self.assertIsNone(runner.current_folder())

        plan_path = self._write_plan("match_title", self.root, title="Legacy title")
        code, out, err = self._run_plan(plan_path)
        self.assertEqual(code, 0, err)
        run_dir = Path(json.loads(out)["runDir"])
        self.assertEqual(run_dir.parent.resolve(), legacy.resolve())
        self.assertEqual(runner.current_folder().resolve(), legacy.resolve())
        self.assertIn(str(legacy), err)

    def test_no_match_uses_temp_folder_and_prints_warning(self):
        other_dir = self.root / "other"
        other_dir.mkdir()
        previous = Path.cwd()
        os.chdir(other_dir)
        try:
            code, out, err = self.call("new", "Other project")
            self.assertEqual(code, 0, err)
        finally:
            os.chdir(previous)

        pointer = runner.current_pointer_path()
        if pointer.exists():
            pointer.unlink()
        self.assertIsNone(runner.current_folder())

        plan_path = self._write_plan("no_match", self.root, title="Completely different")
        code, out, err = self._run_plan(plan_path)
        self.assertEqual(code, 0, err)
        run_dir = Path(json.loads(out)["runDir"])
        self.assertEqual(run_dir.parent.resolve(), Path(tempfile.gettempdir()).resolve())
        self.assertTrue(run_dir.name.startswith("alethe-orchestrate-"))
        self.assertIn("report/status", err)
        self.assertIn("new", err)
        self.assertIn("use", err)

    def test_explicit_run_dir_unchanged(self):
        explicit = self.root / "explicit-run"
        plan_path = self._write_plan("explicit", self.root)
        code, out, err = self._run_plan(plan_path, "--run-dir", str(explicit))
        self.assertEqual(code, 0, err)
        run_dir = Path(json.loads(out)["runDir"])
        self.assertEqual(run_dir.resolve(), explicit.resolve())
        self.assertNotIn("reusing orchestration", err)
        self.assertNotIn("temp folder", err)

    def test_title_fallback_ignores_orchestration_with_different_cwd(self):
        project_a = self.root / "project_a"
        project_b = self.root / "project_b"
        project_a.mkdir()
        project_b.mkdir()
        previous = Path.cwd()
        os.chdir(project_a)
        try:
            code, out, err = self.call("new", "Review")
            self.assertEqual(code, 0, err)
        finally:
            os.chdir(previous)

        pointer = runner.current_pointer_path()
        if pointer.exists():
            pointer.unlink()
        self.assertIsNone(runner.current_folder())

        plan_path = self._write_plan("other_project_same_title", project_b, title="Review")
        code, out, err = self._run_plan(plan_path)
        self.assertEqual(code, 0, err)
        run_dir = Path(json.loads(out)["runDir"])
        self.assertEqual(run_dir.parent.resolve(), Path(tempfile.gettempdir()).resolve())
        self.assertTrue(run_dir.name.startswith("alethe-orchestrate-"))

    def test_cwd_match_accepts_subdirectory_and_shared_checkout_root(self):
        code, out, err = self.call("new", "Root task")
        self.assertEqual(code, 0, err)
        root_orch = Path(json.loads(out)["folder"])

        pointer = runner.current_pointer_path()
        if pointer.exists():
            pointer.unlink()

        subdir = self.root / "subdir"
        subdir.mkdir()
        sub_plan = self._write_plan("sub_plan", subdir, title="Unrelated")
        code, out, err = self._run_plan(sub_plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(Path(json.loads(out)["runDir"]).parent.resolve(), root_orch.resolve())

        # Shared git checkout root: orchestration created in pkg_a, plan runs in pkg_b.
        repo = self.root / "repo"
        pkg_a = repo / "pkg_a"
        pkg_b = repo / "pkg_b"
        pkg_a.mkdir(parents=True)
        pkg_b.mkdir(parents=True)
        previous = Path.cwd()
        os.chdir(pkg_a)
        try:
            code, out, err = self.call("new", "Pkg A task")
            self.assertEqual(code, 0, err)
            repo_orch = Path(json.loads(out)["folder"])
        finally:
            os.chdir(previous)

        if pointer.exists():
            pointer.unlink()

        pkg_b_plan = self._write_plan("pkg_b_plan", pkg_b, title="Another unrelated")

        def fake_checkout_root(path: Path):
            resolved = path.resolve()
            if runner.is_inside(resolved, repo):
                return repo.resolve()
            return None

        with mock.patch.object(runner, "checkout_root", side_effect=fake_checkout_root):
            code, out, err = self._run_plan(pkg_b_plan)
        self.assertEqual(code, 0, err)
        self.assertEqual(Path(json.loads(out)["runDir"]).parent.resolve(), repo_orch.resolve())

    def test_current_orchestration_receives_all_runs_and_list_never_marks_temp_current(self):
        tmp_dir = self.root / "tmp"
        tmp_dir.mkdir()
        with mock.patch.object(runner.tempfile, "gettempdir", return_value=str(tmp_dir)):
            code, out, err = self.call("new", "T")
            self.assertEqual(code, 0, err)
            orch = Path(json.loads(out)["folder"])
            # Simulate an orchestration created before cwd was recorded.
            meta_path = orch / runner.ORCHESTRATION_FILE
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta.pop("cwd", None)
            runner.atomic_write_json(meta_path, meta)

            for index in range(1, 3):
                plan_path = self._write_plan(f"plan_{index}", self.root, title="T")
                code, out, err = self._run_plan(plan_path)
                self.assertEqual(code, 0, err)
                run_dir = Path(json.loads(out)["runDir"])
                self.assertEqual(run_dir.parent.resolve(), orch.resolve())
                self.assertEqual(runner.current_orchestration().resolve(), orch.resolve())
                self.assertEqual(runner.current_folder().resolve(), orch.resolve())

            # Clear current pointer, then run again: should reuse orch and keep writing into it.
            pointer = runner.current_pointer_path()
            if pointer.exists():
                pointer.unlink()
            self.assertIsNone(runner.current_orchestration())

            plan_3 = self._write_plan("plan_3", self.root, title="T")
            code, out, err = self._run_plan(plan_3)
            self.assertEqual(code, 0, err)
            self.assertIn("reusing orchestration", err)
            self.assertEqual(Path(json.loads(out)["runDir"]).parent.resolve(), orch.resolve())
            self.assertEqual(runner.current_orchestration().resolve(), orch.resolve())

            plan_4 = self._write_plan("plan_4", self.root, title="T")
            code, out, err = self._run_plan(plan_4)
            self.assertEqual(code, 0, err)
            self.assertEqual(Path(json.loads(out)["runDir"]).parent.resolve(), orch.resolve())

            code, out, err = self.call("list", "--format", "json")
            self.assertEqual(code, 0, err)
            entries = json.loads(out)
            self.assertEqual(len(entries), 1)
            self.assertEqual(Path(entries[0]["folder"]).resolve(), orch.resolve())
            self.assertTrue(entries[0]["current"])
            self.assertEqual(entries[0]["waves"], 4)
            self.assertEqual(list(tmp_dir.glob("alethe-orchestrate-*")), [])

    def test_temp_fallback_never_becomes_current_and_is_not_matched(self):
        tmp_dir = self.root / "tmp"
        tmp_dir.mkdir()
        with mock.patch.object(runner.tempfile, "gettempdir", return_value=str(tmp_dir)):
            self.assertIsNone(runner.current_folder())
            plan_1 = self._write_plan("orphan_1", self.root, title="T")
            code, out, err = self._run_plan(plan_1)
            self.assertEqual(code, 0, err)
            temp_run = Path(json.loads(out)["runDir"])
            self.assertEqual(temp_run.parent.resolve(), tmp_dir.resolve())
            self.assertTrue(temp_run.name.startswith("alethe-orchestrate-"))
            self.assertIn("temp folder", err)
            self.assertIsNone(runner.current_folder())
            self.assertIsNone(runner.current_orchestration())

            code, out, err = self.call("list", "--format", "json")
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out), [])

            # Create legacy orchestration O (no cwd) titled T; clear current; matching must pick O.
            legacy = runner.orchestrations_home() / "20260101-000000-t"
            legacy.mkdir(parents=True)
            runner.atomic_write_json(legacy / runner.ORCHESTRATION_FILE, {
                "version": 1,
                "title": "T",
                "playbook": None,
                "why": None,
                "lead": None,
                "createdAt": "2026-01-01T00:00:00+00:00",
            })
            self.assertIsNone(runner.current_folder())

            plan_2 = self._write_plan("match_t", self.root, title="T")
            code, out, err = self._run_plan(plan_2)
            self.assertEqual(code, 0, err)
            self.assertEqual(Path(json.loads(out)["runDir"]).parent.resolve(), legacy.resolve())
            self.assertEqual(runner.current_orchestration().resolve(), legacy.resolve())


if __name__ == "__main__":
    unittest.main()
