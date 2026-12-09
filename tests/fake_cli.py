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
        positional = []
        input_tokens = 15
        output_tokens = 8
        total_cost = None
        sleep_s = 0.0
        extra_args = sys.argv[2:]
        i = 0
        while i < len(extra_args):
            arg = extra_args[i]
            if arg == "--tokens" and i + 1 < len(extra_args):
                input_tokens = int(extra_args[i + 1])
                output_tokens = 0
                i += 2
            elif arg == "--cost" and i + 1 < len(extra_args):
                total_cost = float(extra_args[i + 1])
                i += 2
            elif arg == "--sleep" and i + 1 < len(extra_args):
                sleep_s = float(extra_args[i + 1])
                i += 2
            else:
                positional.append(arg)
                i += 1
        if sleep_s > 0:
            time.sleep(sleep_s)
        target = Path(positional[0])
        content = positional[1] if len(positional) > 1 else "child content\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        payload = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": f"STATUS: DONE\nSUMMARY: wrote {target.as_posix()}",
            "session_id": f"sess-child-{target.stem}",
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
        if total_cost is not None:
            payload["total_cost_usd"] = total_cost
        print(json.dumps(payload))
        return 0
    if mode in ("delegate-ok", "delegate-bad-scope", "delegate-twice", "delegate-blocked", "delegate-bad-utf8", "delegate-direct-done"):
        extra_args = sys.argv[2:]
        input_tokens = 30
        output_tokens = 15
        total_cost = None
        subplan_src = None
        stop_on_retry = None
        i = 0
        while i < len(extra_args):
            arg = extra_args[i]
            if arg == "--subplan" and i + 1 < len(extra_args):
                subplan_src = Path(extra_args[i + 1])
                i += 2
            elif arg == "--tokens" and i + 1 < len(extra_args):
                input_tokens = int(extra_args[i + 1])
                output_tokens = 0
                i += 2
            elif arg == "--cost" and i + 1 < len(extra_args):
                total_cost = float(extra_args[i + 1])
                i += 2
            elif arg == "--stop-on-retry" and i + 1 < len(extra_args):
                stop_on_retry = Path(extra_args[i + 1])
                i += 2
            else:
                i += 1
        is_retry = "subplan" in prompt.lower() and "rejected" in prompt.lower()
        is_audit = "audit" in prompt.lower() and "subplan" not in prompt.lower()
        if is_retry and stop_on_retry is not None:
            stop_on_retry.write_text("stop\n", encoding="utf-8")
            time.sleep(1.5)
        if mode in ("delegate-ok", "delegate-bad-utf8") and is_audit:
            text = "STATUS: DONE\nSUMMARY: audited and consolidated"
        elif mode == "delegate-blocked" and is_audit:
            text = "STATUS: DONE\nSUMMARY: partial integration\nBLOCKED: p2: aceite falhou"
        elif mode == "delegate-twice" and is_audit:
            text = "STATUS: DELEGATE\nSUMMARY: requesting a second sub-wave"
        elif mode == "delegate-bad-utf8" and not is_retry:
            subplan_path = Path(".alethe/subplan.json")
            subplan_path.parent.mkdir(parents=True, exist_ok=True)
            subplan_path.write_bytes(b"\xff\xfe{invalid")
            text = "STATUS: DELEGATE\nSUMMARY: wrote subplan"
        elif mode == "delegate-direct-done":
            subplan_path = Path(".alethe/subplan.json")
            subplan_path.parent.mkdir(parents=True, exist_ok=True)
            subplan_path.write_text('{"version": 1, "strategy": "parallel", "workers": []}', encoding="utf-8")
            Path("src/direct.txt").parent.mkdir(parents=True, exist_ok=True)
            Path("src/direct.txt").write_text("direct edit\n", encoding="utf-8")
            text = "STATUS: DONE\nSUMMARY: coded directly"
        else:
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
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
        if total_cost is not None:
            payload["total_cost_usd"] = total_cost
        if "--no-session" not in extra_args:
            payload["session_id"] = f"sess-{mode}"
        print(json.dumps(payload))
        return 0
    raise SystemExit(f"unknown mode {mode}")


if __name__ == "__main__":
    raise SystemExit(main())
