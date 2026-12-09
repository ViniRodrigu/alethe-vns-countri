import re
from typing import Any, Dict, Mapping, Optional


MAX_DIFF_BYTES: int = 200_000
MAX_MESSAGE_CHARS: int = 4_000


def build_handoff(
    provider: str,
    reason: str,
    diff_text: Optional[str],
    status_text: str,
    last_message: Optional[str],
) -> Dict[str, Any]:
    touched = []
    seen = set()
    for line in status_text.splitlines():
        if len(line) <= 3:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[1]
        if path and path not in seen:
            seen.add(path)
            touched.append(path)

    diff_truncated = False
    diff = None
    if diff_text:
        if len(diff_text.encode("utf-8")) <= MAX_DIFF_BYTES:
            diff = diff_text
        else:
            diff_truncated = True

    return {
        "from": provider,
        "reason": reason,
        "touched": touched,
        "diff": diff,
        "diffTruncated": diff_truncated,
        "lastMessage": (last_message or "")[-MAX_MESSAGE_CHARS:],
    }


def continuation_brief(task: str, handoff: Mapping[str, Any]) -> str:
    parts = [
        task,
        "## Previous attempt ({from}: {reason})".format(
            **{"from": handoff["from"], "reason": handoff["reason"]}
        ),
        "Another AI started this unit and stopped at its usage limit. Its partial work is already in this checkout.",
        "Read `git status` and `git diff` first. Continue from where it stopped; keep what is already correct and do not redo it.",
        "Files it touched:",
    ]
    parts.extend("- {}".format(path) for path in handoff.get("touched", []))

    if handoff.get("diffTruncated"):
        parts.append("The previous diff is larger than 200 KB; read it with git diff.")
    elif handoff.get("diff") is not None:
        parts.append("```diff\n" + handoff["diff"] + "\n```")

    last_message = handoff.get("lastMessage", "")
    if last_message:
        parts.extend(("Last message from the previous attempt:", "```\n" + last_message + "\n```"))
    return "\n\n".join(parts)


def restart_brief(task: str, acceptance_tail: str) -> str:
    return "\n\n".join((
        task,
        "## Clean restart",
        "A continued attempt failed its acceptance check, so this checkout was reset to the unit's starting commit. Start the unit over from the task above. Acceptance output:",
        "```\n" + acceptance_tail + "\n```",
    ))


def fix_brief(task: str, command: str, tail: str) -> str:
    return "\n\n".join((
        task,
        "## Acceptance check failed",
        "Your previous changes are still in this checkout. The runner ran the acceptance command and it failed. Fix the cause shown below without weakening tests, checks or lint rules, and keep the scope of the original task.",
        f"`{command}`",
        "```\n" + (tail or "")[-MAX_MESSAGE_CHARS:] + "\n```",
    ))


def review_fix_brief(task: str, notes: str) -> str:
    body = (notes or "").strip("\r\n")
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", body))])
    fenced = f"{fence}\n{body}\n{fence}" if body else f"{fence}\n{fence}"
    return "\n\n".join((
        task.rstrip(),
        "## Review findings to fix",
        "Your previous changes are still in this checkout. Fix only what the findings below describe, keep the original scope, do not weaken tests or checks.",
        fenced,
    ))
