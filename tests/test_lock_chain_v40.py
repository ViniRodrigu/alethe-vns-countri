import subprocess
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_failover import Base, SCRIPT, runner


class AcceptanceLockTest(Base):
    def test_validation(self):
        raw = {"command": sys.executable, "args": [], "lock": "shared test database"}
        self.assertEqual(runner.validate_acceptance(raw, "u1", "write")["lock"], raw["lock"])
        for value in (None, "", " ", 1, True):
            with self.assertRaises(runner.PlanError):
                runner.validate_acceptance({**raw, "lock": value}, "u1", "write")

    def test_cross_process_timeout_and_release(self):
        code = (
            "import importlib.util; "
            f"s=importlib.util.spec_from_file_location('worker', {str(SCRIPT)!r}); "
            "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
            "\nwith m.acceptance_lock({'lock': 'database'}, timeout=0.15): print('acquired')\n"
        )
        with runner.acceptance_lock({"lock": "database"}):
            result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Timed out waiting for acceptance lock 'database'", result.stderr)
            with runner.acceptance_lock({"lock": "other"}, timeout=0):
                pass
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("acquired", result.stdout)

    def test_prepare_and_acceptance_share_one_critical_section(self):
        entered = threading.Event()
        finished = threading.Event()
        order = []

        def wave():
            entered.set()
            with runner.acceptance_lock({"lock": "database"}, timeout=3):
                order.extend(["prepare2", "acceptance2"])
            finished.set()

        with runner.acceptance_lock({"lock": "database"}):
            thread = threading.Thread(target=wave)
            thread.start()
            self.assertTrue(entered.wait(2))
            order.append("prepare1")
            self.assertFalse(finished.wait(0.15))
            order.append("acceptance1")
        thread.join(4)
        self.assertEqual(order, ["prepare1", "acceptance1", "prepare2", "acceptance2"])

    def test_exception_releases_lock(self):
        with self.assertRaises(ValueError):
            with runner.acceptance_lock({"lock": "database"}):
                raise ValueError("prepare failed")
        with runner.acceptance_lock({"lock": "database"}, timeout=0):
            pass

    def test_recorded_acceptance_preserves_lock_for_fix(self):
        acceptance = runner.validate_acceptance({
            "command": sys.executable, "args": ["-c", "pass"], "lock": "database"}, "u1", "write")
        result = runner.run_acceptance(acceptance, self.root, self.root)
        self.assertTrue(result["passed"], result)
        inherited = runner.inherited_acceptance({"acceptance": result}, str(self.root))
        self.assertEqual(inherited["lock"], "database")


class FixChainTest(Base):
    def report(self):
        runs = []
        for index, worker_id in enumerate(("u1", "u1-fix", "u1-fix2")):
            path = self.root / f"wave-{index}"
            worker_dir = path / "workers" / worker_id
            worker_dir.mkdir(parents=True)
            runner.atomic_write_json(path / "state.json", {
                "version": 1, "status": "succeeded", "workers": {
                    worker_id: {"status": "succeeded", "provider": "codex"}}})
            runner.atomic_write_json(worker_dir / "outcome.json", {
                "status": "succeeded", "provider": "codex", "acceptance": {"passed": True},
                "metrics": {"usage": {"input_tokens": 10, "output_tokens": index}}})
            runs.append(path)
        return runner.build_report(runs)

    def test_all_formats_show_links_and_total(self):
        report = self.report()
        expected = "u1 → u1-fix → u1-fix2"
        for rendered in (runner.render_markdown(report), runner.render_brief(report)):
            self.assertIn(expected, rendered)
            self.assertIn("Chain total: 33 tokens", rendered)
            self.assertIn("u1-fix: succeeded, acceptance pass, 11 tokens", rendered)
        page = runner.write_report_page(report, self.root / "report.html").read_text(encoding="utf-8")
        self.assertIn(expected, page)
        self.assertIn("Chain total: 33 tokens", page)

    def test_archived_attempts_and_unknown_tokens(self):
        report = self.report()
        attempt = Path(report["runs"][0]["runDir"]) / "workers" / "u1.attempt-1-codex-fix"
        attempt.mkdir()
        runner.atomic_write_json(attempt / "outcome.json", {
            "status": "failed", "acceptance": {"passed": False},
            "metrics": {"usage": {"input_tokens": 7, "output_tokens": 0}}})
        lines = "\n".join(runner.fix_chain_lines(report))
        self.assertIn("u1.attempt-1-codex-fix: failed, acceptance fail, 7 tokens", lines)
        self.assertIn("Chain total: 40 tokens", lines)
        report["runs"][1]["workers"][0]["tokens"] = None
        self.assertIn("partial; unreported links", "\n".join(runner.fix_chain_lines(report)))


if __name__ == "__main__":
    unittest.main()
