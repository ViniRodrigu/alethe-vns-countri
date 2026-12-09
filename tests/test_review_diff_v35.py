import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

try:
    from tests.test_failover import Base, runner
except ImportError:
    from test_failover import Base, runner

FAKE = """
import json, sys
prompt, result = sys.argv[1], sys.argv[2]
open(prompt, "wb").write(sys.stdin.buffer.read())
text = "STATUS: DONE\\nSUMMARY: Reviewed."
open(result, "w").write(text)
print(json.dumps({"type": "result", "subtype": "success", "result": text, "session_id": "s",
                  "usage": {"input_tokens": 1, "output_tokens": 1}}))
"""


class ReviewDiffTest(Base):
    def setUp(self):
        super().setUp()
        self.set_policy()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.commit("old line\n")
        self.base = self.git("rev-parse", "HEAD").strip()
        self.commit("changed line\n")
        self.fake = self.root / "fake.py"
        self.fake.write_text(FAKE, encoding="utf-8")
        self.seen = self.root / "seen.txt"
        self.calls = []

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                               "-c", "commit.gpgsign=false", *args],
                              check=True, stdout=subprocess.PIPE).stdout.decode("utf-8")

    def commit(self, text):
        (self.repo / "code.txt").write_text(text, encoding="utf-8")
        self.git("add", "code.txt")
        self.git("commit", "-q", "-m", "change")

    def run_review(self, base):
        def invocation(worker, cwd, worker_dir, *args):
            self.calls.append(worker["id"])
            result = worker_dir / "result.md"
            return [sys.executable, str(self.fake), str(self.seen), str(result)], True, "jsonl", result

        path = self.plan("review", cwd=str(self.repo), reviewDiff={"base": base})
        with mock.patch.object(runner, "build_invocation", side_effect=invocation):
            code, _, err = self.call("run", path, "--run-dir", self.root / "run", "--policy", self.policy)
        folder = self.root / "run" / "workers" / "unit"
        outcome = json.loads((folder / "outcome.json").read_text(encoding="utf-8"))
        return code, err, folder, outcome

    def test_prompt_carries_the_diff(self):
        (self.repo / "code.txt").write_text("changed line\nuncommitted line\n", encoding="utf-8")
        code, err, folder, _ = self.run_review(self.base)
        self.assertEqual(code, 0, err)
        prompt = self.seen.read_text(encoding="utf-8")
        for expected in ("## Diff under review", f"Base: {self.base}.", "+changed line", "+uncommitted line",
                         "code.txt |"):
            self.assertIn(expected, prompt)
        self.assertNotIn("Diff truncated", prompt)
        self.assertIn("+changed line", (folder / "review.diff").read_text(encoding="utf-8"))
        self.assertIn("## Diff under review", (folder / "prompt.txt").read_text(encoding="utf-8"))

    def test_long_diff_is_truncated_in_the_prompt_only(self):
        with mock.patch.object(runner, "REVIEW_DIFF_MAX_CHARS", 20):
            code, err, folder, _ = self.run_review(self.base)
        self.assertEqual(code, 0, err)
        prompt = self.seen.read_text(encoding="utf-8")
        self.assertIn("Diff truncated at 20 characters; ask the lead for the rest by path.", prompt)
        self.assertIn("code.txt |", prompt)
        self.assertNotIn("+changed line", prompt)
        self.assertIn("+changed line", (folder / "review.diff").read_text(encoding="utf-8"))

    def test_argument_prompt_is_cut_to_fit_and_names_the_file(self):
        self.commit("x" * 5000 + "\n")
        folder = self.root / "argv"
        folder.mkdir()
        worker = {"provider": "agy", "task": "Review.", "reviewDiff": {"base": self.base, "paths": []}}
        with mock.patch.object(runner, "ARGUMENT_PROMPT_LIMIT", 1500):
            task = runner.review_diff_task(worker, self.repo, folder)
        self.assertLessEqual(runner.argument_length(task), 1500)
        self.assertIn(str(folder / "review.diff"), task)

    def test_fence_outgrows_backticks_in_the_diff(self):
        self.commit("`````\n")
        task = runner.review_diff_task(
            {"provider": "codex", "task": "Review.", "reviewDiff": {"base": self.base, "paths": []}},
            self.repo, self.root)
        self.assertIn("``````diff\n", task)

    def test_bad_base_fails_without_a_provider_call(self):
        code, _, _, outcome = self.run_review("no-such-ref")
        self.assertNotEqual(code, 0)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(outcome["failureKind"], "error")
        self.assertIn("no-such-ref", outcome["error"])
        self.assertEqual(self.calls, [])
        self.assertFalse(self.seen.exists())

    def validate(self, **worker):
        path = self.plan("invalid", cwd=str(self.repo), **worker)
        return runner.validate_plan(runner.read_json(path), path, runner.load_policy(self.policy),
                                    policy_path=self.policy)

    def test_validation(self):
        with self.assertRaisesRegex(runner.PlanError, "worker unit reviewDiff needs mode read-only"):
            self.validate(mode="write", reviewDiff={"base": "HEAD"})
        for value in ({"base": "--output=x"}, {"base": "a b"}, {"base": ""}, {}, "HEAD",
                      {"base": "HEAD", "paths": ["../up"]}, {"base": "HEAD", "paths": "code.txt"},
                      {"base": "HEAD", "extra": 1}):
            with self.subTest(value=value), self.assertRaises(runner.PlanError):
                self.validate(reviewDiff=value)
        self.assertEqual(self.validate(reviewDiff={"base": "HEAD"})["workers"][0]["reviewDiff"],
                         {"base": "HEAD", "paths": []})

    def test_agy_warning(self):
        def warned(task, **worker):
            plan = self.validate(provider="agy", task=task, **worker)
            return [line for line in runner.plan_warnings(plan) if "cannot run shell commands" in line]

        review = {"reviewDiff": {"base": "HEAD"}}
        self.assertIn("or set reviewDiff so the runner attaches the diff", warned("Run git diff HEAD.")[0])
        self.assertEqual(warned("Run git diff HEAD and check the result, then read git log.", **review), [])
        self.assertTrue(warned("Run git diff, then run npm test.", **review))


if __name__ == "__main__":
    unittest.main()
