import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_failover import Base, runner

FORMATTER_SENTENCE = (
    "Run formatters and linters only on the files you changed "
    "(for example with the tool's dirty/changed-files option), never on the whole repository."
)

WORKER = """
import json, sys
from pathlib import Path
sys.stdin.read()
order_file = Path(".setup-order.txt")
if order_file.exists():
    Path("observed_order.txt").write_text(order_file.read_text(encoding="utf-8"), encoding="utf-8")
Path("out.txt").write_text("done", encoding="utf-8")
Path(sys.argv[1]).write_text("STATUS: DONE\\nSUMMARY: Finished.", encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "result": "STATUS: DONE\\nSUMMARY: Finished."}))
"""


def python_step(code, timeout=None):
    step = {"command": sys.executable, "args": ["-c", code]}
    if timeout is not None:
        step["timeoutSeconds"] = timeout
    return step


def git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        check=True, capture_output=True,
    ).stdout.decode("utf-8").strip()


class WorktreeRecipeTest(Base):
    def setUp(self):
        super().setUp()
        os.environ.pop(runner.WORKER_ENV_FLAG, None)

    def make_repo(self):
        self.set_policy()
        repo = self.root / "repo"
        repo.mkdir()
        git(repo, "init", "-q")
        (repo / "tracked.txt").write_text("base", encoding="utf-8")
        git(repo, "add", "tracked.txt")
        git(repo, "commit", "--allow-empty", "-qm", "fixture")
        return repo

    def trust_recipe(self, repo, digest=None):
        recipe_file = (repo / ".alethe" / "worktree.json").resolve()
        if digest is None:
            digest = hashlib.sha256(recipe_file.read_bytes()).hexdigest()
        policy = json.loads(self.policy.read_text(encoding="utf-8"))
        policy.setdefault("trust", {})["worktreeRecipes"] = {str(recipe_file): digest}
        self.policy.write_text(json.dumps(policy), encoding="utf-8")
        return digest

    def run_plan(self, repo, run_dir=None, **worker):
        fake = self.root / "writer.py"
        fake.write_text(WORKER, encoding="utf-8")
        budget = worker.pop("budget", None)
        path = self.plan(
            "recipe-plan", mode="write", isolate=True, cwd=str(repo), task="Write out.txt.", **worker
        )
        if budget is not None:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["budget"] = budget
            path.write_text(json.dumps(data), encoding="utf-8")
        run_dir = run_dir or (self.root / "run")

        def invocation(w, cwd, worker_dir, *args):
            result = worker_dir / "result.md"
            return [sys.executable, str(fake), str(result)], True, "jsonl", result

        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", path, "--run-dir", run_dir, "--policy", self.policy)
        folder = run_dir / "workers" / "unit"
        return path, code, err, json.loads((folder / "outcome.json").read_text(encoding="utf-8")), folder

    def test_recipe_seeds_and_runs_setup_before_worker(self):
        repo = self.make_repo()
        (repo / "seed.txt").write_text("from-recipe", encoding="utf-8")
        (repo / "extra.txt").write_text("from-worker", encoding="utf-8")
        (repo / ".alethe").mkdir()
        recipe = {
            "seedPaths": ["seed.txt"],
            "setup": [
                python_step(
                    "from pathlib import Path; "
                    "assert Path('seed.txt').read_text(encoding='utf-8') == 'from-recipe'; "
                    "Path('.setup-order.txt').write_text('step1\\n', encoding='utf-8')"
                ),
                python_step(
                    "from pathlib import Path; "
                    "p = Path('.setup-order.txt'); "
                    "p.write_text(p.read_text(encoding='utf-8') + 'step2\\n', encoding='utf-8'); "
                    "print('setup ran')"
                ),
            ],
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        path = self.plan(
            "preview-plan", mode="write", isolate=True, cwd=str(repo),
            seedPaths=["seed.txt", "extra.txt"], allowedPaths=["out.txt", "observed_order.txt"],
            task="Write out.txt.",
        )
        for cmd in ("validate", "dry-run"):
            code, out, err = self.call(cmd, path, "--policy", self.policy)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertIn("worktree recipe .alethe/worktree.json: 1 seed paths, 2 setup commands", payload["warnings"])
            if cmd == "dry-run":
                setup_preview = payload["workers"][0]["worktreeSetup"]
                self.assertEqual(len(setup_preview), 2)
                self.assertTrue(all(item["trusted"] for item in setup_preview))
                self.assertIn("step1", " ".join(setup_preview[0]["args"]))

        _, code, err, outcome, folder = self.run_plan(
            repo, seedPaths=["seed.txt", "extra.txt"], allowedPaths=["out.txt", "observed_order.txt"]
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual([(s["exitCode"], s["timedOut"]) for s in outcome["worktreeSetup"]], [(0, False), (0, False)])
        worktree = Path(outcome["worktree"])
        self.assertEqual((worktree / "seed.txt").read_text(encoding="utf-8"), "from-recipe")
        self.assertEqual((worktree / "extra.txt").read_text(encoding="utf-8"), "from-worker")
        self.assertEqual((worktree / "observed_order.txt").read_text(encoding="utf-8"), "step1\nstep2\n")
        self.assertIn("setup ran", (folder / "worktree-setup.log").read_text(encoding="utf-8"))

    def test_setup_failure_recorded_and_worker_runs(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe = {
            "setup": [
                python_step("print('boom'); raise SystemExit(7)"),
                python_step("from pathlib import Path; Path('.setup-order.txt').write_text('after\\n', encoding='utf-8')"),
            ]
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        _, code, err, outcome, folder = self.run_plan(repo)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual([s["exitCode"] for s in outcome["worktreeSetup"]], [7, 0])
        self.assertIn("boom", (folder / "worktree-setup.log").read_text(encoding="utf-8"))
        self.assertEqual((Path(outcome["worktree"]) / "observed_order.txt").read_text(encoding="utf-8"), "after\n")

    def test_missing_recipe_is_noop(self):
        repo = self.make_repo()
        path, code, err, outcome, _ = self.run_plan(repo)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn("worktreeSetup", outcome)

        vcode, out, verr = self.call("validate", path, "--policy", self.policy)
        self.assertEqual(vcode, 0, verr)
        self.assertFalse(any("worktree recipe" in w for w in json.loads(out)["warnings"]))

    def test_invalid_recipe_raises_validation_error(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe_file = repo / ".alethe" / "worktree.json"
        path = self.plan("bad-recipe", mode="write", isolate=True, cwd=str(repo), task="Write.")

        bad_contents = [
            "{not valid json",
            json.dumps([1, 2]),
            json.dumps({"unknown": True}),
            json.dumps({"seedPaths": ["../escape"]}),
            json.dumps({"setup": [python_step("pass")] * 6}),
            json.dumps({"setup": [python_step("pass", timeout=0)]}),
        ]
        for content in bad_contents:
            recipe_file.write_text(content, encoding="utf-8")
            for cmd in ("validate", "dry-run"):
                with self.subTest(cmd=cmd, content=content):
                    code, _, err = self.call(cmd, path, "--policy", self.policy)
                    self.assertNotEqual(code, 0)
                    self.assertIn("worktree.json", err)

    def test_worktree_recipe_false_ignores_recipe(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe = {"setup": [python_step("from pathlib import Path; Path('.setup-order.txt').write_text('ran', encoding='utf-8')")]}
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")

        path, code, err, outcome, _ = self.run_plan(repo, worktreeRecipe=False)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn("worktreeSetup", outcome)
        self.assertFalse((Path(outcome["worktree"]) / ".setup-order.txt").exists())

        vcode, out, verr = self.call("validate", path, "--policy", self.policy)
        self.assertEqual(vcode, 0, verr)
        self.assertFalse(any("worktree recipe" in w for w in json.loads(out)["warnings"]))

    def test_formatter_sentence_for_allowed_paths_writers(self):
        repo = self.make_repo()
        _, code, err, _, folder = self.run_plan(repo, allowedPaths=["out.txt"])
        self.assertEqual(code, 0, err)
        self.assertIn(FORMATTER_SENTENCE, (folder / "prompt.txt").read_text(encoding="utf-8"))

        plain_plan = self.plan("plain-writer", mode="write", isolate=True, cwd=str(repo), task="Write.")
        plain_loaded = runner.validate_plan(runner.read_json(plain_plan), plain_plan, policy_path=self.policy)
        self.assertIn(FORMATTER_SENTENCE, plain_loaded["workers"][0]["task"])

        ro_plan = self.plan("ro-worker", mode="read-only", cwd=str(repo), task="Read.")
        ro_loaded = runner.validate_plan(runner.read_json(ro_plan), ro_plan, policy_path=self.policy)
        self.assertNotIn(FORMATTER_SENTENCE, ro_loaded["workers"][0]["task"])

    def test_untrusted_recipe_warns_and_skips_setup_but_seeds(self):
        repo = self.make_repo()
        (repo / "seed.txt").write_text("from-recipe", encoding="utf-8")
        (repo / ".alethe").mkdir()
        recipe = {
            "seedPaths": ["seed.txt"],
            "setup": [python_step("from pathlib import Path; Path('.setup-order.txt').write_text('ran', encoding='utf-8')")],
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")

        path = self.plan("untrusted-recipe", mode="write", isolate=True, cwd=str(repo), task="Write.")
        for cmd in ("validate", "dry-run"):
            code, out, err = self.call(cmd, path, "--policy", self.policy)
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertTrue(any("not trusted" in w or "untrusted" in w for w in payload["warnings"]), payload["warnings"])
            if cmd == "dry-run":
                setup_preview = payload["workers"][0]["worktreeSetup"]
                self.assertEqual(len(setup_preview), 1)
                self.assertFalse(setup_preview[0]["trusted"])

        _, code, err, outcome, _ = self.run_plan(repo)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn("worktreeSetup", outcome)
        worktree = Path(outcome["worktree"])
        self.assertEqual((worktree / "seed.txt").read_text(encoding="utf-8"), "from-recipe")
        self.assertFalse((worktree / ".setup-order.txt").exists())

        self.trust_recipe(repo, digest="0" * 64)
        vcode, vout, verr = self.call("validate", path, "--policy", self.policy)
        self.assertEqual(vcode, 0, verr)
        self.assertTrue(any("hash" in w.lower() for w in json.loads(vout)["warnings"]))

    def test_setup_uses_filtered_worker_environment(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe = {
            "setup": [
                python_step(
                    "import os; from pathlib import Path; "
                    "Path('.setup-env.txt').write_text(os.environ.get('ALETHE_TEST_SECRET', 'stripped'), encoding='utf-8')"
                )
            ]
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        with mock.patch.dict(os.environ, {"ALETHE_TEST_SECRET": "top-secret"}):
            _, code, err, outcome, _ = self.run_plan(repo)
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual((Path(outcome["worktree"]) / ".setup-env.txt").read_text(encoding="utf-8"), "stripped")

    def test_setup_changes_excluded_from_diff_and_path_guard(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe = {
            "setup": [
                python_step(
                    "from pathlib import Path; "
                    "Path('tracked.txt').write_text('from-setup', encoding='utf-8'); "
                    "Path('setup-created.txt').write_text('setup-only', encoding='utf-8')"
                )
            ]
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        _, code, err, outcome, _ = self.run_plan(repo, allowedPaths=["out.txt"])
        self.assertEqual(code, 0, err)
        self.assertEqual(outcome["status"], "succeeded")
        diff_text = Path(outcome["diffPath"]).read_text(encoding="utf-8")
        self.assertIn("out.txt", diff_text)
        self.assertNotIn("tracked.txt", diff_text)
        self.assertNotIn("setup-created.txt", diff_text)

    def test_setup_checks_stop_between_steps_and_registers_process(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        run_dir = self.root / "run-stop"
        stop_file = run_dir / runner.STOP_FILE
        recipe = {
            "setup": [
                python_step(
                    f"from pathlib import Path; p = Path({str(stop_file)!r}); "
                    "p.parent.mkdir(parents=True, exist_ok=True); p.write_text('stop', encoding='utf-8'); "
                    "Path('step1.txt').write_text('1', encoding='utf-8')"
                ),
                python_step("from pathlib import Path; Path('step2.txt').write_text('2', encoding='utf-8')"),
            ]
        }
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        added = []
        orig_add = runner.ProcessRegistry.add

        def track_add(self_reg, proc):
            added.append(proc.pid)
            return orig_add(self_reg, proc)

        with mock.patch.object(runner.ProcessRegistry, "add", track_add):
            _, code, err, outcome, _ = self.run_plan(repo, run_dir=run_dir)
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "skipped")
        self.assertEqual(outcome["failureKind"], "stopped")
        self.assertGreaterEqual(len(added), 1)
        worktree = Path(outcome["worktree"])
        self.assertTrue((worktree / "step1.txt").exists())
        self.assertFalse((worktree / "step2.txt").exists())

    def test_setup_bounded_by_remaining_wall_time(self):
        repo = self.make_repo()
        (repo / ".alethe").mkdir()
        recipe = {"setup": [python_step("import time; time.sleep(10)", timeout=30)]}
        (repo / ".alethe" / "worktree.json").write_text(json.dumps(recipe), encoding="utf-8")
        self.trust_recipe(repo)

        _, _, _, outcome, _ = self.run_plan(repo, budget={"maxWallSeconds": 2})
        self.assertEqual(len(outcome.get("worktreeSetup", [])), 1)
        self.assertTrue(outcome["worktreeSetup"][0]["timedOut"])


if __name__ == "__main__":
    unittest.main()
