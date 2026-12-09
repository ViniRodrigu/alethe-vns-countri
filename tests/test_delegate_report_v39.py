import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "skills" / "alethe" / "scripts" / "orchestrate.py"
spec = importlib.util.spec_from_file_location("delegate_report_orchestrate", SCRIPT)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_fake_delegate_run(
    run_dir: Path,
    *,
    submaster_tokens: int = 300_000,
    child_tokens: tuple = (400_000, 300_000, 200_000),
    mark: str | None = None,
) -> Path:
    _write_json(
        run_dir / "plan.json",
        {
            "version": 1,
            "strategy": "parallel",
            "workers": [
                {
                    "id": "u-big",
                    "provider": "claude",
                    "requestedProvider": "claude",
                    "model": "claude-opus-5-5-high",
                    "mode": "write",
                    "isolate": True,
                }
            ],
        },
    )
    _write_json(
        run_dir / "state.json",
        {
            "version": 1,
            "runId": "run00001",
            "status": "partial",
            "strategy": "parallel",
            "requestedStrategy": "parallel",
            "maxConcurrent": 1,
            "startedAt": "2026-12-09T10:00:00+00:00",
            "finishedAt": "2026-12-09T10:10:00+00:00",
            "budget": {"maxCalls": 12},
            "budgetUsage": {"calls": 4, "reportedTokens": submaster_tokens + sum(child_tokens)},
            "workers": {
                "u-big": {
                    "id": "u-big",
                    "provider": "claude",
                    "status": "partial",
                }
            },
        },
    )
    u_dir = run_dir / "workers" / "u-big"
    _write_json(
        u_dir / "outcome.json",
        {
            "id": "u-big",
            "provider": "claude",
            "status": "partial",
            "workerStatus": "DONE",
            "workerSummary": "2 of 3 parts done; p3-tests blocked.",
            "durationSeconds": 120.0,
            "acceptance": {"passed": True, "exitCode": 0},
            "metrics": {
                "usage": {"input_tokens": submaster_tokens, "output_tokens": 0},
                "totalCostUsd": 1.5,
            },
            "blockedParts": [{"id": "p3-tests", "reason": "aceite falhou"}],
            "delegate": {
                "subMasterMetrics": {
                    "usage": {"input_tokens": submaster_tokens, "output_tokens": 0},
                    "totalCostUsd": 1.5,
                },
                "childrenBudget": {"maxCalls": 11},
                "auditReserve": {"maxCalls": 1},
            },
        },
    )
    if mark is not None:
        _write_json(u_dir / "mark.json", {"worker": "u-big", "mark": mark, "why": "ok"})

    children_dir = u_dir / "children"
    children_specs = [
        ("p1-model", "agy", "gemini-4-hydrogen-medium", "succeeded", True, child_tokens[0], 0.4),
        ("p2-service", "codex", "gpt-5.5-medium", "succeeded", True, child_tokens[1], 0.3),
        ("p3-tests", "agy", "gemini-4-hydrogen-low", "failed", False, child_tokens[2], 0.2),
    ]
    _write_json(
        children_dir / "plan.json",
        {
            "version": 1,
            "strategy": "parallel",
            "workers": [
                {
                    "id": cid,
                    "provider": prov,
                    "requestedProvider": prov,
                    "model": model,
                    "mode": "write",
                    "isolate": True,
                }
                for cid, prov, model, _, _, _, _ in children_specs
            ],
        },
    )
    _write_json(
        children_dir / "state.json",
        {
            "version": 1,
            "runId": "sub00001",
            "status": "partial",
            "strategy": "parallel",
            "requestedStrategy": "parallel",
            "maxConcurrent": 2,
            "startedAt": "2026-12-09T10:01:00+00:00",
            "finishedAt": "2026-12-09T10:08:00+00:00",
            "budget": {"maxCalls": 11},
            "budgetUsage": {"calls": 3, "reportedTokens": sum(child_tokens)},
            "workers": {
                cid: {"id": cid, "provider": prov, "status": status}
                for cid, prov, _, status, _, _, _ in children_specs
            },
        },
    )
    for cid, prov, model, status, passed, tok, cost in children_specs:
        c_dir = children_dir / "workers" / cid
        _write_json(
            c_dir / "outcome.json",
            {
                "id": cid,
                "provider": prov,
                "status": status,
                "workerStatus": "DONE" if passed else "BLOCKED",
                "workerSummary": f"{cid} summary",
                "durationSeconds": 30.0,
                "acceptance": {"passed": passed, "exitCode": 0 if passed else 1},
                "metrics": {
                    "usage": {"input_tokens": tok, "output_tokens": 0},
                    "totalCostUsd": cost,
                },
            },
        )
    return run_dir


class DelegateReportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="delegate-report-v39-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env_patch = mock.patch.dict(os.environ, {"ALETHE_NO_REFRESH": "1"})
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop(runner.WORKER_ENV_FLAG, None)

    def test_brief_tree(self):
        run_dir = _make_fake_delegate_run(self.root / "run1")
        report = runner.build_report([run_dir])
        brief = runner.render_brief(report)
        lines = brief.splitlines()
        unit_lines = [ln for ln in lines if ln.startswith("u-big ")]
        self.assertEqual(len(unit_lines), 1, brief)
        self.assertIn("sub-mestre", unit_lines[0])
        self.assertIn("  \u251c p1-model", brief)
        self.assertIn("  \u251c p2-service", brief)
        self.assertIn("  \u2514 p3-tests", brief)

    def test_report_children_json(self):
        run_dir = _make_fake_delegate_run(self.root / "run1")
        report = runner.build_report([run_dir])
        children = report["runs"][0]["workers"][0]["children"]
        self.assertEqual(len(children), 3)
        for child in children:
            self.assertIn("provider", child)
            self.assertIn("model", child)
            self.assertIn("status", child)
            self.assertIn("acceptance", child)
            self.assertIsNotNone(child["acceptance"])

    def test_totals_include_children(self):
        run_dir = _make_fake_delegate_run(
            self.root / "run1",
            submaster_tokens=300_000,
            child_tokens=(400_000, 300_000, 200_000),
            mark="used",
        )
        report = runner.build_report([run_dir])
        self.assertEqual(report["totals"]["tokens"], 1_200_000)
        self.assertEqual(report["byProvider"]["claude"]["tokens"], 300_000)
        self.assertEqual(report["byProvider"]["agy"]["tokens"], 600_000)
        self.assertEqual(report["byProvider"]["codex"]["tokens"], 300_000)
        self.assertEqual(report["totals"]["value"]["used"]["tokens"], 1_200_000)

    def test_submaster_warning(self):
        run_dir = _make_fake_delegate_run(
            self.root / "run1",
            submaster_tokens=900_000,
            child_tokens=(200_000, 200_000, 100_000),
        )
        report = runner.build_report([run_dir])
        worker = report["runs"][0]["workers"][0]
        self.assertIn("sub-master spent more than its children", runner.concerns(worker))

    def test_audit_link(self):
        orch = self.root / "orch"
        orch.mkdir()
        _write_json(orch / "orchestration.json", {"version": 1, "title": "Audit test"})

        repo = self.root / "repo"
        repo.mkdir()
        policy_path = self.root / "policy.json"
        _write_json(
            policy_path,
            {"version": 1, "onboarded": True, "trust": {"cwdRoots": [str(self.root)]}},
        )
        validated = runner.validate_plan(
            {
                "version": 1,
                "strategy": "quality",
                "workers": [
                    {
                        "id": "u1-audit",
                        "provider": "claude",
                        "mode": "read-only",
                        "cwd": str(repo),
                        "auditOf": "u1",
                        "task": "Audit u1.",
                    }
                ],
            },
            self.root / "audit_plan.json",
            runner.load_policy(policy_path),
            policy_path=policy_path,
        )
        self.assertEqual(validated["workers"][0]["auditOf"], "u1")

        run1 = orch / "01-exec"
        _write_json(
            run1 / "plan.json",
            {
                "version": 1,
                "strategy": "parallel",
                "workers": [{"id": "u1", "provider": "codex", "mode": "write"}],
            },
        )
        _write_json(
            run1 / "state.json",
            {
                "version": 1,
                "runId": "r1",
                "status": "done",
                "strategy": "parallel",
                "requestedStrategy": "parallel",
                "maxConcurrent": 1,
                "startedAt": "2026-12-09T10:00:00+00:00",
                "finishedAt": "2026-12-09T10:05:00+00:00",
                "budget": {},
                "budgetUsage": {"calls": 1},
                "workers": {"u1": {"id": "u1", "provider": "codex", "status": "succeeded"}},
            },
        )
        _write_json(
            run1 / "workers" / "u1" / "outcome.json",
            {"id": "u1", "provider": "codex", "status": "succeeded", "workerStatus": "DONE"},
        )

        run2 = orch / "02-audit"
        _write_json(
            run2 / "plan.json",
            {
                "version": 1,
                "strategy": "quality",
                "workers": [
                    {"id": "u1-audit", "provider": "claude", "mode": "read-only", "auditOf": "u1"}
                ],
            },
        )
        _write_json(
            run2 / "state.json",
            {
                "version": 1,
                "runId": "r2",
                "status": "done",
                "strategy": "quality",
                "requestedStrategy": "quality",
                "maxConcurrent": 1,
                "startedAt": "2026-12-09T10:06:00+00:00",
                "finishedAt": "2026-12-09T10:09:00+00:00",
                "budget": {},
                "budgetUsage": {"calls": 1},
                "workers": {"u1-audit": {"id": "u1-audit", "provider": "claude", "status": "succeeded"}},
            },
        )
        _write_json(
            run2 / "workers" / "u1-audit" / "outcome.json",
            {"id": "u1-audit", "provider": "claude", "status": "succeeded", "workerStatus": "DONE"},
        )

        report = runner.build_report([run1, run2], orch)
        u1 = report["runs"][0]["workers"][0]
        auditor = report["runs"][1]["workers"][0]
        self.assertEqual(u1["auditedBy"], "02-audit/u1-audit")
        self.assertEqual(auditor["executedBy"], "01-exec/u1")
        brief = runner.render_brief(report)
        self.assertIn("auditado por u1-audit", brief)

    def test_fallback_children_render_markdown(self):
        import shutil

        run_dir = _make_fake_delegate_run(self.root / "run-fallback")
        u_dir = run_dir / "workers" / "u-big"
        shutil.rmtree(u_dir / "children")
        outcome_path = u_dir / "outcome.json"
        outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        outcome["children"] = [
            {
                "id": "p1-model",
                "provider": "agy",
                "model": "gemini-4-hydrogen-medium",
                "status": "succeeded",
                "acceptance": "passed",
                "files": ["src/a.py"],
                "conflict": None,
                "summary": "p1 summary",
            },
            {
                "id": "p2-service",
                "provider": "codex",
                "model": None,
                "status": "failed",
                "acceptance": "failed",
                "files": [],
                "conflict": "patch failed",
                "summary": "p2 summary",
            },
        ]
        _write_json(outcome_path, outcome)
        report = runner.build_report([run_dir])
        markdown = runner.render_markdown(report)
        self.assertIn("`p1-model`", markdown)
        self.assertIn("gemini-4-hydrogen-medium", markdown)
        self.assertIn("`p2-service`", markdown)
        self.assertIn("default model", markdown)
        brief = runner.render_brief(report)
        self.assertIn("p1-model", brief)
        self.assertIn("p2-service", brief)


if __name__ == "__main__":
    unittest.main()
