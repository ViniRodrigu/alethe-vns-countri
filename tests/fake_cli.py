import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    mode = sys.argv[1]
    prompt = sys.stdin.read() if mode != "sleep" else ""
    if mode == "claude":
        print(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "## Outcome\nFound 14 callers of login() across src/api and src/ui.\n",
                    "session_id": "sess-claude-1",
                    "total_cost_usd": 0.0421,
                    "usage": {
                        "input_tokens": 1200,
                        "cache_creation_input_tokens": 3000,
                        "cache_read_input_tokens": 18000,
                        "output_tokens": 800,
                    },
                }
            )
        )
        return 0
    if mode == "denied":
        events = [
            {"type": "system", "subtype": "init", "session_id": "sess-denied"},
            {
                "type": "result",
                "subtype": "success",
                "is_error": False,
                "result": "Ran the tests.\nSTATUS: DONE\nSUMMARY: Fixed the parser and ran the tests.",
                "session_id": "sess-denied",
                "total_cost_usd": 0.01,
                "usage": {"input_tokens": 100, "output_tokens": 50},
                "modelUsage": {"claude-haiku-4-5": {"inputTokens": 100}},
                "permission_denials": [{"tool_name": "Bash", "tool_use_id": "t1"}],
            },
        ]
        for event in events:
            print(json.dumps(event))
        return 0
    if mode == "codex":
        result_path, edited = sys.argv[2], sys.argv[3]
        Path(edited).write_text("base\nrenamed helper\n", encoding="utf-8")
        Path(result_path).write_text("Renamed the helper in README.md.\n", encoding="utf-8")
        events = [
            {"type": "thread.started", "thread_id": "thread-codex-1"},
            {"type": "turn.completed", "usage": {"input_tokens": 52000, "cached_input_tokens": 40000, "output_tokens": 2100}},
        ]
        for event in events:
            print(json.dumps(event))
        return 0
    if mode == "write":
        Path(sys.argv[2]).write_text("hello\nworld\n", encoding="utf-8")
        print("Outcome: wrote the new file with two lines.")
        return 0
    if mode == "writes":
        for name in sys.argv[2:]:
            target = Path(name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("changed\n", encoding="utf-8")
        print("Edited the files.\nSTATUS: DONE\nSUMMARY: All done.")
        return 0
    if mode == "say":
        print(sys.argv[2])
        return 0
    if mode == "fail":
        print("boom: missing fixture", file=sys.stderr)
        return 1
    if mode == "ratelimit":
        print("Error: 429 Too Many Requests. Your usage limit resets at 5:00 PM.", file=sys.stderr)
        return 1
    if mode == "sleep":
        time.sleep(float(sys.argv[2]))
        print("Outcome: woke up.")
        return 0
    if mode == "env":
        names = ("ALETHE_ORCHESTRATE_WORKER", "CLAUDECODE")
        print(json.dumps({name: os.environ.get(name) for name in names}))
        return 0
    if mode == "argv":
        Path(sys.argv[2]).write_text(json.dumps(sys.argv[3:]), encoding="utf-8")
        print("Outcome: recorded the arguments.")
        return 0
    if mode == "resume-ok":
        print(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "STATUS: DONE\nSUMMARY: audited",
                    "session_id": "sess-resume-1",
                    "usage": {"input_tokens": 20, "output_tokens": 10},
                }
            )
        )
        return 0
    if mode == "child-write":
        target = Path(sys.argv[2])
        content = sys.argv[3] if len(sys.argv) > 3 else "child content\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        print(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": f"STATUS: DONE\nSUMMARY: wrote {target.as_posix()}",
                    "session_id": f"sess-child-{target.stem}",
                    "usage": {"input_tokens": 15, "output_tokens": 8},
                }
            )
        )
        return 0
    if mode in ("delegate-ok", "delegate-bad-scope", "delegate-twice", "delegate-blocked"):
        is_audit = "audit" in prompt.lower() and "subplan" not in prompt.lower()
        if mode == "delegate-ok" and is_audit:
            text = "STATUS: DONE\nSUMMARY: audited and consolidated"
        elif mode == "delegate-blocked" and is_audit:
            text = "STATUS: DONE\nSUMMARY: partial integration\nBLOCKED: p2: aceite falhou"
        elif mode == "delegate-twice" and is_audit:
            text = "STATUS: DELEGATE\nSUMMARY: requesting a second sub-wave"
        else:
            subplan_src = None
            extra_args = sys.argv[2:]
            for index, arg in enumerate(extra_args):
                if arg == "--subplan" and index + 1 < len(extra_args):
                    subplan_src = Path(extra_args[index + 1])
                    break
            if subplan_src is not None:
                subplan = json.loads(subplan_src.read_text(encoding="utf-8"))
            else:
                allowed = ["outside/evil.txt"] if mode == "delegate-bad-scope" else ["src/p1.txt"]
                subplan = {
                    "version": 1,
                    "strategy": "parallel",
                    "workers": [
                        {
                            "id": "p1",
                            "provider": "claude",
                            "mode": "write",
                            "isolate": True,
                            "allowedPaths": allowed,
                            "task": "Write child file.",
                        }
                    ],
                }
            subplan_path = Path(".alethe/subplan.json")
            subplan_path.parent.mkdir(parents=True, exist_ok=True)
            subplan_path.write_text(json.dumps(subplan), encoding="utf-8")
            text = "STATUS: DELEGATE\nSUMMARY: wrote subplan"
        payload = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": text,
            "usage": {"input_tokens": 30, "output_tokens": 15},
        }
        if "--no-session" not in sys.argv[2:]:
            payload["session_id"] = f"sess-{mode}"
        print(json.dumps(payload))
        return 0
    raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    raise SystemExit(main())
