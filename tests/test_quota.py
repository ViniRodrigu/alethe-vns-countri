import importlib.util
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "quota.py"
spec = importlib.util.spec_from_file_location("quota", SCRIPT)
quota = importlib.util.module_from_spec(spec)
spec.loader.exec_module(quota)


def reading(used5=None, week=None, stale=False, missing=False, reset5=False, age=1.0):
    windows = {}
    if used5 is not None:
        windows["5h"] = {"usedPercent": 0 if reset5 else used5, "reset": reset5, "blocked": False}
    if week is not None:
        windows["week"] = {"usedPercent": week, "reset": False, "blocked": False}
    return {"windows": windows, "missing": missing or not windows, "stale": stale,
            "blocked": False, "ageMinutes": age}


class QuotaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.tmp = tmp
        self.addCleanup(shutil.rmtree, tmp)

    def test_headroom_uses_worst_main_window(self):
        self.assertEqual(quota.headroom(reading(10, 32), 80), 48)

    def test_headroom_negative_past_threshold(self):
        self.assertEqual(quota.headroom(reading(0, 86), 80), -6)

    def test_headroom_unknown_when_stale_missing_or_none(self):
        self.assertIsNone(quota.headroom(reading(10, 10, stale=True), 80))
        self.assertIsNone(quota.headroom(reading(missing=True), 80))
        self.assertIsNone(quota.headroom(None, 80))

    def test_headroom_reset_window_counts_zero(self):
        self.assertEqual(quota.headroom(reading(90, 20, reset5=True), 80), 60)

    def test_stale_providers_by_age_and_absence(self):
        readings = {"codex": reading(1, 1, age=20), "claude": reading(1, 1, age=3)}
        self.assertEqual(quota.stale_providers(readings, ["codex", "claude", "agy"]), ["codex", "agy"])

    def test_refresh_calls_only_stale_probes_and_reports(self):
        calls = []
        probes = {"codex": lambda: calls.append("codex"), "claude": lambda: calls.append("claude")}
        readings = {"codex": reading(1, 1, age=20), "claude": reading(1, 1, age=3)}
        result = quota.refresh_stale(readings, ["codex", "claude", "agy"], probes, Path(self.tmp))
        self.assertEqual(calls, ["codex"])
        self.assertEqual(result, {"codex": "refreshed", "agy": "no-probe"})

    def test_refresh_isolates_probe_errors(self):
        def boom():
            raise RuntimeError("timeout")

        result = quota.refresh_stale({}, ["claude", "codex"],
                                     {"claude": boom, "codex": lambda: None}, Path(self.tmp))
        self.assertEqual(result, {"claude": "error: timeout", "codex": "refreshed"})

    def test_refresh_skips_fresh_lock_and_breaks_old_lock(self):
        lock = Path(self.tmp) / "alethe-usage.claude.probe.lock"
        lock.write_text("x")
        self.assertEqual(quota.refresh_stale({}, ["claude"], {"claude": lambda: None}, Path(self.tmp)),
                         {"claude": "skipped-locked"})
        old = time.time() - 301
        os.utime(lock, (old, old))
        self.assertEqual(quota.refresh_stale({}, ["claude"], {"claude": lambda: None}, Path(self.tmp)),
                         {"claude": "refreshed"})
        self.assertFalse(lock.exists())


if __name__ == "__main__":
    unittest.main()
