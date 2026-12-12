#!/usr/bin/env python3
"""Run bounded CLI-agent batches without a shell or third-party packages."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import datetime as dt
import functools
import hashlib
import html
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import handoff
import quota
import routing
import freellmapi


PLAN_VERSION = 1
STATE_VERSION = 1
POLICY_VERSION = 1
MAX_WORKERS = 16
DEFAULT_TIMEOUT_SECONDS = 1200
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
NOTE_LIMITS = {"title": 120, "why": 500, "workerWhy": 300, "note": 300}
WORKTREE_EXCLUDE = "/.alethe/worktrees/"
ATTACHMENTS_DIR = ".alethe-attachments"
ATTACHMENTS_EXCLUDE = "/.alethe-attachments/"
ATTACH_DIR = ".alethe/attach"
MAX_ATTACHMENTS = 20
MAX_ATTACHMENT_BYTES = 2 * 1024 * 1024
MAX_INLINE_ATTACHMENT_BYTES = 200 * 1024
EXCLUDE_LOCK = threading.Lock()
RAN_STATUSES = ("succeeded", "unverified", "partial", "failed", "timed_out", "stopped")
ORCHESTRATION_FILE = "orchestration.json"
JOURNAL_FILE = "journal.jsonl"
CURRENT_FILE = "current.json"
STOP_FILE = "stop"
NOTE_KINDS = {"change": "Changed", "skip": "Skipped", "add": "Added", "switch": "Switched", "lead": "Lead did"}
MODES_FILE = "modes.json"
MODE_IDLE_SECONDS = 12 * 3600
MODE_REFRESH_SECONDS = 600
MODE_EVERYWHERE_DAYS = 30
MAX_MODE_RULES = 8
MODE_GOALS = {
    "passive": "watch the session's own spend and quota, and hand bounded units to cheaper workers, Codex first while its subscription has room, without a playbook",
    "save": "spend as little as possible: keep small work with the lead and send bounded units to the cheapest capable tier",
    "balanced": "delegate only when the playbook says it pays, on the tier each unit needs",
    "max": "get the most out of the available agents: parallel waves, strong reviewers and best-of-n on hard calls",
    "freestyle": "watch over cost and quota and suggest cheaper routes, without orchestrating",
}
# What the PreToolUse hook does when the lead starts an implementation Agent subagent while Claude,
# which pays for every subagent, is past quota.criticalThreshold.
AGENT_GUARD_MODES = ("ask", "deny", "warn", "off")
LEAD_EDIT_GUARD_MODES = ("off", "warn", "ask", "deny")
AGENT_TOOLS = ("Agent", "Task")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
NON_CODE_EXTENSIONS = frozenset({".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml", ".csv", ".log"})
NON_CODE_SEGMENTS = frozenset({".claude", ".alethe", "scratchpad", "docs"})
LEAD_CONTEXT_SCAN_BYTES = 512 * 1024
DEFAULT_LEAD_CONTEXT_WARN_TOKENS = 150000
LEAD_EDIT_TRIVIAL_MAX_LINES = 3
IMPLEMENTATION_AGENT = re.compile(
    r"implement|coder|develop|engineer|fix|build|refactor|migrat|writer|edit|general-purpose|test-runner|spec-review",
    re.IGNORECASE,
)
PASSIVE_DEFAULTS = {"checkEveryMinutes": 15, "spendStepUsd": 5, "prefer": ["codex", "claude", "agy"], "askAboveWorkers": 2}
MODE_FREESTYLE = (
    "Work as usual, with no playbook, plan or waves. Check quota before long or heavy steps. When a "
    "cheaper or better route exists, say so in one line, at most once per reply and not again after the user "
    "declines it: name the model or worker, why, and what it saves, such as 'This rename is mechanical, so I'll "
    "hand it to a Sonnet worker to keep it cheap.' Take a cheaper route that keeps the quality the step needs "
    "and tell the user in that line; ask before anything that costs more, starts several workers, or passes "
    "the quota stop line. Your own model is the user's to change, so suggest '/model <name>' for it."
)
MODE_CAREFUL = (
    "read before writing, give every writer its own worktree, review every diff before integrating it, "
    "and ask before anything hard to undo"
)
UNSAFE_FLAGS = {
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-skip-permissions",
    "--auto",
    "--trust-all-tools",
    "--allow-all-tools",
    "--yolo",
    "--trust-all",
    "-y",
}
BATCH_SUFFIXES = (".cmd", ".bat")
BATCH_UNSAFE = re.compile(r'["&|<>^%!\r\n]')
PROVIDER_ALIASES = {"antigravity": "agy"}
BUILTIN_PROVIDERS = ("codex", "claude", "agy", "kimi")
FREELLM_ROLES = {"chore", "scout", "executor"}
FREELLM_MAX_PATHS = 3
FREELLM_MAX_BRIEF_TOKENS = 6000
FREELLM_KEY_HINT = "[Environment]::SetEnvironmentVariable('FREELLMAPI_API_KEY','<paste>','User')"
FREELLM_DIFF_INSTRUCTION = (
    "For each file you change or create, return its complete new contents in its own block "
    "that starts with a line ```file:<path> (the path exactly as listed) and ends with a line ```. "
    "Change only the listed paths. No explanations outside the blocks."
)
FINALIZE_PROMPT = (
    "Your turn ended without the final handoff. Do not change files. "
    "Reply only with the handoff: STATUS: <DONE|BLOCKED|...> and SUMMARY: listing each change or finding, as the brief asked."
)
PROVIDER_CAPABILITIES: Dict[str, Dict[str, bool]] = {
    "codex": {
        "structuredOutput": True,
        "readOnly": True,
        "write": True,
        "resume": True,
        "tokenUsage": True,
    },
    "claude": {
        "structuredOutput": True,
        "readOnly": True,
        "write": True,
        "resume": True,
        "tokenUsage": True,
    },
    "agy": {
        "structuredOutput": True,
        "readOnly": True,
        "write": True,
        "resume": True,
        "tokenUsage": True,
    },
    "kimi": {
        "structuredOutput": True,
        "readOnly": False,
        "write": True,
        "resume": True,
        "tokenUsage": False,
    },
    "custom": {
        "structuredOutput": False,
        "readOnly": False,
        "write": True,
        "resume": False,
        "tokenUsage": False,
    },
}
STRATEGY_ALIASES = {"performance": "parallel"}
DELEGATE_STRATEGY = "delegate"
SUBPLAN_FILE = ".alethe/subplan.json"
AUDIT_RESERVE_FRACTION = 0.15
STRATEGIES: Dict[str, Dict[str, Any]] = {
    "auto": {
        "maxWorkers": MAX_WORKERS,
        "maxConcurrent": 4,
        "description": "Choose the smallest strategy supported by the plan.",
    },
    "economy": {
        "maxWorkers": 1,
        "maxConcurrent": 1,
        "description": "Minimize agent usage with one concise worker and no speculative fan-out.",
    },
    "balanced": {
        "maxWorkers": 4,
        "maxConcurrent": 2,
        "description": "Use a small general-purpose batch for independent work.",
    },
    "quality": {
        "maxWorkers": 1,
        "maxConcurrent": 1,
        "description": "Run writer, reviewer, and repair work as separate sequential waves.",
    },
    "research": {
        "maxWorkers": 8,
        "maxConcurrent": 4,
        "description": "Compare independent read-only investigations with compact evidence.",
    },
    "parallel": {
        "maxWorkers": 8,
        "maxConcurrent": 4,
        "description": "Implement disjoint units concurrently; every writer uses a worktree.",
    },
    "rescue": {
        "maxWorkers": 1,
        "maxConcurrent": 1,
        "description": "Resume one interrupted or failed provider session without restarting the work.",
    },
}
DEFAULT_POLICY: Dict[str, Any] = {
    # leadProvider is optional; absence enables environment-based detection.
    "version": POLICY_VERSION,
    "onboarded": False,
    "backend": "auto",
    "defaultStrategy": "auto",
    "providerSwitch": "ask",
    "agentGuard": "ask",
    "spareLead": False,
    "leadContextWarnTokens": DEFAULT_LEAD_CONTEXT_WARN_TOKENS,
    "leadEditGuard": "off",
    "providerOrder": list(BUILTIN_PROVIDERS),
    "conserveProviders": [],
    "maxWorkers": MAX_WORKERS,
    "maxConcurrent": 4,
    "budget": {},
    "modelTiers": {},
    "trust": {"allowUnsafe": False, "cwdRoots": [], "workerEnv": []},
}
BUDGET_FIELDS = (
    "maxCalls",
    "maxWallSeconds",
    "maxEstimatedPromptTokens",
    "maxReportedCostUsd",
    "maxReportedTokens",
)
ORCHESTRATION_BUDGET_FIELDS = ("maxCalls", "maxReportedCostUsd", "maxReportedTokens")
ORCHESTRATION_BUDGET_FILE = "budget.json"
MAX_BUDGET_CALLS = 64
MODEL_TIERS = ("cheap", "standard", "strong")
STRONG_ROLES = {"reviewer", "fixer"}
MODEL_TIER_KEYS = ("cheap", "strong")
COST_REPORTING_PROVIDERS = ("claude",)
PINNED_HINT_POINTS = 20
ARGUMENT_PROMPT_LIMIT = 30000 if os.name == "nt" else 100000
WORKER_ENV_FLAG = "ALETHE_ORCHESTRATE_WORKER"
GIT_TIMEOUT_SECONDS = 300
ATOMIC_REPLACE_ATTEMPTS = 5
ATOMIC_REPLACE_BACKOFF_SECONDS = 0.025
DEFAULT_WAIT_SECONDS = 100
MAX_WAIT_SECONDS = 540
RUNNER_STDOUT_FILE = "runner.stdout.log"
FIX_REQUEST_FILE = "fix-request.json"
RUNNER_STDERR_FILE = "runner.stderr.log"
UNSAFE_SEED_CHARACTERS = "*?[:"
WINDOWS_CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
WINDOWS_ACCESS_DENIED = 5
PROCESS_STOP_TIMEOUT_SECONDS = 30
STILL_ACTIVE = 259
POLL_SECONDS = 1.0
STATE_REFRESH_SECONDS = 5.0
FINGERPRINT_MAX_BYTES = 20 * 1024 * 1024
SNAPSHOT_LIMIT = 5000
MAX_LISTED_PATHS = 50
NESTED_AGENT_FEATURES = ("multi_agent", "multi_agent_v2")
CLAUDE_AGENT_TOOLS = "Agent,Workflow"
CLAUDE_EDIT_TOOLS = "Edit,Write,MultiEdit,NotebookEdit"
QUOTA_REFUSAL_EXIT = 3
RUN_EXIT_HELP = (
    "exit codes: 0 every worker succeeded; 1 a worker failed or was skipped; "
    "2 the plan or command was refused; 3 refused for quota (quota.stopAt) and no worker ran"
)
WORKER_STATUSES = ("DONE", "DONE_WITH_CONCERNS", "BLOCKED", "NEEDS_CONTEXT", "DELEGATE")
VERDICTS = ("PASS", "FAIL", "NOT_PROVEN")
MARKS = ("used", "partial", "discarded")
SHORT_TASK_CHARS = 400
HANDOFF_LINE = re.compile(
    r"^[\s>*_`#-]*(STATUS|SUMMARY|VERDICT)[*_`]*\s*:[*_`\s]*(.+?)[*_`\s]*$", re.MULTILINE | re.IGNORECASE
)
BLOCKED_PART_LINE = re.compile(
    r"^[\s>*_`#-]*BLOCKED[*_`]*\s*:[*_`\s]*([^:\n]+?)\s*:\s*(.+?)[*_`\s]*$", re.MULTILINE | re.IGNORECASE
)
FAILURE_HINTS = {
    "permission_denied": "a required tool was denied; give the worker a readable diff or choose a provider/mode that supports the needed tool",
    "incomplete": "the worker stopped after a denied action without a handoff; rerun with read/search-only instructions",
    "account_verification": "open Antigravity and verify the account; retrying will not help until then",
    "rate_limited": "the provider hit a usage limit; ask the user whether to wait for the reset or move the unit to another provider",
    "quota_low": "its provider reached quota.stopAt before it started; ask the user whether to wait, move it or confirm --allow-low-quota",
    "auth_required": "log in to the CLI or check its subscription, then run the unit again",
    "not_installed": "install the CLI or pick another provider",
    "stalled": "it went quiet for too long; resume its session or narrow the task",
    "timed_out": "it ran out of time; resume its session or narrow the task",
    "stopped": "it was stopped on request; resume its session or drop the unit",
    "budget": "a budget stopped it; raise the budget or drop the unit",
    "budget_exceeded": "its own cost cap stopped it; raise maxReportedCostUsd or narrow the task",
    "invalid_output": "its output did not parse; check stderr.log and the CLI version",
    "model_unavailable": "the provider rejected that model; refresh the model list or move the unit to another provider",
    "acceptance_failed": "the acceptance check failed; retry once with acceptance.tail pasted into the brief, then move the unit to a stronger provider",
    "red_only": "the worker stopped at TDD red; implement production code so the new tests pass without weakening them",
    "scope_violation": "it changed files outside allowedPaths, a forbidden path or a junk name; discard the worktree and narrow the brief",
    "environment": "a tool it needs is missing or blocked where it runs; fix the environment or route only this unit elsewhere, and keep the other units on alethe instead of moving everything to the lead",
    "read_only_violation": "the checkout changed while read-only; evidence was saved and only isolated worktree changes were reverted",
    "subplan_rejected": "the sub-master's subplan was rejected twice; narrow or clarify the brief and allowedPaths",
}
# Paths an operator worker with allowedPaths may never change unless the plan names them literally.
DEFAULT_FORBIDDEN_PATHS = (
    ".env", ".env.*", "phpunit.xml", "phpunit.xml.dist", "phpunit.dist.xml", "tests/TestCase.php",
    "composer.json", "composer.lock", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "bun.lockb", "*.lock", "pyproject.toml", "poetry.lock", "uv.lock", ".gitignore", ".gitattributes",
)
# Existing files under these paths are frozen; new files are allowed.
DEFAULT_FROZEN_PATHS = ("database/migrations/**", "migrations/**")
ACCEPTANCE_TAIL_CHARS = 4000
DEFAULT_ACCEPTANCE_TIMEOUT = 600
DEFAULT_PREPARE_TIMEOUT = 300
MAX_PREPARE_COMMANDS = 3
MAX_WORKTREE_SETUP_COMMANDS = 5
WORKTREE_RECIPE_FILE = ".alethe/worktree.json"
# A tool the unit needs is missing or unreachable where the worker runs (often a provider sandbox).
ENVIRONMENT_PROBLEM = re.compile(
    r"is not recognized as an internal or external command|n[aã]o [eé] reconhecido como um comando"
    r"|command not found|: not found\b|\bAccess is denied\b|\bAcesso negado\b|exit(?:ed)? (?:code |status |with status )?9009\b"
    r"|CreateProcess\w* failed|cannot find the (?:file|path) specified",
    re.IGNORECASE,
)
PROVIDER_LIMITS_FILE = "provider-limits.json"
AGY_COMMAND_REQUEST = re.compile(
    r"\b(?:run|execute|rode|rodar|execut[ae]r?)\b[^.\n]{0,60}\b(?:tests?|testes?|commands?|comandos?|scripts?|checks?|lint)\b"
    r"|\b(?:php artisan|composer|npm|pnpm|yarn|pytest|phpunit|pest|vendor/bin/|cargo|go test|git diff|git log)\b",
    re.IGNORECASE,
)
# git diff/log requests that a worker with reviewDiff no longer needs a shell for.
REVIEW_DIFF_REQUEST = re.compile(
    r"(?:\b(?:run|execute|rode|rodar|execut[ae]r?)\s+(?:(?:the|o)\s+)?(?:(?:command|comando)\s+)?)?"
    r"`?\bgit (?:diff|log)\b(?:\s+(?:command|comando)\b)?",
    re.IGNORECASE,
)
REVIEW_DIFF_MAX_CHARS = 150000
PROVIDER_LIMIT_DAYS = 7
ERROR_LINE = re.compile(r"\berror\b|\bfailed\b|denied|forbidden|exception|\b4\d\d\b|\b5\d\d\b", re.IGNORECASE)
FAILURE_PATTERNS = (
    ("timed_out", re.compile(r"\bFreeLLMAPI request timed out\b")),
    ("invalid_output", re.compile(r"\bFreeLLMAPI returned an invalid, incomplete or oversized proposal\b")),
    ("environment", ENVIRONMENT_PROBLEM),
    ("account_verification", re.compile(r"verify your account", re.I)),
    ("permission_denied", re.compile(r"permission denied|denied actions?", re.IGNORECASE)),
    (
        "model_unavailable",
        re.compile(
            # Provider CLI wording only: an app error such as "model User not found" must not match.
            r"invalid model selection|not recognized as a known model|\bunknown model\b|model_not_found"
            r"|the model [`'\"]?[\w.:/-]+[`'\"]? does not exist",
            re.IGNORECASE,
        ),
    ),
    ("rate_limited", re.compile(r"\b429\b|rate.?limit|usage limit|quota|too many requests|hit your (?:\w+ )?limit", re.I)),
    (
        "auth_required",
        re.compile(
            r"\b40[13]\b|auth_error|unauthori[sz]ed|forbidden|not logged in|please log ?in|login required"
            r"|invalid api key|subscription does not have access",
            re.I,
        ),
    ),
    ("budget_exceeded", re.compile(r"max.?budget|budget exceeded", re.I)),
)
WORKER_CONTRACT = """

Runtime contract:
- Work only on this assigned unit and only inside the stated scope.
- Do not delegate, spawn subagents, or launch another agent CLI.
- Do not commit, push, tag, release, or open a pull request.
- On Windows read text files as UTF-8 (`Get-Content -Encoding UTF8` or Python with `encoding='utf-8'`).
- End with a concise handoff: outcome, evidence, files changed, checks run, failures, and risks.
- Finish with a line `STATUS: DONE`, `STATUS: DONE_WITH_CONCERNS`, `STATUS: BLOCKED` or
  `STATUS: NEEDS_CONTEXT`, then a line `SUMMARY: <one sentence>`. Use BLOCKED or NEEDS_CONTEXT
  instead of guessing, and put what you need in the handoff.
""".strip()
FORMATTER_SCOPE_NOTE = (
    "Run formatters and linters only on the files you changed "
    "(for example with the tool's dirty/changed-files option), never on the whole repository."
)
TEST_BUDGET_NOTE = "Run only the tests affected by your change, at most twice; the runner runs the full acceptance."
DELEGATE_BRIEF = """
## Delegate sub-master instructions

- Role: plan the work into bounded child units, delegate them, audit the integrated result, and make only small few-line fixes yourself; do not implement whole parts directly.
- Requesting the sub-wave: write a valid plan JSON to `{subplan_file}` in this worktree and end your turn with `STATUS: DELEGATE`.
- Two-level limit: children cannot use `strategy: delegate` or `tier: strong`, and every child must set `isolate: true`.
- Children budget (audit reserve already subtracted): {children_budget}
- Inherited `allowedPaths` (every child must stay within these): {allowed_paths}
- Subplan skeleton (adjust workers as needed; do not set `cwd`):
```json
{skeleton}
```
- Final handoff (after the sub-wave is audited): end with `STATUS: DONE` (or `DONE_WITH_CONCERNS` / `BLOCKED` / `NEEDS_CONTEXT`), one `SUMMARY: <one sentence>`, and one `BLOCKED: <part-id>: <reason>` line for each blocked part.
""".strip()
AUDIT_PROMPT_HEADER = (
    "The child sub-wave finished and accepted patches were applied to this worktree. "
    "Audit the consolidated result, make only small fixes if needed (do not implement failed parts from scratch and do not delegate again), "
    "and reply with STATUS: DONE|DONE_WITH_CONCERNS|BLOCKED|NEEDS_CONTEXT, SUMMARY: <one sentence>, "
    "and BLOCKED: <part-id>: <reason> for each unresolved part.\n\nChildren:"
)
AUDIT_FILES_CHAR_LIMIT = 300
AUDIT_CONFLICT_CHAR_LIMIT = 400


class PlanError(ValueError):
    pass


class QuotaRefusal(PlanError):
    """Work refused because a provider is at or past quota.stopAt; exits QUOTA_REFUSAL_EXIT."""


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        for attempt in range(ATOMIC_REPLACE_ATTEMPTS):
            try:
                os.replace(temp, path)
                return
            except PermissionError:
                if attempt == ATOMIC_REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(ATOMIC_REPLACE_BACKOFF_SECONDS * (2 ** attempt))
    finally:
        if temp.exists():
            temp.unlink()


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def read_text_retrying(path: Path) -> str:
    """Windows refuses a read while another process swaps the file in with os.replace."""
    for attempt in range(ATOMIC_REPLACE_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if attempt == ATOMIC_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(ATOMIC_REPLACE_BACKOFF_SECONDS * (2 ** attempt))
    raise AssertionError("unreachable")


def read_json(path: Path) -> Any:
    try:
        return json.loads(read_text_retrying(path))
    except OSError as error:
        raise PlanError(f"cannot read {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise PlanError(f"invalid JSON in {path}: {error}") from error


def read_optional_json(path: Path) -> Any:
    try:
        return json.loads(read_text_retrying(path))
    except (OSError, json.JSONDecodeError):
        return None


def skill_version() -> Optional[str]:
    try:
        text = (Path(__file__).resolve().parent.parent / "SKILL.md").read_text(encoding="utf-8")
    except OSError:
        return None
    frontmatter = text.split("\n---", 1)[0]
    match = re.search(r'^\s+version:\s*"?([0-9][0-9.]*)"?\s*$', frontmatter, re.MULTILINE)
    return match.group(1) if match else None


def default_policy_path() -> Path:
    configured = os.environ.get("ALETHE_ORCHESTRATE_POLICY")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        return base / "Alethe" / "alethe-orchestrate.json"
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "alethe" / "orchestrate.json"


PLAYBOOKS_FILE = "playbooks.yaml"
USER_PLAYBOOKS_FILE = "alethe-playbooks.yaml"


def bundled_playbooks_path() -> Path:
    return Path(__file__).resolve().parent.parent / PLAYBOOKS_FILE


def user_playbooks_path(policy_path: Path) -> Path:
    configured = os.environ.get("ALETHE_ORCHESTRATE_PLAYBOOKS")
    if configured:
        return Path(configured).expanduser()
    return policy_path.with_name(USER_PLAYBOOKS_FILE)


def effective_playbooks_path(policy_path: Path) -> Path:
    user = user_playbooks_path(policy_path)
    return user if user.is_file() else bundled_playbooks_path()


PLAYBOOKS_VERSION = 1
PLAYBOOK_TOP_FIELDS = {
    "version", "goal", "setup", "principles", "providers", "models", "adapters", "routes",
    "tiers", "quota", "budget", "profile", "profiles", "pickOrder", "playbooks", "routing", "sources", "passive",
    "roles",
}
PLAYBOOK_PHASE_FIELDS = {
    "id", "role", "who", "tier", "provider", "model", "effort", "readOnly", "workers", "isolate",
    "runner", "does", "returns", "limit", "gate", "if", "with", "after", "then", "rules",
}
PLAYBOOK_FIELDS = {"name", "goal", "pickWhen", "saves", "avoidWhen", "source", "next", "phases"}
PLAYBOOK_PROFILE_FIELDS = {"name", "summary", "order", "quota", "tiers", "roles"}
PLAYBOOK_PHASE_ENUMS = {
    "who": ("lead", "worker"), "tier": MODEL_TIERS,
    "runner": tuple(name for name in STRATEGIES if name != "auto"), "then": ("next", "recheck", "done"),
}
PLAYBOOK_QUOTA_FIELDS = {
    "criticalThreshold", "stopAt", "whenLow", "onBothCritical", "whenSpare", "spareWithinHours", "spareMinLeft",
    "planEnds",
}
PLAYBOOK_MAX_DEPTH = 100
PLAYBOOK_CACHE_SIZE = 16


class _PlaybookMap(dict):
    def __init__(self, line: int) -> None:
        super().__init__()
        self.line = line
        self.key_lines: Dict[str, int] = {}


class _PlaybookYamlReader:
    def __init__(self, text: str) -> None:
        self.lines: List[Tuple[int, int, str]] = []
        for number, raw in enumerate(text.splitlines(), 1):
            indent = len(raw) - len(raw.lstrip(" \t"))
            if "\t" in raw[:indent]:
                self.fail(number, "tabs are not supported for indentation")
            content = self.uncomment(raw[indent:]).rstrip()
            if content:
                self.lines.append((number, indent, content))
        self.index = 0

    def fail(self, line: int, message: str) -> None:
        raise PlanError(f"line {line}: {message}")

    def uncomment(self, text: str) -> str:
        quote = None
        index = 0
        previous = ""
        while index < len(text):
            char = text[index]
            if quote:
                if char == "\\" and quote == '"':
                    index += 2
                    continue
                if char == quote:
                    if quote == "'" and text[index:index + 2] == "''":
                        index += 2
                        continue
                    quote = None
            elif char == "#" and (index == 0 or text[index - 1].isspace()):
                return text[:index]
            elif char in "\"'" and (not previous or previous in ":,[{-"):
                quote = char
            if not char.isspace():
                previous = char
            index += 1
        return text

    def entry(self, text: str, line: int) -> Tuple[str, str]:
        quote = None
        index = 0
        while index < len(text):
            char = text[index]
            if quote:
                if char == "\\" and quote == '"':
                    index += 2
                    continue
                if char == quote:
                    if quote == "'" and text[index:index + 2] == "''":
                        index += 2
                        continue
                    quote = None
            elif index == 0 and char in "\"'":
                quote = char
            elif char == ":" and (index + 1 == len(text) or text[index + 1].isspace()):
                key = self.value(text[:index].strip(), line)
                if not isinstance(key, str) or not key or key == "<<":
                    self.fail(line, "mapping keys must be non-empty strings; merges are unsupported")
                return key, text[index + 1:].strip()
            index += 1
        self.fail(line, "expected a block mapping entry")

    def value(self, text: str, line: int, depth: int = 0) -> Any:
        value, end = self.flow_value(text, 0, line, depth, False)
        if text[end:].strip():
            self.fail(line, "unexpected text after value")
        return value

    def flow_value(self, text: str, start: int, line: int, depth: int, flow: bool) -> Tuple[Any, int]:
        if depth > PLAYBOOK_MAX_DEPTH:
            self.fail(line, "YAML nesting is too deep")
        index = start
        while index < len(text) and text[index].isspace():
            index += 1
        if index == len(text):
            self.fail(line, "missing scalar value")
        char = text[index]
        if char in "\"'":
            return self.quoted(text, index, line)
        if char in "[{":
            mapping = char == "{"
            closing = "}" if mapping else "]"
            result: Any = _PlaybookMap(line) if mapping else []
            index += 1
            while index < len(text) and text[index].isspace():
                index += 1
            if index < len(text) and text[index] == closing:
                return result, index + 1
            while index < len(text):
                if mapping:
                    if text[index] in "\"'":
                        key, index = self.quoted(text, index, line)
                    else:
                        end = index
                        while end < len(text) and text[end] not in ":,{}[]":
                            end += 1
                        key = self.scalar(text[index:end].strip(), line)
                        index = end
                    while index < len(text) and text[index].isspace():
                        index += 1
                    if not isinstance(key, str) or not key or key == "<<":
                        self.fail(line, "flow mapping keys must be non-empty strings")
                    if index == len(text) or text[index] != ":":
                        self.fail(line, "expected ':' in flow mapping")
                    if key in result:
                        self.fail(line, f"duplicate mapping key {key!r}")
                    value, index = self.flow_value(text, index + 1, line, depth + 1, True)
                    result[key] = value
                    result.key_lines[key] = line
                else:
                    value, index = self.flow_value(text, index, line, depth + 1, True)
                    result.append(value)
                while index < len(text) and text[index].isspace():
                    index += 1
                if index < len(text) and text[index] == closing:
                    return result, index + 1
                if index == len(text) or text[index] != ",":
                    self.fail(line, f"expected ',' or '{closing}'")
                index += 1
                while index < len(text) and text[index].isspace():
                    index += 1
                if index == len(text) or text[index] == closing:
                    self.fail(line, "missing value after ','")
            self.fail(line, f"unclosed flow collection, expected '{closing}'")
        end = index
        while end < len(text) and (not flow or text[end] not in ",]}{"):
            end += 1
        return self.scalar(text[index:end].strip(), line), end

    def quoted(self, text: str, start: int, line: int) -> Tuple[str, int]:
        quote = text[start]
        result = []
        index = start + 1
        escapes = {
            "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f",
            "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\",
            "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
        }
        while index < len(text):
            char = text[index]
            if char == quote:
                if quote == "'" and text[index:index + 2] == "''":
                    result.append("'")
                    index += 2
                    continue
                return "".join(result), index + 1
            if char == "\\" and quote == '"':
                index += 1
                if index == len(text):
                    self.fail(line, "unfinished quoted escape")
                escape = text[index]
                if escape in ("x", "u", "U"):
                    count = {"x": 2, "u": 4, "U": 8}[escape]
                    digits = text[index + 1:index + 1 + count]
                    if len(digits) != count or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                        self.fail(line, "invalid Unicode escape")
                    codepoint = int(digits, 16)
                    if codepoint > 0x10ffff or 0xd800 <= codepoint <= 0xdfff:
                        self.fail(line, "invalid Unicode code point")
                    result.append(chr(codepoint))
                    index += count + 1
                    continue
                if escape not in escapes:
                    self.fail(line, f"unsupported escape \\{escape}")
                result.append(escapes[escape])
                index += 1
                continue
            result.append(char)
            index += 1
        self.fail(line, "unterminated quoted string")

    def scalar(self, text: str, line: int) -> Any:
        if not text or text[0] in "&*!|>@%\x60,]}{[?:" or text in ("---", "...", "-"):
            self.fail(line, "unsupported YAML syntax or missing scalar")
        if re.search(r":(?:\s|$)", text):
            self.fail(line, "unexpected mapping in scalar")
        if text in ("true", "false"):
            return text == "true"
        if text.lower() in ("null", "~", "yes", "no", "on", "off", "true", "false", ".inf", "+.inf", "-.inf", ".nan"):
            self.fail(line, "quote this scalar; only true/false booleans are supported")
        if re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)", text):
            return int(text)
        if re.fullmatch(r"[-+]?(?:[0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)(?:[eE][-+]?[0-9]+)?", text):
            value = float(text)
            if not math.isfinite(value):
                self.fail(line, "non-finite numbers are unsupported")
            return value
        if re.match(r"[-+]?[0-9]", text) and re.fullmatch(r"[-+]?[0-9_:xXoObBa-fA-F.]+", text):
            self.fail(line, "unsupported numeric syntax; use a decimal number or quote it")
        return text

    def block_entry(self, text: str, line: int, indent: int, depth: int) -> Tuple[str, Any]:
        key, value = self.entry(text, line)
        if value:
            return key, self.value(value, line)
        if self.index == len(self.lines):
            self.fail(line, f"{key} needs a value; use {{}} or [] for an empty collection")
        _, child_indent, child_text = self.lines[self.index]
        indentless_list = child_indent == indent and child_text.startswith("- ")
        if child_indent <= indent and not indentless_list:
            self.fail(line, f"{key} needs a value; use {{}} or [] for an empty collection")
        return key, self.block(child_indent, depth + 1)

    def block(self, indent: int, depth: int = 0) -> Any:
        if depth > PLAYBOOK_MAX_DEPTH:
            self.fail(self.lines[self.index][0], "YAML nesting is too deep")
        line, actual_indent, text = self.lines[self.index]
        is_list = text == "-" or text.startswith("- ")
        result: Any = [] if is_list else _PlaybookMap(line)
        while self.index < len(self.lines):
            line, actual_indent, text = self.lines[self.index]
            if actual_indent < indent:
                break
            if actual_indent != indent:
                self.fail(line, "inconsistent indentation")
            item_is_list = text == "-" or text.startswith("- ")
            if is_list and not item_is_list:
                break
            if not is_list and item_is_list:
                self.fail(line, "cannot mix a block list and mapping")
            self.index += 1
            if not is_list:
                key, value = self.block_entry(text, line, indent, depth)
                if key in result:
                    self.fail(line, f"duplicate mapping key {key!r}")
                result[key] = value
                result.key_lines[key] = line
                continue
            item = text[1:].strip()
            if not item:
                self.fail(line, "block list items need a scalar or mapping")
            mapping_item = item[0] not in "[{" and bool(re.search(r":(?:\s|$)", item))
            if item[0] in "\"'":
                _, end = self.quoted(item, 0, line)
                mapping_item = bool(re.match(r":(?:\s|$)", item[end:].lstrip()))
            if not mapping_item:
                result.append(self.value(item, line))
                continue
            mapping_indent = indent + text.index(item)
            entry = _PlaybookMap(line)
            key, value = self.block_entry(item, line, mapping_indent, depth + 1)
            entry[key] = value
            entry.key_lines[key] = line
            if self.index < len(self.lines) and self.lines[self.index][1] > indent:
                continuation = self.block(mapping_indent, depth + 1)
                if not isinstance(continuation, dict):
                    self.fail(self.lines[self.index - 1][0], "expected mapping fields after list item")
                for key, value in continuation.items():
                    if key in entry:
                        self.fail(continuation.key_lines[key], f"duplicate mapping key {key!r}")
                    entry[key] = value
                    entry.key_lines[key] = continuation.key_lines[key]
            result.append(entry)
        return result


def parse_playbooks_yaml(text: str) -> Any:
    reader = _PlaybookYamlReader(text)
    if not reader.lines:
        raise PlanError("line 1: playbooks must not be empty")
    if reader.lines[0][1] != 0:
        reader.fail(reader.lines[0][0], "top-level indentation must be zero")
    if len(reader.lines) == 1 and reader.lines[0][2][0] in "[{":
        return reader.value(reader.lines[0][2], reader.lines[0][0])
    value = reader.block(0)
    if reader.index < len(reader.lines):
        reader.fail(reader.lines[reader.index][0], "unexpected indentation")
    return value


def playbook_structure_errors(data: Any) -> List[str]:
    errors: List[str] = []

    def problem(owner: Any, key: str, label: str, message: str) -> None:
        line = getattr(owner, "key_lines", {}).get(key, getattr(owner, "line", 1))
        errors.append(f"line {line}: {label} {message}")

    def mapping(value: Any, owner: Any, key: str, label: str, allowed: Any = None) -> bool:
        if not isinstance(value, dict):
            problem(owner, key, label, "must be a mapping")
            return False
        if allowed is not None:
            for field in value:
                if field not in allowed:
                    problem(value, field, f"{label}.{field}", "is an unknown field")
        return True

    def strings(value: Any, owner: Any, key: str, label: str) -> bool:
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            problem(owner, key, label, "must be a list of non-empty strings")
            return False
        return True

    def named(value: Any, owner: Any, key: str, label: str) -> None:
        if not isinstance(value, str) or not SAFE_NAME_PATTERN.fullmatch(value) or value.startswith("-"):
            problem(owner, key, label, "must be a safe model or effort name")

    def tiers(value: Any, owner: Any, key: str, label: str) -> None:
        if not mapping(value, owner, key, label, MODEL_TIERS):
            return
        for tier, entries in value.items():
            where = f"{label}.{tier}"
            if not mapping(entries, value, tier, where):
                continue
            for provider, spec in entries.items():
                entry_label = f"{where}.{provider}"
                if provider not in providers:
                    problem(entries, provider, entry_label, "is not in providers")
                if mapping(spec, entries, provider, entry_label, ("model", "effort")):
                    for field, entry in spec.items():
                        named(entry, spec, field, f"{entry_label}.{field}")

    def quota(value: Any, owner: Any, key: str, label: str) -> None:
        if not mapping(value, owner, key, label, PLAYBOOK_QUOTA_FIELDS):
            return
        enums = {
            "whenLow": ("switch-provider", "keep"), "onBothCritical": ("ask", "run-cheapest", "block"),
            "whenSpare": ("spend-strong", "prefer", "ignore"),
        }
        for field, choices in enums.items():
            if field in value and value[field] not in choices:
                problem(value, field, f"{label}.{field}", f"must be one of {', '.join(choices)}")
        for field, upper in (("criticalThreshold", 100), ("stopAt", 100), ("spareWithinHours", 168), ("spareMinLeft", 100)):
            if field not in value:
                continue
            number = value[field]
            if type(number) is not int or not 1 <= number <= upper:
                problem(value, field, f"{label}.{field}", f"must be an integer between 1 and {upper}")
        if "planEnds" in value:
            mapping(value["planEnds"], value, "planEnds", f"{label}.planEnds")

    if not mapping(data, data, "", "playbooks", PLAYBOOK_TOP_FIELDS):
        return errors
    if type(data.get("version")) is not int or data["version"] != PLAYBOOKS_VERSION:
        problem(data, "version", "version", f"must be {PLAYBOOKS_VERSION}")
    providers = data.get("providers")
    if not strings(providers, data, "providers", "providers"):
        providers = []
    elif not providers or len(set(providers)) != len(providers):
        problem(data, "providers", "providers", "must list each provider once and cannot be empty")
    for provider in providers:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", provider):
            problem(data, "providers", "providers", f"contains invalid provider id {provider!r}")
    tiers(data.get("tiers"), data, "tiers", "tiers")
    if "passive" in data and mapping(data["passive"], data, "passive", "passive", PASSIVE_DEFAULTS):
        passive = data["passive"]
        for field in ("checkEveryMinutes", "spendStepUsd"):
            if field in passive:
                value = passive[field]
                if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                    problem(passive, field, f"passive.{field}", "must be a positive finite number")
        if "askAboveWorkers" in passive and (type(passive["askAboveWorkers"]) is not int or passive["askAboveWorkers"] < 1):
            problem(passive, "askAboveWorkers", "passive.askAboveWorkers", "must be a positive integer")
        if "prefer" in passive and strings(passive["prefer"], passive, "prefer", "passive.prefer"):
            prefer = passive["prefer"]
            if not prefer or len(set(prefer)) != len(prefer) or any(provider not in providers for provider in prefer):
                problem(passive, "prefer", "passive.prefer", "must list distinct configured providers and cannot be empty")
    for field in ("principles", "sources"):
        if field in data:
            strings(data[field], data, field, field)
    for field in ("setup", "models", "adapters", "routes", "routing"):
        if field in data:
            mapping(data[field], data, field, field)
    if "quota" in data:
        quota(data["quota"], data, "quota", "quota")
    if "budget" in data and mapping(data["budget"], data, "budget", "budget", ("warnAt", "whenLow", "monthlyUsd")):
        budget = data["budget"]
        if "warnAt" in budget and (type(budget["warnAt"]) is not int or not 1 <= budget["warnAt"] <= 100):
            problem(budget, "warnAt", "budget.warnAt", "must be an integer between 1 and 100")
        if "whenLow" in budget and budget["whenLow"] not in ("finish-and-report", "downgrade-tier", "stop"):
            problem(budget, "whenLow", "budget.whenLow", "must be finish-and-report, downgrade-tier or stop")
        if "monthlyUsd" in budget and mapping(budget["monthlyUsd"], budget, "monthlyUsd", "budget.monthlyUsd"):
            for provider, cap in budget["monthlyUsd"].items():
                if type(cap) not in (int, float) or not math.isfinite(cap) or cap <= 0:
                    problem(budget["monthlyUsd"], provider, f"budget.monthlyUsd.{provider}",
                            "must be a number greater than zero")
    def roles(value: Any, parent: Any, key: str, label: str) -> None:
        if not mapping(value, parent, key, label):
            return
        for role, order in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9 -]{0,39}", str(role)):
                problem(value, role, f"{label}.{role}", "must be a lowercase role name such as reviewer")
            elif strings(order, value, role, f"{label}.{role}") and (
                    not order or len(set(order)) != len(order) or any(provider not in providers for provider in order)):
                problem(value, role, f"{label}.{role}", "must list distinct ids from providers and cannot be empty")

    if "roles" in data:
        roles(data["roles"], data, "roles", "roles")
    profiles = data.get("profiles", {})
    if mapping(profiles, data, "profiles", "profiles"):
        active = data.get("profile")
        if not isinstance(active, str) or active not in profiles:
            problem(data, "profile", "profile", "must name an existing profile")
        for profile, value in profiles.items():
            label = f"profiles.{profile}"
            if not mapping(value, profiles, profile, label, PLAYBOOK_PROFILE_FIELDS):
                continue
            if "tiers" in value:
                tiers(value["tiers"], value, "tiers", f"{label}.tiers")
            if "quota" in value:
                quota(value["quota"], value, "quota", f"{label}.quota")
            if "roles" in value:
                roles(value["roles"], value, "roles", f"{label}.roles")
            if "order" in value and strings(value["order"], value, "order", f"{label}.order"):
                order = value["order"]
                if len(set(order)) != len(order) or any(provider not in providers for provider in order):
                    problem(value, "order", f"{label}.order", "must contain unique ids from providers")
    books = data.get("playbooks")
    if mapping(books, data, "playbooks", "playbooks"):
        for book_id, book in books.items():
            label = f"playbooks.{book_id}"
            if not mapping(book, books, book_id, label, PLAYBOOK_FIELDS):
                continue
            for field in PLAYBOOK_FIELDS - {"phases"}:
                if field in book and (not isinstance(book[field], str) or not book[field]):
                    problem(book, field, f"{label}.{field}", "must be a non-empty string")
            phases = book.get("phases")
            if not isinstance(phases, list):
                problem(book, "phases", f"{label}.phases", "must be a list")
                continue
            seen = set()
            for phase in phases:
                where = f"{label}.phases"
                if not mapping(phase, book, "phases", where, PLAYBOOK_PHASE_FIELDS):
                    continue
                phase_id = phase.get("id")
                if not isinstance(phase_id, str) or not ID_PATTERN.fullmatch(phase_id):
                    problem(phase, "id", f"{where}.id", "must be a safe phase id")
                elif phase_id in seen:
                    problem(phase, "id", f"{where}.id", f"duplicates {phase_id}")
                else:
                    seen.add(phase_id)
                for field, choices in PLAYBOOK_PHASE_ENUMS.items():
                    if field in phase and phase[field] not in choices:
                        problem(phase, field, f"{where}.{field}", f"must be one of {', '.join(choices)}")
                for field in ("readOnly", "isolate"):
                    if field in phase and not isinstance(phase[field], bool):
                        problem(phase, field, f"{where}.{field}", "must be true or false")
                if "workers" in phase and (type(phase["workers"]) is not int or not 1 <= phase["workers"] <= MAX_WORKERS):
                    problem(phase, "workers", f"{where}.workers", f"must be an integer between 1 and {MAX_WORKERS}")
                if "provider" in phase and phase["provider"] not in [*providers, "auto"]:
                    problem(phase, "provider", f"{where}.provider", "must be auto or an id from providers")
                for field in ("model", "effort"):
                    if field in phase:
                        named(phase[field], phase, field, f"{where}.{field}")
                if "rules" not in phase:
                    continue
                if not isinstance(phase["rules"], list):
                    problem(phase, "rules", f"{where}.rules", "must be a list")
                    continue
                for rule in phase["rules"]:
                    if not mapping(rule, phase, "rules", f"{where}.rules", ("if", "use")):
                        continue
                    use = rule.get("use")
                    if not mapping(use, rule, "use", f"{where}.rules.use", ("tier", "provider", "model", "effort")):
                        continue
                    if "tier" in use and use["tier"] not in MODEL_TIERS:
                        problem(use, "tier", f"{where}.rules.use.tier", f"must be one of {', '.join(MODEL_TIERS)}")
                    for field in ("model", "effort"):
                        if field in use:
                            named(use[field], use, field, f"{where}.rules.use.{field}")
    picks = data.get("pickOrder", [])
    if not isinstance(picks, list):
        problem(data, "pickOrder", "pickOrder", "must be a list")
        return errors
    for pick in picks:
        if not mapping(pick, data, "pickOrder", "pickOrder", ("when", "playbook")):
            continue
        target = pick.get("playbook")
        if not isinstance(target, str) or not isinstance(books, dict) or target not in books:
            problem(pick, "playbook", "pickOrder.playbook", "must name an existing playbook")
        if not isinstance(pick.get("when"), str) or not pick["when"]:
            problem(pick, "when", "pickOrder.when", "must be a non-empty string")
    return errors


@functools.lru_cache(maxsize=PLAYBOOK_CACHE_SIZE)
def _cached_playbooks(path: str, modified: int, size: int) -> Tuple[str, Dict[str, Any]]:
    text = read_playbooks(Path(path))
    try:
        data = parse_playbooks_yaml(text)
        errors = playbook_structure_errors(data)
    except PlanError as error:
        raise PlanError(f"invalid playbooks at {path}: {error}") from error
    if errors:
        raise PlanError(f"invalid playbooks at {path}: " + "; ".join(errors))
    return text, data


def loaded_playbooks(policy_path: Path) -> Tuple[str, Dict[str, Any]]:
    path = effective_playbooks_path(policy_path).resolve()
    try:
        status = path.stat()
    except OSError as error:
        raise PlanError(f"cannot read playbooks at {path}: {error}") from error
    return _cached_playbooks(str(path), status.st_mtime_ns, status.st_size)


def playbook_settings(policy_path: Optional[Path] = None) -> Dict[str, Any]:
    _, parsed = loaded_playbooks(policy_path or default_policy_path())
    data = copy.deepcopy(parsed)
    profile = data["profiles"][data["profile"]]
    data["tiers"] = {
        tier: {
            provider: {**data["tiers"].get(tier, {}).get(provider, {}), **profile.get("tiers", {}).get(tier, {}).get(provider, {})}
            for provider in data["providers"]
            if provider in data["tiers"].get(tier, {}) or provider in profile.get("tiers", {}).get(tier, {})
        }
        for tier in MODEL_TIERS
    }
    order = profile.get("order", data["providers"])
    data["providers"] = [*order, *(provider for provider in data["providers"] if provider not in order)]
    data["quota"] = {**data.get("quota", {}), **profile.get("quota", {})}
    data["roles"] = {**data.get("roles", {}), **profile.get("roles", {})}
    data["passive"] = {**copy.deepcopy(PASSIVE_DEFAULTS), **data.get("passive", {})}
    return data


def read_playbooks(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise PlanError(f"cannot read playbooks at {path}: {error}") from error
    return text


def playbook_doctor(policy_path: Path) -> Dict[str, Any]:
    path = effective_playbooks_path(policy_path)
    try:
        loaded_playbooks(policy_path)
    except PlanError as error:
        return {"path": str(path), "valid": False, "error": str(error)}
    return {"path": str(path), "valid": True, "error": None}


def selected_playbook_block(text: str, parsed: Dict[str, Any], book_id: str) -> str:
    books = parsed["playbooks"]
    lines = text.splitlines()
    start = books.key_lines[book_id] - 1
    first = lines[start]
    if not first.strip().startswith(book_id + ":"):
        return f"{json.dumps(book_id)}: {json.dumps(books[book_id], ensure_ascii=False)}"
    indent = len(first) - len(first.lstrip())
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and not line.lstrip().startswith("#") and len(line) - len(line.lstrip()) <= indent:
            break
        end += 1
    return "\n".join(lines[start:end]).rstrip()


def playbook_output(policy_path: Path, book_id: Optional[str], pick: bool, as_json: bool) -> str:
    text, parsed = loaded_playbooks(policy_path)
    settings = playbook_settings(policy_path)
    if book_id and pick:
        raise PlanError("pass a playbook id or --pick, not both")
    if book_id and book_id not in parsed["playbooks"]:
        raise PlanError(f"unknown playbook {book_id}; choose from {', '.join(parsed['playbooks'])}")
    if pick:
        payload = {
            "profile": settings["profile"], "providers": settings["providers"],
            "pickOrder": settings.get("pickOrder", []),
            "playbooks": [
                {"id": key, "name": book.get("name", key), "pickWhen": book.get("pickWhen", "")}
                for key, book in settings["playbooks"].items()
            ],
        }
        if as_json:
            return json.dumps(payload, indent=2, ensure_ascii=False)
        lines = [f"profile: {payload['profile']}", f"providers: {', '.join(payload['providers'])}"]
        lines.extend(f"pick {index}: {item['when']} -> {item['playbook']}" for index, item in enumerate(payload["pickOrder"], 1))
        lines.extend(f"{item['id']} | {item['name']} | {item['pickWhen']}" for item in payload["playbooks"])
        return "\n".join(lines)
    if not book_id:
        if as_json:
            return json.dumps(parsed, indent=2, ensure_ascii=False)
        return f"# source: {effective_playbooks_path(policy_path)}\n{text.rstrip()}"
    payload = {
        "id": book_id, "playbook": parsed["playbooks"][book_id], "profile": settings["profile"],
        "tiers": settings["tiers"], "providers": settings["providers"],
        "quota": settings.get("quota", {}), "budget": settings.get("budget", {}), "roles": settings.get("roles", {}),
    }
    if as_json:
        return json.dumps(payload, indent=2, ensure_ascii=False)
    lines = [selected_playbook_block(text, parsed, book_id), "", f"profile: {settings['profile']}", "resolved tiers:"]
    for provider in settings["providers"]:
        for tier in MODEL_TIERS:
            spec = settings["tiers"].get(tier, {}).get(provider, {})
            model = spec.get("model", "<CLI default>")
            effort = spec.get("effort", "<CLI default>")
            lines.append(f"  {provider} x {tier} -> model={model} effort={effort}")
    lines.extend([
        f"providers: {', '.join(settings['providers'])}",
        f"quota: {json.dumps(payload['quota'], ensure_ascii=False)}",
        f"budget: {json.dumps(payload['budget'], ensure_ascii=False)}",
    ])
    return "\n".join(lines)


def init_playbooks(policy_path: Path, force: bool) -> Path:
    target = user_playbooks_path(policy_path)
    if target.exists() and not force:
        raise PlanError(f"{target} already exists; pass --force to replace it with the bundled playbooks")
    text = read_playbooks(bundled_playbooks_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)
    return target


def profile_payload(policy_path: Path, name: Optional[str] = None) -> Dict[str, Any]:
    """Show the profiles, or make one active in the user's playbooks copy (created from the bundled file if missing)."""
    _, parsed = loaded_playbooks(policy_path)
    if name is not None:
        if name not in parsed["profiles"]:
            raise PlanError(f"unknown profile {name}; choose from {', '.join(parsed['profiles'])}")
        target = user_playbooks_path(policy_path)
        if not target.is_file():
            init_playbooks(policy_path, False)
        text = read_playbooks(target)
        updated, count = re.subn(r"(?m)^profile:[ \t]*\S+[ \t]*$", f"profile: {name}", text, count=1)
        if not count:
            raise PlanError(f"{target} has no top-level `profile:` line; add `profile: {name}`")
        atomic_write_text(target, updated)
        parsed = loaded_playbooks(policy_path)[1]
    settings = playbook_settings(policy_path)
    return {
        "path": str(effective_playbooks_path(policy_path)),
        "active": settings["profile"],
        "profiles": {key: {"name": value.get("name", key), "summary": value.get("summary", "")}
                     for key, value in parsed["profiles"].items()},
        "providers": settings["providers"], "quota": settings.get("quota", {}),
        "roles": settings.get("roles", {}), "tiers": settings["tiers"],
    }


ROLE_NAMES = ("planner", "reviewer", "builder", "scout", "chore")


def auto_roles(lead: Optional[str], available: Sequence[str],
               provider_order: Sequence[str]) -> Dict[str, List[str]]:
    """Order available providers for each role, starting with the lead's family."""
    order = list(dict.fromkeys(provider for provider in provider_order if provider in available))
    if lead in available:
        order = [lead, *(provider for provider in order if provider != lead)]
    return {role: list(order) for role in ROLE_NAMES}


def roles_payload(policy_path: Path, write: bool, plan_ends: Mapping[str, str]) -> Dict[str, Any]:
    """Preview auto roles and renewal dates, optionally saving them to the user's copy."""
    for provider, date in plan_ends.items():
        if provider not in BUILTIN_PROVIDERS:
            raise PlanError(f"unknown planEnds provider {provider!r}; choose from {', '.join(BUILTIN_PROVIDERS)}")
        try:
            dt.date.fromisoformat(date)
        except (TypeError, ValueError) as error:
            raise PlanError(f"planEnds.{provider} must be a valid YYYY-MM-DD date") from error
    policy = load_policy(policy_path)
    available = available_builtin_providers()
    lead = routing.lead_family(os.environ, policy, available)
    roles = auto_roles(lead, available, policy["providerOrder"])
    payload = {"lead": lead, "roles": roles, "planEnds": dict(plan_ends)}
    if write:
        target = user_playbooks_path(policy_path)
        if not target.is_file():
            init_playbooks(policy_path, False)
        text = read_playbooks(target)
        role_map = "{" + ", ".join(f"{role}: [{', '.join(order)}]" for role, order in roles.items()) + "}"
        updated, count = re.subn(r"(?m)^roles:[^\n]*$", f"roles: {role_map}", text, count=1)
        if not count:
            raise PlanError(f"{target} has no top-level `roles:` line; add `roles: {{}}`")
        quota_block = re.search(r"(?m)^quota:[ \t]*(?:#[^\n]*)?\n[\s\S]*?(?=^[^\s#]|\Z)", updated)
        # Keep renewal dates saved earlier; new ones replace only their provider.
        saved = (parse_playbooks_yaml(text).get("quota") or {}).get("planEnds") or {}
        merged = {**{str(key): str(value) for key, value in saved.items()}, **plan_ends}
        payload["planEnds"] = merged
        dates = "{" + ", ".join(f"{provider}: {json.dumps(date)}" for provider, date in merged.items()) + "}"
        block, count = re.subn(r"(?m)^  planEnds:[^\n]*$", f"  planEnds: {dates}",
                               quota_block.group() if quota_block else "", count=1)
        if not count:
            raise PlanError(f"{target} has no `planEnds:` line under `quota:`; add `  planEnds: {{}}` under `quota:`")
        updated = updated[:quota_block.start()] + block + updated[quota_block.end():]
        errors = playbook_structure_errors(parse_playbooks_yaml(updated))
        if errors:
            raise PlanError(f"cannot update playbooks at {target}: " + "; ".join(errors))
        atomic_write_text(target, updated)
    return payload


USAGE_FILE = "alethe-usage.json"
PRICES_FILE = "prices.json"
USER_PRICES_FILE = "alethe-prices.json"
USAGE_STALE_MINUTES = 30
PRICE_STALE_DAYS = 60
DEFAULT_CRITICAL_THRESHOLD = 80
DEFAULT_STOP_THRESHOLD = 95
QUOTA_SAMPLE_LIMIT = 40
QUOTA_FORECAST_SAMPLES = 10
QUOTA_FORECAST_MIN_SAMPLES = 2
QUOTA_WINDOW_SLACK_SECONDS = 600
CLAUDE_PROBE_MODEL = "haiku"
CLAUDE_PROBE_SECONDS = 120
CLAUDE_PROBE_PROMPT = "Reply with OK."
AGY_PROBE_SECONDS = 90
CODEX_TAIL_BYTES = 256 * 1024
TOKENS_PER_MILLION = 1000000
MAIN_QUOTA_WINDOWS = ("5h", "week")
QUOTA_PROVIDERS = ("claude", "codex", "agy")
CLAUDE_QUOTA_WINDOWS = {"five_hour": "5h", "seven_day": "week", "seven_day_opus": "opus", "opus": "opus"}
CODEX_QUOTA_WINDOWS = {300: "5h", 10080: "week"}
AGY_QUOTA_WINDOWS = {
    "gemini-5h": "5h",
    "gemini-weekly": "week",
    "gemini-argon-wtu-weekly": "argon",
    "3p-5h": "3p-5h",
    "3p-weekly": "3p-week",
}
# Antigravity bills Google's own models against the Gemini windows and every other family
# (Claude, gpt-oss and any newcomer) against the third-party "3p" windows.
AGY_FIRST_PARTY_PREFIXES = ("gemini", "gemma")
AGY_MODELS_FILE = "agy-models.json"
AGY_MODELS_MAX_AGE_HOURS = 24
AGY_THINKING_SUFFIXES = ("-low", "-medium", "-high", "-xhigh")
AGY_MODEL_LINE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._:/-]{0,127})(?:\t+|\s{2,})(.*)$")
TOKEN_PARTS = ("inputTokens", "cacheReadTokens", "cacheWriteTokens", "outputTokens")
USAGE_LOCK = threading.Lock()


def timestamp(value: Any) -> Optional[dt.datetime]:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return dt.datetime.fromtimestamp(value, dt.timezone.utc)
        if isinstance(value, str):
            stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return stamp.replace(tzinfo=dt.timezone.utc) if stamp.tzinfo is None else stamp
    except (ValueError, OverflowError, OSError):
        pass
    return None


def quota_thresholds(policy_path: Path) -> Tuple[float, float]:
    try:
        quota = playbook_settings(policy_path).get("quota", {})
    except PlanError:
        # doctor and validate report an invalid playbooks copy; usage still answers
        return DEFAULT_CRITICAL_THRESHOLD, DEFAULT_STOP_THRESHOLD
    critical = number(quota.get("criticalThreshold", DEFAULT_CRITICAL_THRESHOLD))
    if critical is None or not 0 <= critical <= 100:
        raise PlanError("quota.criticalThreshold must be between 0 and 100")
    stop = number(quota.get("stopAt", max(DEFAULT_STOP_THRESHOLD, critical)))
    if stop is None or not critical <= stop <= 100:
        raise PlanError("quota.stopAt must be between quota.criticalThreshold and 100")
    return critical, stop


def local_clock(value: Any) -> str:
    stamp = timestamp(value)
    return stamp.astimezone().strftime("%H:%M") if stamp else "unknown"


def quota_window(percent: Any, reset: Any) -> Optional[Dict[str, Any]]:
    value, stamp = number(percent), timestamp(reset)
    if value is None or not math.isfinite(value) or not 0 <= value <= 100 or stamp is None:
        return None
    return {"usedPercent": round(value, 4), "resetsAt": stamp.isoformat()}


def claude_quota(values: Sequence[Any], observed_at: str) -> Optional[Dict[str, Any]]:
    event = next((value for value in reversed(values) if isinstance(value, dict)
                  and value.get("type") == "rate_limit_event"), None)
    if event is None:
        return None
    info = event.get("rate_limit_info")
    if not isinstance(info, dict):
        return None
    unified = info.get("unifiedWindows")
    unified = unified if isinstance(unified, dict) else {}
    windows = {}
    for key, name in CLAUDE_QUOTA_WINDOWS.items():
        raw = unified.get(key)
        if not isinstance(raw, dict):
            continue
        utilization = number(raw.get("utilization"))
        window = quota_window(utilization * 100 if utilization is not None else None, raw.get("resetsAt"))
        if window:
            windows[name] = window
    if not windows:
        return None
    return {"provider": "claude", "windows": windows, "observedAt": observed_at, "source": "stream-json"}


def agy_quota(values: Sequence[Any], observed_at: str) -> Optional[Dict[str, Any]]:
    event = next(
        (
            value
            for value in reversed(values)
            if isinstance(value, dict)
            and value.get("status") == "SUCCESS"
            and isinstance(value.get("command"), dict)
        ),
        None,
    )
    if event is None:
        return None
    data = event["command"].get("data")
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        return None
    windows = {}
    for group in data["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                continue
            name = AGY_QUOTA_WINDOWS.get(bucket.get("id"))
            remaining = number(bucket.get("remaining_fraction"))
            if name is None or remaining is None:
                continue
            window = quota_window((1.0 - remaining) * 100, bucket.get("reset_time"))
            if window:
                windows[name] = window
    if not windows:
        return None
    return {"provider": "agy", "windows": windows, "observedAt": observed_at, "source": "agy -p /usage"}


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def codex_quota(thread_id: Optional[str] = None, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    try:
        if path is None:
            paths = list((codex_home() / "sessions").glob("*/*/*/rollout-*.jsonl"))
            if not paths:
                return None
            preferred = [path for path in paths if thread_id and thread_id in path.name]
            path = max(preferred or paths, key=lambda item: item.stat().st_mtime)
        stat = path.stat()
        with path.open("rb") as handle:
            offset = max(0, stat.st_size - CODEX_TAIL_BYTES)
            handle.seek(offset)
            if offset:
                handle.readline()
            tail = handle.read(CODEX_TAIL_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        payload = event.get("payload")
        payload = payload if isinstance(payload, dict) else event
        limits = payload.get("rate_limits")
        if not isinstance(limits, dict) or limits.get("limit_id", "codex") != "codex":
            continue
        windows = {}
        for key in ("primary", "secondary"):
            raw = limits.get(key)
            if not isinstance(raw, dict):
                continue
            name = CODEX_QUOTA_WINDOWS.get(raw.get("window_minutes"))
            window = quota_window(raw.get("used_percent"), raw.get("resets_at"))
            if name and window:
                windows[name] = window
        if not windows:
            continue
        observed = timestamp(event.get("timestamp")) or timestamp(stat.st_mtime)
        return {"provider": "codex", "windows": windows, "observedAt": observed.isoformat(), "source": str(path)}
    return None


def usage_file(policy_path: Path) -> Dict[str, Any]:
    path = policy_path.with_name(USAGE_FILE)
    if not path.exists():
        return {"providers": {}, "samples": []}
    raw = read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), dict):
        raise PlanError(f"{path} must contain a providers object")
    for provider, reading in raw["providers"].items():
        if not isinstance(reading, dict) or not isinstance(reading.get("windows"), dict) or timestamp(reading.get("observedAt")) is None:
            raise PlanError(f"invalid cached quota reading for {provider} in {path}")
        for name, window in reading["windows"].items():
            if not isinstance(window, dict) or quota_window(window.get("usedPercent"), window.get("resetsAt")) is None:
                raise PlanError(f"invalid cached quota window for {provider}/{name} in {path}")
    samples = raw.get("samples", [])
    if not isinstance(samples, list) or not all(
        isinstance(sample, dict) and sample.get("provider") in QUOTA_PROVIDERS and isinstance(sample.get("perWorker"), dict)
        and all(number(value) is not None and value >= 0 for value in sample["perWorker"].values())
        for sample in samples
    ):
        raise PlanError(f"invalid quota samples in {path}")
    return {"providers": raw["providers"], "samples": samples}


def saved_usage(policy_path: Path) -> Dict[str, Any]:
    return usage_file(policy_path)["providers"]


def write_usage_file(policy_path: Path, data: Dict[str, Any]) -> None:
    path = policy_path.with_name(USAGE_FILE)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"version": 1, **data}, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def save_usage(policy_path: Path, quota: Optional[Dict[str, Any]]) -> None:
    with USAGE_LOCK:
        data = usage_file(policy_path)
        providers = dict(data["providers"])
        if quota:
            provider = quota["provider"]
            previous = providers.get(provider, {})
            old = timestamp(previous.get("observedAt"))
            observed = timestamp(quota.get("observedAt"))
            if observed is None:
                raise PlanError("quota.observedAt must be an ISO timestamp")
            if old is None or observed >= old:
                providers[provider] = quota
        write_usage_file(policy_path, {**data, "providers": providers})


def save_quota_samples(policy_path: Path, samples: Sequence[Dict[str, Any]]) -> None:
    if not samples:
        return
    with USAGE_LOCK:
        data = usage_file(policy_path)
        write_usage_file(policy_path, {**data, "samples": [*data["samples"], *samples][-QUOTA_SAMPLE_LIMIT:]})


def usage_payload(
    policy_path: Path, refresh: bool = True, now: Optional[dt.datetime] = None,
    readings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    current = now or dt.datetime.now(dt.timezone.utc)
    if refresh:
        save_usage(policy_path, codex_quota())
    threshold, stop = quota_thresholds(policy_path)
    readings = saved_usage(policy_path) if readings is None else readings
    providers = {}
    for provider in BUILTIN_PROVIDERS:
        reading = readings.get(provider, {})
        observed = timestamp(reading.get("observedAt"))
        age = max(0.0, (current - observed).total_seconds() / 60) if observed else None
        windows = {}
        for name, raw in reading.get("windows", {}).items():
            window = quota_window(raw.get("usedPercent"), raw.get("resetsAt"))
            if window is None:
                raise PlanError(f"invalid cached quota window for {provider}/{name}")
            reset = timestamp(window["resetsAt"]) <= current
            windows[name] = {**window, "usedPercent": 0 if reset else window["usedPercent"],
                             "observedAt": reading.get("observedAt"), "ageMinutes": round(age, 2) if age is not None else None,
                             "stale": age is None or age > USAGE_STALE_MINUTES, "reset": reset,
                             "low": not reset and window["usedPercent"] >= threshold,
                             "blocked": not reset and window["usedPercent"] >= stop}
        main = [windows[name] for name in MAIN_QUOTA_WINDOWS if name in windows]
        providers[provider] = {"windows": windows, "observedAt": reading.get("observedAt"),
            "ageMinutes": round(age, 2) if age is not None else None,
            "low": any(window["low"] for window in main), "blocked": any(window["blocked"] for window in main),
            "stale": age is None or age > USAGE_STALE_MINUTES, "source": reading.get("source"),
            "missing": not windows, "reset": any(window["reset"] for window in windows.values())}
    caps, monthly = monthly_cap_state(policy_path, current)
    return {"version": 1, "criticalThreshold": threshold, "stopAt": stop,
            "cachePath": str(policy_path.with_name(USAGE_FILE)), "providers": providers,
            "monthlyCaps": caps, "monthlyBlocked": monthly}


def refresh_usage(policy_path: Path, max_age_min: float = 15) -> Dict[str, str]:
    """Refresh stale installed providers without letting a broken cache prevent probing."""
    if os.environ.get("ALETHE_NO_REFRESH") == "1":
        return {}
    installed = available_builtin_providers()
    if "agy" in installed:
        try:
            cached = cached_agy_models(policy_path)
            observed = timestamp(cached.get("observedAt")) if cached else None
            if observed is None or dt.datetime.now(dt.timezone.utc) - observed >= dt.timedelta(hours=AGY_MODELS_MAX_AGE_HOURS):
                refresh_agy_models(policy_path)
        except Exception:
            pass
    probes = {
        "codex": lambda: save_usage(policy_path, codex_quota()),
        "claude": lambda: probe_claude_quota(policy_path),
        "agy": lambda: probe_agy_quota(policy_path),
    }
    probes = {provider: probe for provider, probe in probes.items() if provider in installed}
    try:
        readings = usage_payload(policy_path, refresh=False)["providers"]
    except (OSError, PlanError, ValueError):
        readings = {}
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    return quota.refresh_stale(readings, installed, probes, lock_dir=policy_path.parent,
                               max_age_min=max_age_min)


EDITOR_TEMPLATE = Path(__file__).resolve().parent.parent / "assets" / "editor.html"
EDITOR_FILE = "alethe-playbooks.html"
EDITOR_PLAYBOOKS_SLOT = "\n__PLAYBOOKS_YAML__\n"
EDITOR_USAGE_SLOT = '<script type="application/json" id="live-usage">{}</script>'
EDITOR_PRICES_SLOT = '<script type="application/json" id="model-prices">{}</script>'
EDITOR_WINDOWS = {
    "claude": {"5h": "short", "week": "week", "opus": "opus"},
    "codex": {"5h": "short", "week": "week"},
    "agy": {"5h": "short", "week": "week", "argon": "argon"},
}


def editor_usage(usage: Dict[str, Any], providers: Sequence[str], now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    current = now or dt.datetime.now(dt.timezone.utc)
    live = {}
    for provider, keys in EDITOR_WINDOWS.items():
        reading = usage["providers"].get(provider, {})
        if provider not in providers or reading.get("missing", True):
            continue
        windows = reading["windows"]
        entry: Dict[str, Any] = {key: round(windows[name]["usedPercent"]) if name in windows else 0 for name, key in keys.items()}
        week = windows.get("week")
        reset = timestamp(week["resetsAt"]) if week and not week["reset"] else None
        entry["reset"] = max(1, math.ceil((reset - current).total_seconds() / 3600)) if reset else None
        entry["expires"] = None
        live[provider] = entry
    return live


def script_safe(text: str) -> str:
    return re.sub(r"</(script)", r"<\\/\1", text, flags=re.IGNORECASE)


def write_editor(policy_path: Path, target: Optional[Path] = None) -> Dict[str, Any]:
    text, parsed = loaded_playbooks(policy_path)
    try:
        usage = editor_usage(usage_payload(policy_path), parsed.get("providers", []))
    except PlanError:
        # a broken usage cache only drops the live quota preset
        usage = {}
    try:
        models = load_prices(policy_path)["models"]
        prices = {key: {"input": entry["input"], "output": entry["output"]} for key, entry in models.items()}
    except PlanError:
        prices = {}
    page = read_playbooks(EDITOR_TEMPLATE)
    for slot in (EDITOR_PLAYBOOKS_SLOT, EDITOR_USAGE_SLOT, EDITOR_PRICES_SLOT):
        if page.count(slot) != 1:
            raise PlanError(f"the editor template at {EDITOR_TEMPLATE} has no {slot.strip()} slot")
    page = page.replace(EDITOR_PLAYBOOKS_SLOT, "\n" + script_safe(text.rstrip("\n")) + "\n", 1)
    page = page.replace(EDITOR_USAGE_SLOT, EDITOR_USAGE_SLOT.replace("{}", script_safe(json.dumps(usage))), 1)
    page = page.replace(EDITOR_PRICES_SLOT, EDITOR_PRICES_SLOT.replace("{}", script_safe(json.dumps(prices))), 1)
    path = (target or policy_path.with_name(EDITOR_FILE)).expanduser().resolve()
    atomic_write_text(path, page)
    return {"path": str(path), "playbooks": str(effective_playbooks_path(policy_path)),
            "saveTo": str(user_playbooks_path(policy_path)), "liveUsage": sorted(usage)}


REPORT_TEMPLATE = EDITOR_TEMPLATE.with_name("report.html")
REPORT_PAGE_FILE = "report.html"
REPORT_SLOT = "\n__REPORT_JSON__\n"


def write_report_page(report: Dict[str, Any], target: Path) -> Path:
    page = read_playbooks(REPORT_TEMPLATE)
    if page.count(REPORT_SLOT) != 1:
        raise PlanError(f"the report template at {REPORT_TEMPLATE} has no {REPORT_SLOT.strip()} slot")
    data = json.dumps(report, ensure_ascii=False).replace("</", "<\\/")
    path = target.expanduser().resolve()
    page = page.replace(REPORT_SLOT, "\n" + data + "\n", 1)
    chain_text = "\n".join(fix_chain_lines(report))
    if chain_text:
        page = page.replace("</body>", "<section><h2>Fix chains</h2><pre>" + html.escape(chain_text) + "</pre></section></body>")
    atomic_write_text(path, page)
    return path


def open_page(path: Path) -> bool:
    try:
        if os.name == "nt":
            os.startfile(str(path))
            return True
        opener = shutil.which("open" if sys.platform == "darwin" else "xdg-open")
        if not opener:
            return False
        subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except OSError:
        return False


def quota_windows_for(provider: str, model: Optional[str] = None) -> Tuple[str, ...]:
    """Return the quota window names that a provider/model combination bills against."""
    name = str(model or "").lower()
    if provider == "claude" and "opus" in name:
        return (*MAIN_QUOTA_WINDOWS, "opus")
    if provider == "agy":
        if "argon" in name:
            return (*MAIN_QUOTA_WINDOWS, "argon")
        if name and not name.startswith(AGY_FIRST_PARTY_PREFIXES):
            return ("3p-5h", "3p-week")
    return MAIN_QUOTA_WINDOWS


def worker_windows(worker: Dict[str, Any]) -> Tuple[str, ...]:
    return quota_windows_for(worker["provider"], worker.get("model"))


def quota_refusal(workers: Sequence[Dict[str, Any]], policy_path: Path) -> Optional[str]:
    usage = usage_payload(policy_path)
    for worker in workers:
        provider = worker["provider"]
        if provider not in QUOTA_PROVIDERS:
            continue
        reading = usage["providers"][provider]["windows"]
        blocked = [(name, reading[name]) for name in worker_windows(worker) if name in reading and reading[name]["blocked"]]
        if blocked:
            name, window = max(blocked, key=lambda item: item[1]["usedPercent"])
            return (f"{provider} is at {window['usedPercent']:g}% of its {name} window, at or past the "
                    f"{usage['stopAt']:g}% stop line (resets {local_clock(window['resetsAt'])}); ask the user to wait "
                    "for the reset, move the work to another provider, or confirm --allow-low-quota")
    return None


def probe_claude_quota(policy_path: Path) -> Optional[Dict[str, Any]]:
    worker = {"provider": "claude", "mode": "read-only", "model": CLAUDE_PROBE_MODEL, "effort": "low",
              "resume": None, "mcp": False}
    with tempfile.TemporaryDirectory(prefix="alethe-usage-") as folder:
        cwd = Path(folder)
        args, _, _, _ = build_invocation(worker, cwd, cwd, {}, threading.Lock(), CLAUDE_PROBE_SECONDS)
        try:
            completed = subprocess.run(args, input=CLAUDE_PROBE_PROMPT.encode("utf-8"), cwd=cwd,
                env=worker_environment("claude", load_policy(policy_path)["trust"]), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=CLAUDE_PROBE_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise PlanError(f"Claude did not answer within {CLAUDE_PROBE_SECONDS} seconds") from error
        except OSError as error:
            raise PlanError(f"could not start Claude: {error}") from error
    quota = claude_quota(json_values(completed.stdout.decode("utf-8", errors="replace"), "jsonl"), now_iso())
    save_usage(policy_path, quota)
    return quota


def probe_codex_quota(policy_path: Path) -> Optional[Dict[str, Any]]:
    policy = load_policy(policy_path)
    worker = resolve_model_tier(
        {"provider": "codex", "mode": "read-only", "tier": "cheap", "model": None,
         "effort": None, "resume": None, "mcp": False}, policy, playbook_settings(policy_path), policy_path)
    started = dt.datetime.now(dt.timezone.utc)
    with tempfile.TemporaryDirectory(prefix="alethe-usage-") as folder:
        cwd = Path(folder)
        args, _, _, _ = build_invocation(worker, cwd, cwd, {}, threading.Lock(), CLAUDE_PROBE_SECONDS)
        try:
            completed = subprocess.run(args, input=CLAUDE_PROBE_PROMPT.encode("utf-8"), cwd=cwd,
                env=worker_environment("codex", policy["trust"]),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=CLAUDE_PROBE_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PlanError(f"could not refresh Codex quota: {error}") from error
        values = json_values(completed.stdout.decode("utf-8", errors="replace"), "jsonl")
        # exec JSON may omit rate limits; the matching local session records them.
        path = cwd / "probe.jsonl"
        path.write_text(completed.stdout.decode("utf-8", errors="replace"), encoding="utf-8")
        reading = codex_quota(path=path) or codex_quota(thread_id=extract_session(values))
    if reading and timestamp(reading["observedAt"]) >= started:
        save_usage(policy_path, reading)
        return reading
    return None


def refresh_wave_codex(plan: Dict[str, Any], policy_path: Path, force: bool = False) -> None:
    if not force and os.environ.get("ALETHE_NO_REFRESH") == "1":
        return
    if not force and not any(worker["provider"] == "codex" for worker in plan["workers"]):
        return
    readings = usage_payload(policy_path)["providers"]
    if force or "codex" in quota.stale_providers(readings, ["codex"], max_age_min=10):
        try:
            if probe_codex_quota(policy_path) is not None:
                return
            reason = "Codex printed no fresh rate-limit information"
        except PlanError as error:
            reason = str(error)
        print(f"warning: {reason}; continuing with the previous quota reading (stopAt still applies)", file=sys.stderr)


def parse_agy_models(text: str) -> List[Dict[str, str]]:
    models = []
    for line in text.splitlines():
        match = AGY_MODEL_LINE.match(line.strip())
        if match:
            models.append({"id": match.group(1), "name": match.group(2).strip() or match.group(1)})
        elif re.fullmatch(r"[a-z0-9][a-z0-9._-]*-[a-z0-9._-]+", line.strip()):
            models.append({"id": line.strip(), "name": line.strip()})
    return models


def agy_models_path(policy_path: Path) -> Path:
    return policy_path.parent / AGY_MODELS_FILE


def cached_agy_models(policy_path: Path) -> Optional[Dict[str, Any]]:
    data = read_optional_json(agy_models_path(policy_path))
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None
    models = [entry for entry in data["models"] if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    return {**data, "models": models}


def unused_agy_models(policy_path: Path) -> List[str]:
    """Listed Antigravity models that no tier or profile override in the playbooks names."""
    try:
        if "agy" not in available_builtin_providers():
            return []
        cached = cached_agy_models(policy_path)
        if cached is None:
            return []
        _, data = loaded_playbooks(policy_path)
        layers = [data, *data.get("profiles", {}).values()]
        used = {providers.get("agy", {}).get("model")
                for layer in layers for providers in layer.get("tiers", {}).values()}
        return [entry["id"] for entry in cached["models"] if entry["id"] not in used]
    except (OSError, PlanError, ValueError):
        return []


def unused_agy_line(models: Sequence[str]) -> str:
    return f"Antigravity lists models no tier uses: {', '.join(models)}; edit tiers in the playbooks file to use them"


def closest_agy_model(model: str, listed: Sequence[str]) -> Optional[str]:
    if not listed:
        return None
    if model in listed:
        return model
    suffix = next((s for s in AGY_THINKING_SUFFIXES if model.endswith(s)), None)
    family = model.split("-", 1)[0] + "-" if "-" in model else ""
    if suffix is not None:
        idx = AGY_THINKING_SUFFIXES.index(suffix)
        for candidate_suffix in AGY_THINKING_SUFFIXES[idx:]:
            matches = [item for item in listed if item.endswith(candidate_suffix)]
            if matches:
                same_family = [item for item in matches if family and item.startswith(family)]
                return same_family[0] if same_family else matches[0]
    return listed[0]


def refresh_agy_models(policy_path: Path) -> Optional[Dict[str, Any]]:
    """`agy models` lists the account's models without a model turn; never use `--print=/models`."""
    try:
        launch = launch_command(resolve_executable("agy"))
        completed = subprocess.run(
            [*launch, "models"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=worker_environment("agy", load_policy(policy_path)["trust"]), timeout=60, check=False,
        )
    except (OSError, PlanError, subprocess.TimeoutExpired):
        return None
    models = parse_agy_models(completed.stdout.decode("utf-8", errors="replace"))
    if completed.returncode != 0 or not models:
        return None
    data = {"version": 1, "observedAt": now_iso(), "source": "agy models", "models": models}
    path = agy_models_path(policy_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, data)
    return data


def probe_agy_quota(policy_path: Path) -> Optional[Dict[str, Any]]:
    launch = launch_command(resolve_executable("agy"))
    args = [*launch, "-p", "/usage", "--output-format", "json", "--print-timeout", f"{AGY_PROBE_SECONDS}s"]
    with tempfile.TemporaryDirectory(prefix="alethe-usage-") as folder:
        try:
            completed = subprocess.run(args, stdin=subprocess.DEVNULL, cwd=Path(folder),
                env=worker_environment("agy", load_policy(policy_path)["trust"]), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=AGY_PROBE_SECONDS)
        except subprocess.TimeoutExpired as error:
            raise PlanError(f"Antigravity did not answer within {AGY_PROBE_SECONDS} seconds") from error
        except OSError as error:
            raise PlanError(f"could not start Antigravity: {error}") from error
    quota = agy_quota(json_values(completed.stdout.decode("utf-8", errors="replace"), "json"), now_iso())
    save_usage(policy_path, quota)
    return quota


def quota_samples(
    workers: Sequence[Dict[str, Any]], outcomes: Sequence[Dict[str, Any]],
    before: Dict[str, Any], after: Dict[str, Any], started: dt.datetime,
) -> List[Dict[str, Any]]:
    ran = {outcome["id"] for outcome in outcomes if outcome["status"] != "skipped"}
    samples = []
    for provider in QUOTA_PROVIDERS:
        mine = [worker for worker in workers if worker["provider"] == provider and worker["id"] in ran]
        start, end = before.get(provider), after.get(provider)
        if not mine or not start or not end:
            continue
        opened, closed = timestamp(start["observedAt"]), timestamp(end["observedAt"])
        # Claude readings come only from workers, so an old one would hide the lead's own use
        if closed <= opened or (provider == "claude" and (started - opened).total_seconds() > USAGE_STALE_MINUTES * 60):
            continue
        windows = {}
        for name in MAIN_QUOTA_WINDOWS:
            first, last = start["windows"].get(name), end["windows"].get(name)
            if first and last and abs((timestamp(first["resetsAt"]) - timestamp(last["resetsAt"])).total_seconds()) <= QUOTA_WINDOW_SLACK_SECONDS:
                windows[name] = round(max(0.0, last["usedPercent"] - first["usedPercent"]) / len(mine), 4)
        if windows:
            models = {worker["model"] for worker in mine}
            mine_ids = {worker["id"] for worker in mine}
            weighted = [quota.weighted_tokens(normalized_usage(outcome.get("metrics", {}).get("usage", {})))
                        for outcome in outcomes if outcome["id"] in mine_ids]
            samples.append({"provider": provider, "model": models.pop() if len(models) == 1 else None,
                            "workers": len(mine), "observedAt": end["observedAt"], "perWorker": windows,
                            "weightedTokensPerWorker": sum(weighted) / len(mine),
                            "source": "observed-percent-delta"})
    return samples


def quota_forecast(workers: Sequence[Dict[str, Any]], policy_path: Path, usage: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    samples = usage_file(policy_path)["samples"]
    forecast, warnings = {}, []
    for provider in QUOTA_PROVIDERS:
        mine = [worker for worker in workers if worker["provider"] == provider]
        if not mine:
            continue
        reading = usage["providers"][provider]
        history = [sample for sample in samples if sample["provider"] == provider]
        entry: Dict[str, Any] = {"workers": len(mine), "samples": len(history), "windows": {}}
        weighted = [sample["weightedTokensPerWorker"] for sample in history if sample.get("weightedTokensPerWorker", 0) > 0]
        entry["projectedWeightedTokens"] = round(sorted(weighted)[len(weighted) // 2] * len(mine), 1) if weighted else None
        for name in MAIN_QUOTA_WINDOWS:
            if name not in reading["windows"]:
                continue
            window = reading["windows"][name]
            shares: Optional[List[float]] = []
            for worker in mine:
                same = [sample["perWorker"][name] for sample in history if sample["model"] == worker["model"] and name in sample["perWorker"]]
                pool = same if len(same) >= QUOTA_FORECAST_MIN_SAMPLES else [
                    sample["perWorker"][name] for sample in history if name in sample["perWorker"]]
                if len(pool) < QUOTA_FORECAST_MIN_SAMPLES and not any(
                        sample.get("source") == "observed-percent-delta" and name in sample["perWorker"] for sample in history):
                    shares = None
                    break
                recent = sorted(pool[-QUOTA_FORECAST_SAMPLES:])
                shares.append(recent[len(recent) // 2])
            projected = round(sum(shares), 1) if shares is not None else None
            after = round(window["usedPercent"] + projected, 1) if projected is not None else None
            entry["windows"][name] = {"usedPercent": window["usedPercent"], "projectedPercent": projected,
                                      "afterPercent": after, "resetsAt": window["resetsAt"], "stale": window["stale"]}
            if after is not None and after >= usage["stopAt"] and not window["blocked"]:
                warnings.append(f"{provider} may use about {projected:g}% of its {name} window in this wave, from "
                                f"{len(history)} past waves: {window['usedPercent']:g}% now would reach {after:g}%, past the "
                                f"{usage['stopAt']:g}% stop line before the {local_clock(window['resetsAt'])} reset; ask the user first")
        forecast[provider] = entry
    return forecast, warnings


def advisory_usage(policy_path: Path) -> Optional[Dict[str, Any]]:
    """The cached quota reading for optional hints, or None when it cannot be read."""
    try:
        return usage_payload(policy_path, refresh=False)
    except (OSError, PlanError, ValueError):
        return None


def usage_summary(payload: Dict[str, Any]) -> List[str]:
    lines = []
    for provider, reading in payload["providers"].items():
        if provider not in ("claude", "codex") and reading["missing"]:
            continue
        parts = []
        for name, window in reading["windows"].items():
            reset = timestamp(window["resetsAt"]).astimezone().strftime("%H:%M")
            parts.append(f"{name} {window['usedPercent']:g}% (reset passed)" if window["reset"]
                         else f"{name} {window['usedPercent']:g}% (resets {reset})")
        detail = "; ".join(parts) if parts else "no reading"
        flags = [name for name in ("low", "blocked", "stale") if reading[name]]
        lines.append(f"Usage {provider}: {detail}" + (f" [{', '.join(flags)}]" if flags else ""))
    return lines


def worker_quota(provider: str, values: Sequence[Any], policy_path: Path) -> Optional[Dict[str, Any]]:
    quota = claude_quota(values, now_iso()) if provider == "claude" else None
    if provider == "codex":
        quota = codex_quota(extract_session(values))
    save_usage(policy_path, quota)
    return quota


PRICE_RANKS = ("low", "mid", "high")
CLI_COST_LOW = 1
CLI_COST_HIGH = 3


def load_prices(policy_path: Path) -> Dict[str, Any]:
    bundled = Path(__file__).resolve().parent.parent / PRICES_FILE
    raw = read_json(bundled)
    if not isinstance(raw, dict) or raw.get("version") != 1 or raw.get("currency") != "USD" or raw.get("unit") != "per 1M tokens":
        raise PlanError(f"invalid price table: {bundled}")
    models = raw.get("models")
    if not isinstance(models, dict):
        raise PlanError(f"{bundled} must contain a models object")
    models = dict(models)
    billing = {}
    override = policy_path.with_name(USER_PRICES_FILE)
    if override.exists():
        user = read_json(override)
        if not isinstance(user, dict) or not isinstance(user.get("models", {}), dict) or not isinstance(user.get("billing", {}), dict):
            raise PlanError(f"{override} must contain models and billing objects")
        for key, entry in user.get("models", {}).items():
            if not isinstance(entry, dict):
                raise PlanError(f"price for {key} must be an object")
            models[key] = {**models.get(key, {}), **entry}
        billing = user.get("billing", {})
    for provider, mode in billing.items():
        if mode not in ("subscription", "api"):
            raise PlanError(f"billing for {provider} must be subscription or api")
    for key, entry in models.items():
        if "/" not in key or not isinstance(entry, dict):
            raise PlanError(f"invalid model price: {key}")
        for name in ("input", "output", "cacheRead", "cacheWrite"):
            value = number(entry.get(name))
            if name not in entry and name not in ("input", "output"):
                continue
            if value is None or not math.isfinite(value) or value < 0:
                raise PlanError(f"price {key}.{name} must be a nonnegative number")
        try:
            dt.date.fromisoformat(entry["asOf"])
        except (KeyError, TypeError, ValueError):
            raise PlanError(f"price {key}.asOf must be YYYY-MM-DD")
        if not isinstance(entry.get("source"), str) or not entry["source"].startswith("https://"):
            raise PlanError(f"price {key}.source must be an HTTPS URL")
    return {**raw, "models": models, "billing": billing, "overridePath": str(override)}


def monthly_cap_state(policy_path: Path, now: dt.datetime) -> Tuple[Dict[str, float], List[str]]:
    """Optional caps must never prevent diagnostics or quota routing from loading."""
    try:
        caps = playbook_settings(policy_path).get("budget", {}).get("monthlyUsd", {})
        if not caps:
            return {}, []
        billing = load_prices(policy_path).get("billing", {})
        ledger = policy_path.with_name("alethe-spend.jsonl")
        if ledger.exists():
            with ledger.open(encoding="utf-8") as lines:
                spend = quota.monthly_spend(lines, now.strftime("%Y-%m"))
        else:
            spend = {}
        return caps, quota.monthly_blocked(spend, caps, billing)
    except (OSError, PlanError, ValueError):
        return {}, []


def playbook_model_inventory(policy_path: Path) -> Dict[str, Dict[str, Optional[float]]]:
    text = read_playbooks(effective_playbooks_path(policy_path))
    inventory: Dict[str, Dict[str, Optional[float]]] = {}
    section = provider = model = None
    provider_indent = -1
    for line in text.splitlines():
        clean = line.split("#", 1)[0].rstrip()
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip())
        if indent == 0:
            section = clean.split(":", 1)[0]
            provider = model = None
            continue
        if section not in ("models", "tiers"):
            continue
        content = clean.strip()
        head = re.match(r"([\w.-]+):\s*(.*)", content)
        if head and (head.group(1) in BUILTIN_PROVIDERS or head.group(1) in PROVIDER_ALIASES or (section == "models" and indent == 2)):
            provider = PROVIDER_ALIASES.get(head.group(1), head.group(1))
            provider_indent = indent
            model = None
            inventory.setdefault(provider, {})
            rest = head.group(2)
            if section == "models" and rest.startswith("["):
                for item in re.findall(r"\{[^}]*\}|[^,\[\]]+", rest[1:-1]):
                    match = re.search(r"\bid:\s*['\"]?([\w./:-]+)", item)
                    name = match.group(1) if match else item.strip().strip("'\"")
                    cost = re.search(r"\b(?:cost|costMultiplier):\s*([\d.]+)", item)
                    if name:
                        inventory[provider][name] = float(cost.group(1)) if cost else None
        if provider is None:
            continue
        match = re.search(r"\b(?:model|id):\s*['\"]?([\w./:-]+)", content)
        if match:
            model = match.group(1)
            inventory[provider].setdefault(model, None)
        if section == "models" and indent > provider_indent and not match:
            item = re.match(r"-\s+['\"]?([\w./:-]+)['\"]?\s*$", content)
            mapped = re.match(r"['\"]?([\w./-]+)['\"]?:\s*\{", content)
            if item or mapped:
                model = (item or mapped).group(1)
                inventory[provider].setdefault(model, None)
        cost = re.search(r"\b(?:cost|costMultiplier):\s*([\d.]+)", content)
        if model and cost:
            inventory[provider][model] = float(cost.group(1))
    return inventory


def models_payload(policy_path: Path, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    current = now or dt.datetime.now(dt.timezone.utc)
    table = load_prices(policy_path)
    inventory = playbook_model_inventory(policy_path)
    cache = read_optional_json(codex_home() / "models_cache.json")
    cached = cache.get("models", []) if isinstance(cache, dict) else []
    for entry in cached if isinstance(cached, list) else []:
        name = entry.get("slug") or entry.get("id") if isinstance(entry, dict) else None
        if isinstance(name, str):
            inventory.setdefault("codex", {}).setdefault(name, None)
    agy = cached_agy_models(policy_path)
    available_agy = {entry["id"]: entry.get("name") for entry in agy["models"]} if agy else {}
    for name in available_agy:
        inventory.setdefault("agy", {}).setdefault(name, None)
    for key in table["models"]:
        provider, model = key.split("/", 1)
        inventory.setdefault(provider, {}).setdefault(model, None)
    providers = {}
    for provider in dict.fromkeys((*BUILTIN_PROVIDERS, *inventory)):
        known = inventory.get(provider, {})
        scores = sorted({entry["input"] + entry["output"] for key, entry in table["models"].items()
                         if key.split("/", 1)[0] == provider})
        models = []
        for model, multiplier in sorted(known.items()):
            price = table["models"].get(f"{provider}/{model}")
            rank = None
            if price:
                score = price["input"] + price["output"]
                index = scores.index(score)
                rank = PRICE_RANKS[min(len(PRICE_RANKS)-1, index * len(PRICE_RANKS) // len(scores))]
            if multiplier is not None:
                rank = "low" if multiplier <= CLI_COST_LOW else "high" if multiplier >= CLI_COST_HIGH else "mid"
            models.append({"model": model, "input": price["input"] if price else None,
                "output": price["output"] if price else None, "cacheRead": price.get("cacheRead") if price else None,
                "cacheWrite": price.get("cacheWrite") if price else None, "rank": rank,
                "costMultiplier": multiplier, "asOf": price["asOf"] if price else None,
                "stale": (current.date() - dt.date.fromisoformat(price["asOf"])).days > PRICE_STALE_DAYS if price else False,
                "missing": price is None, "source": price["source"] if price else None})
            if provider == "agy" and agy:
                models[-1].update(available=model in available_agy, displayName=available_agy.get(model),
                                  quotaGroup="gemini" if model.startswith(AGY_FIRST_PARTY_PREFIXES) else "3p")
        providers[provider] = {"billing": table["billing"].get(provider), "models": models}
        if provider == "agy":
            providers[provider]["discovered"] = (
                {"observedAt": agy.get("observedAt"), "source": agy.get("source"), "count": len(available_agy)}
                if agy else None)
    return {"version": 1, "currency": table["currency"], "unit": table["unit"],
            "overridePath": table["overridePath"], "providers": providers}


def preview_usage_cost(workers: Sequence[Dict[str, Any]], policy_path: Path) -> Dict[str, Any]:
    table = load_prices(policy_path)
    usage = usage_payload(policy_path, refresh=False)
    warnings = []
    estimates = []
    listed_agy = cached_agy_models(policy_path)
    limits = recent_provider_limits(policy_path)
    for worker in workers:
        provider = worker["provider"]
        blocked = [tool for tool in worker.get("requires") or [] if tool in limits.get(provider, {})]
        if blocked:
            warnings.append(f"{worker['id']}: {provider} could not reach {', '.join(blocked)} in a recent run "
                            f"({limits[provider][blocked[0]]['evidence'][:100]}); fix that or route this unit to another provider")
        if provider == "agy" and worker.get("model") and listed_agy and worker["model"] not in {
                entry["id"] for entry in listed_agy["models"]}:
            warnings.append(f"{worker['id']}: agy model {worker['model']} is not in the last `agy models` list; "
                            "run `models --refresh-agy` or pick a listed slug")
        price = table["models"].get(f"{provider}/{worker['model']}")
        estimates.append({"listPriceEstimateUsd": round(worker["estimatedPromptTokens"] * price["input"] / TOKENS_PER_MILLION, 8) if price else None,
                          "listPriceAsOf": price["asOf"] if price else None})
        reading = usage["providers"].get(provider, {})
        low_windows = [name for name in worker_windows(worker) if name in reading.get("windows", {}) and reading["windows"][name]["low"]]
        if not low_windows:
            continue
        name = max(low_windows, key=lambda name: reading["windows"][name]["usedPercent"])
        window = reading["windows"][name]
        reset = timestamp(window["resetsAt"]).astimezone().strftime("%H:%M")
        warning = f"{worker['id']}: {provider} is at {window['usedPercent']:g}% of its {name} window (resets {reset})"
        alternatives = [(other, max((entry["windows"][key]["usedPercent"] for key in MAIN_QUOTA_WINDOWS if key in entry["windows"]), default=0))
                        for other, entry in usage["providers"].items() if other != provider and not entry["missing"]
                        and not entry["low"] and not entry["stale"]]
        if window["blocked"]:
            warning += f", past the {usage['stopAt']:g}% stop line, so run refuses it; ask the user"
        if alternatives:
            other, percent = min(alternatives, key=lambda item: item[1])
            warning += f"; consider {other} at {percent:g}%"
        if reading["stale"]:
            warning += "; reading is stale"
        warnings.append(warning)
    forecast, forecast_warnings = quota_forecast(workers, policy_path, usage)
    values = [entry["listPriceEstimateUsd"] for entry in estimates]
    return {"workers": estimates, "warnings": warnings + forecast_warnings, "quotaForecast": forecast,
        "total": round(sum(values), 8) if values and all(value is not None for value in values) else None,
        "asOf": sorted({entry["listPriceAsOf"] for entry in estimates if entry["listPriceAsOf"]}),
        "label": "Standard short-context API list-price estimate for prompt input only; excludes output, cache and provider-side context; not CLI-reported cost"}


def normalized_strategy(value: Any, label: str) -> str:
    strategy = require_string(value, label).lower()
    strategy = STRATEGY_ALIASES.get(strategy, strategy)
    if strategy not in STRATEGIES:
        raise PlanError(f"{label} must be one of {', '.join(STRATEGIES)}")
    return strategy


def validate_provider_list(value: Any, label: str, *, allow_empty: bool) -> List[str]:
    if not isinstance(value, list):
        raise PlanError(f"{label} must be an array")
    providers: List[str] = []
    for raw in value:
        provider = require_string(raw, label).lower()
        provider = PROVIDER_ALIASES.get(provider, provider)
        if provider not in BUILTIN_PROVIDERS:
            raise PlanError(f"{label} contains unsupported provider {provider}")
        if provider not in providers:
            providers.append(provider)
    if not allow_empty and not providers:
        raise PlanError(f"{label} must contain at least one provider")
    return providers


def validate_budget(raw: Any, label: str) -> Dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PlanError(f"{label} must be an object")
    unknown = set(raw) - set(BUDGET_FIELDS)
    if unknown:
        raise PlanError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
    budget: Dict[str, Any] = {}
    max_calls = raw.get("maxCalls")
    if max_calls is not None:
        if not isinstance(max_calls, int) or isinstance(max_calls, bool):
            raise PlanError(f"{label}.maxCalls must be an integer")
        if not 1 <= max_calls <= MAX_BUDGET_CALLS:
            raise PlanError(f"{label}.maxCalls must be between 1 and {MAX_BUDGET_CALLS}")
        budget["maxCalls"] = max_calls
    max_wall = raw.get("maxWallSeconds")
    if max_wall is not None:
        if not isinstance(max_wall, int) or isinstance(max_wall, bool):
            raise PlanError(f"{label}.maxWallSeconds must be an integer")
        if not 1 <= max_wall <= 86400:
            raise PlanError(f"{label}.maxWallSeconds must be between 1 and 86400")
        budget["maxWallSeconds"] = max_wall
    max_tokens = raw.get("maxEstimatedPromptTokens")
    if max_tokens is not None:
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 1:
            raise PlanError(f"{label}.maxEstimatedPromptTokens must be a positive integer")
        budget["maxEstimatedPromptTokens"] = max_tokens
    max_cost = raw.get("maxReportedCostUsd")
    if max_cost is not None:
        if not isinstance(max_cost, (int, float)) or isinstance(max_cost, bool) or max_cost <= 0:
            raise PlanError(f"{label}.maxReportedCostUsd must be a positive number")
        budget["maxReportedCostUsd"] = max_cost
    max_reported = raw.get("maxReportedTokens")
    if max_reported is not None:
        if not isinstance(max_reported, int) or isinstance(max_reported, bool) or max_reported < 1:
            raise PlanError(f"{label}.maxReportedTokens must be a positive integer")
        budget["maxReportedTokens"] = max_reported
    return budget


def estimated_prompt_tokens(text: str) -> int:
    """Prompt-only chars/4 heuristic; provider-side context is additional and not estimable."""
    return max(1, -(-len(text) // 4))


RAW_TOKEN_PARTS = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def normalized_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    if not any(key in usage for key in TOKEN_PARTS + RAW_TOKEN_PARTS):
        return dict(usage)
    for key in TOKEN_PARTS + RAW_TOKEN_PARTS:
        if key not in usage:
            continue
        value = number(usage[key])
        if value is None or not math.isfinite(value) or value < 0 or int(value) != value:
            raise PlanError(f"usage.{key} must be a nonnegative integer")
    if any(key in usage for key in TOKEN_PARTS):
        return {key: int(usage.get(key, 0)) for key in TOKEN_PARTS}
    if "cache_read_tokens" in usage or "thinking_tokens" in usage:
        return agy_usage(usage)
    cached = int(usage.get("cached_input_tokens", 0))
    uncached = int(usage.get("input_tokens", 0)) - cached
    if uncached < 0:
        raise PlanError("usage.cached_input_tokens exceeds input_tokens")
    return {
        "inputTokens": uncached,
        "cacheReadTokens": int(usage.get("cache_read_input_tokens", cached)),
        "cacheWriteTokens": int(usage.get("cache_creation_input_tokens", 0)),
        "outputTokens": int(usage.get("output_tokens", 0)),
    }


def agy_usage(usage: Dict[str, Any]) -> Dict[str, Any]:
    """Antigravity JSON: input, output, thinking and cache_read tokens, plus total_tokens."""
    values = {}
    for key in ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens"):
        value = number(usage.get(key, 0))
        if value is None or not math.isfinite(value) or value < 0 or int(value) != value:
            raise PlanError(f"usage.{key} must be a nonnegative integer")
        values[key] = int(value)
    cached = values["cache_read_tokens"]
    output = values["output_tokens"] + values["thinking_tokens"]
    # Gemini counts cached tokens inside the prompt; total_tokens tells which convention was used.
    separate = values["total_tokens"] and values["total_tokens"] == values["input_tokens"] + cached + output
    uncached = values["input_tokens"] if separate or cached > values["input_tokens"] else values["input_tokens"] - cached
    return {"inputTokens": uncached, "cacheReadTokens": cached, "cacheWriteTokens": 0, "outputTokens": output}


def reported_total_tokens(usage: Any) -> Optional[int]:
    if not isinstance(usage, dict) or not usage:
        return None
    if any(key in usage for key in TOKEN_PARTS + ("input_tokens", "output_tokens", "cached_input_tokens",
                                               "cache_creation_input_tokens", "cache_read_input_tokens")):
        parts = normalized_usage(usage)
        return parts["inputTokens"] + parts["cacheWriteTokens"] + parts["outputTokens"]
    for key in ("total_tokens", "totalTokens"):
        value = number(usage.get(key))
        if value is not None:
            return int(value)
    return None


def validate_model_tiers(raw: Any, label: str) -> Dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PlanError(f"{label} must be an object")
    unknown = set(raw) - set(MODEL_TIER_KEYS)
    if unknown:
        raise PlanError(f"{label} has unknown tiers: {', '.join(sorted(unknown))}")
    tiers: Dict[str, Any] = {}
    for tier, mapping in raw.items():
        if not isinstance(mapping, dict):
            raise PlanError(f"{label}.{tier} must be an object")
        entries: Dict[str, Any] = {}
        for raw_provider, spec in mapping.items():
            provider = PROVIDER_ALIASES.get(str(raw_provider).lower(), str(raw_provider).lower())
            if provider not in BUILTIN_PROVIDERS:
                raise PlanError(f"{label}.{tier} contains unsupported provider {provider}")
            if not isinstance(spec, dict):
                raise PlanError(f"{label}.{tier}.{provider} must be an object")
            unknown_spec = set(spec) - {"model", "effort"}
            if unknown_spec:
                raise PlanError(
                    f"{label}.{tier}.{provider} has unknown fields: {', '.join(sorted(unknown_spec))}"
                )
            model = optional_name(spec.get("model"), f"{label}.{tier}.{provider}.model")
            effort = optional_name(spec.get("effort"), f"{label}.{tier}.{provider}.effort")
            if not model and not effort:
                raise PlanError(f"{label}.{tier}.{provider} must set model or effort")
            entries[provider] = {
                key: value for key, value in (("model", model), ("effort", effort)) if value
            }
        if entries:
            tiers[tier] = entries
    return tiers


def resolve_model_tier(
    worker: Dict[str, Any], policy: Dict[str, Any], settings: Dict[str, Any],
    policy_path: Optional[Path] = None,
) -> Dict[str, Any]:
    tier = worker["tier"]
    provider = worker["provider"]
    spec = {
        **settings["tiers"].get(tier, {}).get(provider, {}),
        **policy["modelTiers"].get(tier, {}).get(provider, {}),
        **{key: worker[key] for key in ("model", "effort") if worker[key]},
    }
    model = spec.get("model")
    parts = ", ".join(f"{key} {value}" for key, value in spec.items())
    note = f"tier {tier} on {provider}: {parts}" if parts else f"tier {tier}: no model configured for {provider}"
    if provider == "agy" and model:
        agy = cached_agy_models(policy_path or default_policy_path())
        if agy is not None:
            listed = [entry["id"] for entry in agy["models"]]
            if model not in listed:
                replacement = closest_agy_model(model, listed)
                if replacement is not None:
                    note = f"agy model {model} is not available; using {replacement} (run models --refresh-agy to update)"
                    model = replacement
    return {**worker, "model": model, "effort": spec.get("effort"), "modelNote": note}


def validate_trust(raw: Any) -> Dict[str, Any]:
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - {"allowUnsafe", "cwdRoots", "workerEnv", "worktreeRecipes"}:
        raise PlanError("policy.trust must be an object with allowUnsafe, cwdRoots, workerEnv and worktreeRecipes only")
    unsafe = raw.get("allowUnsafe", False)
    if type(unsafe) is not bool:
        raise PlanError("policy.trust.allowUnsafe must be a boolean")
    roots, environment = raw.get("cwdRoots", []), raw.get("workerEnv", [])
    if not isinstance(roots, list) or any(not isinstance(root, str) or not root.strip()
            or not Path(root).expanduser().is_absolute() for root in roots):
        raise PlanError("policy.trust.cwdRoots must list absolute directory paths")
    if not isinstance(environment, list) or any(not isinstance(name, str)
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None for name in environment):
        raise PlanError("policy.trust.workerEnv must list environment variable names")
    recipes = raw.get("worktreeRecipes", {})
    if not isinstance(recipes, dict):
        raise PlanError("policy.trust.worktreeRecipes must be an object mapping recipe paths to SHA-256 hashes")
    normalized_recipes: Dict[str, str] = {}
    for recipe_key, digest in recipes.items():
        if not isinstance(recipe_key, str) or not recipe_key.strip() or not Path(recipe_key).expanduser().is_absolute():
            raise PlanError("policy.trust.worktreeRecipes keys must be absolute recipe file paths")
        if not isinstance(digest, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", digest.strip()):
            raise PlanError(f"policy.trust.worktreeRecipes[{recipe_key!r}] must be a SHA-256 hex digest")
        normalized_recipes[str(Path(recipe_key).expanduser().resolve())] = digest.strip().lower().removeprefix("sha256:")
    result = {
        "allowUnsafe": unsafe,
        "cwdRoots": [str(Path(root).expanduser().resolve()) for root in roots],
        "workerEnv": list(dict.fromkeys(environment)),
    }
    if "worktreeRecipes" in raw:
        result["worktreeRecipes"] = normalized_recipes
    return result


def validate_policy(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise PlanError("policy must be a JSON object")
    unknown = set(raw) - (set(DEFAULT_POLICY) | {"leadProvider"})
    if unknown:
        raise PlanError(f"unknown policy fields: {', '.join(sorted(unknown))}")
    if raw.get("version", POLICY_VERSION) != POLICY_VERSION:
        raise PlanError(f"policy.version must be {POLICY_VERSION}")
    if "leadProvider" in raw and raw["leadProvider"] not in BUILTIN_PROVIDERS:
        raise PlanError("policy.leadProvider must be a built-in provider name")
    onboarded = raw.get("onboarded", False)
    if not isinstance(onboarded, bool):
        raise PlanError("policy.onboarded must be a boolean")
    backend = raw.get("backend", DEFAULT_POLICY["backend"])
    if backend not in ("auto", "skill", "mcp"):
        raise PlanError("policy.backend must be auto, skill or mcp")
    provider_switch = raw.get("providerSwitch", DEFAULT_POLICY["providerSwitch"])
    if provider_switch not in ("ask", "automatic", "never"):
        raise PlanError("policy.providerSwitch must be ask, automatic or never")
    agent_guard = raw.get("agentGuard", DEFAULT_POLICY["agentGuard"])
    if agent_guard not in AGENT_GUARD_MODES:
        raise PlanError("policy.agentGuard must be " + ", ".join(AGENT_GUARD_MODES))
    spare_lead = raw.get("spareLead", DEFAULT_POLICY["spareLead"])
    if not isinstance(spare_lead, bool):
        raise PlanError("policy.spareLead must be a boolean")
    lead_context_warn = raw.get("leadContextWarnTokens", DEFAULT_POLICY["leadContextWarnTokens"])
    if not isinstance(lead_context_warn, int) or isinstance(lead_context_warn, bool) or lead_context_warn < 0:
        raise PlanError("policy.leadContextWarnTokens must be a nonnegative integer")
    lead_edit_guard = raw.get("leadEditGuard", DEFAULT_POLICY["leadEditGuard"])
    if lead_edit_guard not in LEAD_EDIT_GUARD_MODES:
        raise PlanError("policy.leadEditGuard must be " + ", ".join(LEAD_EDIT_GUARD_MODES))
    max_workers = raw.get("maxWorkers", DEFAULT_POLICY["maxWorkers"])
    max_concurrent = raw.get("maxConcurrent", DEFAULT_POLICY["maxConcurrent"])
    for label, value in (("maxWorkers", max_workers), ("maxConcurrent", max_concurrent)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_WORKERS:
            raise PlanError(f"policy.{label} must be between 1 and {MAX_WORKERS}")
    return {
        "version": POLICY_VERSION,
        "onboarded": onboarded,
        "backend": backend,
        "defaultStrategy": normalized_strategy(
            raw.get("defaultStrategy", DEFAULT_POLICY["defaultStrategy"]),
            "policy.defaultStrategy",
        ),
        "providerSwitch": provider_switch,
        **({"leadProvider": raw["leadProvider"]} if "leadProvider" in raw else {}),
        "agentGuard": agent_guard,
        "spareLead": spare_lead,
        "leadContextWarnTokens": lead_context_warn,
        "leadEditGuard": lead_edit_guard,
        "providerOrder": validate_provider_list(
            raw.get("providerOrder", DEFAULT_POLICY["providerOrder"]),
            "policy.providerOrder",
            allow_empty=False,
        ),
        "conserveProviders": validate_provider_list(
            raw.get("conserveProviders", DEFAULT_POLICY["conserveProviders"]),
            "policy.conserveProviders",
            allow_empty=True,
        ),
        "maxWorkers": max_workers,
        "maxConcurrent": max_concurrent,
        "budget": validate_budget(raw.get("budget"), "policy.budget"),
        "modelTiers": validate_model_tiers(raw.get("modelTiers"), "policy.modelTiers"),
        "trust": validate_trust(raw.get("trust")),
    }


def load_policy(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return copy.deepcopy(DEFAULT_POLICY)
    return validate_policy(read_json(path))


def save_policy(path: Path, policy: Dict[str, Any]) -> None:
    atomic_write_json(path, validate_policy(policy))


def available_builtin_providers() -> List[str]:
    commands = {"agy": "agy"}
    return [
        provider
        for provider in BUILTIN_PROVIDERS
        if find_executable(commands.get(provider, provider)) is not None
    ]


def routing_candidates(
    worker: Dict[str, Any], policy: Dict[str, Any], usage: Optional[dict] = None,
) -> List[str]:
    """Providers the router may pick for this worker, role providers first."""
    available = available_builtin_providers()
    conserved = set(policy["conserveProviders"])
    monthly = set((usage or {}).get("monthlyBlocked", []))
    read_only = worker.get("mode") == "read-only"
    candidates = [
        provider
        for provider in policy["providerOrder"]
        if provider in available
        and provider not in conserved
        and provider not in monthly
        and (not read_only or PROVIDER_CAPABILITIES[provider]["readOnly"])
    ]
    role_order = [provider for provider in worker.get("roleProviders") or [] if provider in candidates]
    return [*role_order, *(provider for provider in candidates if provider not in role_order)]


def choose_provider(
    requested: str, worker: Dict[str, Any], policy: Dict[str, Any],
    usage: Optional[dict] = None, lead: Optional[str] = None,
) -> str:
    if requested == "custom":
        return requested
    conserved = set(policy["conserveProviders"])
    read_only = worker.get("mode") == "read-only"
    candidates = routing_candidates(worker, policy, usage)
    if worker.get("resume") and requested == "auto":
        raise PlanError(
            f"worker {worker['id']} must name the provider that owns its resumed session"
        )
    if requested == "auto":
        if worker.get("model") or worker.get("effort"):
            raise PlanError(f"worker {worker['id']} cannot combine provider auto with model or effort")
        if not candidates:
            needed = "read-only " if read_only else ""
            raise PlanError(f"no unconserved built-in provider can run a {needed}worker")
        if usage is not None:
            first_choice, last_resort = routing.spare_lead_choices(policy, lead, worker.get("roleProviders") or ())
            provider, reason, _ = routing.pick_provider(
                candidates, usage, first_choice, policy["providerOrder"], last_resort=last_resort
            )
            worker["routingReason"] = reason
            if provider is None:
                raise PlanError(reason)
            return provider
        return candidates[0]
    if requested not in conserved:
        return requested
    switch = policy["providerSwitch"]
    if switch == "never":
        return requested
    if switch == "ask":
        raise PlanError(
            f"provider {requested} is marked for conservation; choose another provider or enable automatic switching"
        )
    alternatives = [provider for provider in candidates if provider != requested]
    if not alternatives:
        raise PlanError(f"no available provider can replace conserved provider {requested}")
    if worker.get("model") or worker.get("effort") or worker.get("resume"):
        raise PlanError(
            f"worker {worker['id']} pins provider-specific state and cannot switch automatically"
        )
    return alternatives[0]


def infer_strategy(workers: Sequence[Dict[str, Any]]) -> Tuple[str, str]:
    if len(workers) == 1:
        if workers[0].get("resume"):
            return "rescue", "one resumed worker session"
        return "economy", "one new worker"
    if all(worker["mode"] == "read-only" for worker in workers):
        return "research", f"{len(workers)} read-only workers"
    writers = [worker for worker in workers if worker["mode"] == "write"]
    if len(writers) >= 2 and all(worker["isolate"] for worker in writers):
        return "parallel", f"{len(writers)} isolated writers"
    return "balanced", "mixed modes or a non-isolated writer"


def enforce_strategy(
    requested: str,
    workers: Sequence[Dict[str, Any]],
    requested_concurrency: Optional[int],
    policy: Dict[str, Any],
) -> Tuple[str, int]:
    strategy = infer_strategy(workers)[0] if requested == "auto" else requested
    rules = STRATEGIES[strategy]
    max_workers = min(rules["maxWorkers"], policy["maxWorkers"])
    if len(workers) > max_workers:
        raise PlanError(f"strategy {strategy} allows at most {max_workers} workers")
    if strategy == "research" and any(worker["mode"] != "read-only" for worker in workers):
        raise PlanError("strategy research accepts read-only workers only")
    if strategy == "parallel" and any(
        worker["mode"] == "write" and not worker["isolate"] for worker in workers
    ):
        raise PlanError("strategy parallel requires every writer to use isolate: true")
    if strategy == "rescue" and (len(workers) != 1 or not workers[0].get("resume")):
        raise PlanError("strategy rescue requires exactly one worker with resume")
    concurrency = requested_concurrency or rules["maxConcurrent"]
    concurrency = min(concurrency, rules["maxConcurrent"], policy["maxConcurrent"])
    return strategy, concurrency


def require_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{label} must be a non-empty string")
    return value.strip()


def optional_name(value: Any, label: str) -> Optional[str]:
    if value is None:
        return None
    text = require_string(value, label)
    if not SAFE_NAME_PATTERN.fullmatch(text) or text.startswith("-"):
        raise PlanError(f"{label} contains unsafe characters")
    return text


def optional_note(value: Any, label: str, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(require_string(value, label).split())
    if len(text) > limit:
        raise PlanError(f"{label} must be at most {limit} characters")
    return text


def normalized_provider(value: Any) -> str:
    provider = require_string(value, "worker.provider").lower()
    provider = PROVIDER_ALIASES.get(provider, provider)
    if provider not in ("auto", "freellmapi") and provider not in PROVIDER_CAPABILITIES:
        raise PlanError(f"unsupported provider {provider}; use provider custom for another CLI")
    return provider


def validate_path_patterns(value: Any, label: str) -> List[str]:
    if not isinstance(value, list):
        raise PlanError(f"{label} must be an array of repository-relative patterns")
    patterns = []
    for entry in value:
        text = require_string(entry, label).replace("\\", "/")
        if text.startswith("/") or re.match(r"^[A-Za-z]:", text) or any(part == ".." for part in text.split("/")):
            raise PlanError(f"{label} entries must be repository-relative patterns, not {text!r}")
        patterns.append(text.rstrip("/") + ("/**" if text.endswith("/") else ""))
    return patterns


def validate_path_guard(item: Dict[str, Any], worker_id: str, mode: str, isolate: bool) -> Optional[Dict[str, Any]]:
    if "allowedPaths" not in item and "forbiddenPaths" not in item:
        return None
    label = f"worker {worker_id}"
    if mode != "write" or not isolate:
        raise PlanError(f"{label} allowedPaths and forbiddenPaths need mode write with isolate: true")
    allowed = validate_path_patterns(item["allowedPaths"], f"{label}.allowedPaths") if "allowedPaths" in item else None
    if allowed is not None and not allowed:
        raise PlanError(f"{label}.allowedPaths must name at least one path")
    if "forbiddenPaths" in item:
        forbidden = validate_path_patterns(item["forbiddenPaths"], f"{label}.forbiddenPaths")
        frozen: List[str] = []
    else:
        literal = {pattern for pattern in allowed or [] if not any(char in pattern for char in "*?[")}
        forbidden = [pattern for pattern in DEFAULT_FORBIDDEN_PATHS if pattern not in literal]
        frozen = list(DEFAULT_FROZEN_PATHS)
    return {"allowed": allowed, "forbidden": forbidden, "frozen": frozen, "literalAllowed": sorted(
        pattern for pattern in allowed or [] if not any(char in pattern for char in "*?["))}


def command_line(parts: Sequence[str]) -> str:
    """The exact string an agent types for a command; agy permission rules match it literally."""
    return " ".join(f'"{part}"' if re.search(r'[\s|&<>^%!;]', part) or not part else part for part in parts)


# A backslash path typed into JSON or a shell string turns "\a", "\b", "\f", "\t", "\v" or "\r" into a
# control character. Map each one back to the backslash and letter it came from.
CONTROL_CHARACTER_ESCAPES = {"\a": "a", "\b": "b", "\f": "f", "\t": "t", "\v": "v", "\r": "r"}
# Lowercase folders that only ever start a file path, never a PHP namespace or a test filter.
PATH_FOLDERS = ("vendor", "node_modules", "storage", "bin", "scripts", "tools", ".venv", "venv")


def normalize_allowed_command(command: str, label: str) -> str:
    """The exact command string agy is allowed to run, with Windows file paths in forward slashes.

    agy matches allow rules literally, and a backslash inside the rule or the generated settings
    can be read as an escape, so file paths are written with "/". PHP, Node, Python and Composer
    all accept forward slashes on Windows. Backslashes that are not file paths, such as a
    namespaced --filter, stay as written.
    """
    restored = "".join(f"\\{CONTROL_CHARACTER_ESCAPES[char]}" if char in CONTROL_CHARACTER_ESCAPES else char
                       for char in command.strip())
    if any(ord(char) < 32 or ord(char) == 127 for char in restored):
        raise PlanError(f"{label} contains a control character; write it on one line with forward slashes in paths")

    def path_like(token: str) -> bool:
        bare = token.strip("\"'")
        if "\\" not in bare:
            return False
        first = bare.split("\\", 1)[0]
        return bool(re.match(r"^(?:[A-Za-z]:|\.{1,2})$", first) or first in PATH_FOLDERS
                    or re.search(r"\.[A-Za-z0-9]{1,5}$", bare))

    return " ".join(token.replace("\\", "/") if path_like(token) else token for token in restored.split(" "))


def project_commands(cwd: Path) -> List[str]:
    """Exact check commands for the project in cwd, read from its manifests; nothing is installed or run.

    agy allows only exact command strings, so these cover the usual whole-suite checks. A unit that
    needs a filtered run gets that exact command from its acceptance or allowCommands.
    """
    root = checkout_root(cwd) or cwd
    commands: List[str] = []

    def exists(*names: str) -> bool:
        return any((root / name).exists() for name in names)

    def manifest(name: str) -> Dict[str, Any]:
        value = read_optional_json(root / name)
        return value if isinstance(value, dict) else {}

    composer = manifest("composer.json")
    if composer or exists("artisan"):
        packages = {**(composer.get("require") or {}), **(composer.get("require-dev") or {})}
        commands.append("php -v")
        if exists("artisan"):
            commands += ["php artisan --version", "php artisan test", "php artisan test --compact",
                         "php artisan test --parallel"]
        if exists("vendor/bin/pest") or "pestphp/pest" in packages:
            commands.append("php vendor/bin/pest")
        if exists("vendor/bin/phpunit") or "phpunit/phpunit" in packages:
            commands.append("php vendor/bin/phpunit")
        if exists("vendor/bin/pint") or "laravel/pint" in packages:
            commands += ["php vendor/bin/pint --test", "php vendor/bin/pint --dirty"]
        if exists("vendor/bin/phpstan") or "phpstan/phpstan" in packages or "larastan/larastan" in packages:
            commands.append("php vendor/bin/phpstan analyse")
        scripts = composer.get("scripts") or {}
        commands += [f"composer {name}" for name in ("test", "lint", "analyse", "check") if name in scripts]
    package = manifest("package.json")
    if package:
        manager = ("pnpm" if exists("pnpm-lock.yaml") else "yarn" if exists("yarn.lock")
                   else "bun" if exists("bun.lockb", "bun.lock") else "npm")
        commands.append("node -v")
        scripts = package.get("scripts") or {}
        for name in ("test", "lint", "typecheck", "type-check", "check", "build", "format:check"):
            if name in scripts:
                commands.append(f"{manager} run {name}")
        if "test" in scripts and manager == "npm":
            commands.append("npm test")
    if exists("pytest.ini", "conftest.py", "tox.ini") or (exists("pyproject.toml") and exists("tests")):
        commands.append("python -m pytest")
    if exists("go.mod"):
        commands += ["go test ./...", "go vet ./..."]
    if exists("Cargo.toml"):
        commands += ["cargo test", "cargo check"]
    return list(dict.fromkeys(commands))


GRAPHIFY_HINT = (
    "## Code map\n\n"
    "This repository has a graphify knowledge graph. Before broad searches or reading many files, "
    'run graphify query "<question>" (or graphify explain "<name>" / graphify path "<A>" "<B>"); '
    "read raw files only for the lines it points to."
)


def has_graphify(cwd: Path, worker: Optional[Mapping[str, Any]] = None) -> bool:
    candidates = [cwd]
    if worker and worker.get("cwd"):
        worker_cwd = Path(worker["cwd"])
        if worker_cwd not in candidates:
            candidates.append(worker_cwd)
    for path in candidates:
        root = checkout_root(path) or path
        if (root / "graphify-out" / "graph.json").is_file() or (path / "graphify-out" / "graph.json").is_file():
            return True
    return False


def graphify_task(worker: Dict[str, Any], cwd: Path) -> Optional[str]:
    """Append the graphify code-map hint when the repository has a graph and the worker can run it."""
    if worker["provider"] == "agy" and worker["mode"] == "read-only":
        return None
    if "graphify" in worker["task"].lower():
        return None
    if not has_graphify(cwd, worker):
        return None
    return f"{worker['task'].rstrip()}\n\n{GRAPHIFY_HINT}\n"


def merged_allow_commands(worker: Dict[str, Any], cwd: Path) -> List[str]:
    """The commands a headless agy writer may run: the plan's list, or the project's checks when it names none."""
    commands = list(worker.get("allowCommands") or [])
    if not worker.get("allowCommandsExplicit"):
        commands += project_commands(cwd)
    if has_graphify(cwd, worker):
        commands.append("graphify")
    return list(dict.fromkeys(commands))


def validate_command(raw: Dict[str, Any], label: str) -> Tuple[str, List[str]]:
    command = require_string(raw.get("command"), f"{label}.command")
    args = raw.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise PlanError(f"{label}.args must be an array of strings")
    if runs_through_cmd(command, args):
        unsafe = [arg for arg in args if BATCH_UNSAFE.search(arg)]
        if unsafe:
            raise PlanError(
                f"{label}: cmd.exe would treat {unsafe[0]!r} as shell syntax (| & < > ^ % ! or quotes); "
                "call the real program instead, e.g. php with [\"artisan\", \"test\", \"--filter\", \"A|B\"]"
            )
    return command, args


def validate_prepare(raw: Any, label: str, max_commands: int = MAX_PREPARE_COMMANDS) -> List[Dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > max_commands:
        raise PlanError(f"{label} must be an array of at most {max_commands} commands")
    steps = []
    for index, item in enumerate(raw):
        entry = f"{label}[{index}]"
        if not isinstance(item, dict):
            raise PlanError(f"{entry} must be an object with command and args")
        unknown = set(item) - {"command", "args", "timeoutSeconds"}
        if unknown:
            raise PlanError(f"{entry} has unknown fields: {', '.join(sorted(unknown))}")
        command, args = validate_command(item, entry)
        timeout = item.get("timeoutSeconds", DEFAULT_PREPARE_TIMEOUT)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 3600:
            raise PlanError(f"{entry}.timeoutSeconds must be between 1 and 3600")
        steps.append({"command": command, "args": args, "timeoutSeconds": timeout})
    return steps


def validate_acceptance(raw: Any, worker_id: str, mode: str) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    label = f"worker {worker_id}.acceptance"
    if not isinstance(raw, dict):
        raise PlanError(f"{label} must be an object with command and args")
    unknown = set(raw) - {"command", "args", "cwd", "timeoutSeconds", "prepare", "lock"}
    if unknown:
        raise PlanError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
    if mode != "write":
        raise PlanError(f"{label} needs mode write; a read-only worker leaves nothing to verify")
    command, args = validate_command(raw, label)
    cwd = raw.get("cwd")
    if cwd is not None:
        cwd = validate_relative_path(cwd, f"{label}.cwd")
    timeout = raw.get("timeoutSeconds", DEFAULT_ACCEPTANCE_TIMEOUT)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
        raise PlanError(f"{label}.timeoutSeconds must be between 1 and 86400")
    acceptance = {"command": command, "args": args, "cwd": cwd, "timeoutSeconds": timeout}
    if "lock" in raw:
        if not isinstance(raw["lock"], str) or not raw["lock"].strip():
            raise PlanError(f"{label}.lock must be a non-empty string")
        acceptance["lock"] = raw["lock"]
    prepare = validate_prepare(raw.get("prepare", []), f"{label}.prepare")
    if prepare:
        acceptance["prepare"] = prepare
    return acceptance


def validate_review_diff(raw: Any, worker_id: str, mode: str) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    label = f"worker {worker_id}.reviewDiff"
    if mode != "read-only":
        raise PlanError(f"worker {worker_id} reviewDiff needs mode read-only")
    if not isinstance(raw, dict):
        raise PlanError(f"{label} must be an object with base and optional paths")
    unknown = set(raw) - {"base", "paths"}
    if unknown:
        raise PlanError(f"{label} has unknown fields: {', '.join(sorted(unknown))}")
    base = raw.get("base")
    if not isinstance(base, str) or not base or base.startswith("-") or re.search(r"[\s\x00]", base):
        raise PlanError(f"{label}.base must be a git ref without spaces that does not start with -")
    paths = raw.get("paths", [])
    if not isinstance(paths, list):
        raise PlanError(f"{label}.paths must be an array")
    return {"base": base, "paths": [validate_relative_path(value, f"{label}.paths") for value in paths]}


def argument_length(text: str) -> int:
    """The room a prompt takes as one process argument: quoted characters on Windows, bytes elsewhere."""
    if os.name == "nt":
        return len(subprocess.list2cmdline([text]))
    return len(text.encode("utf-8"))


def review_diff_task(worker: Dict[str, Any], cwd: Path, worker_dir: Path) -> str:
    """The worker's task with the diff it reviews attached, so that it needs no shell to read it."""
    base, paths = worker["reviewDiff"]["base"], worker["reviewDiff"]["paths"]
    options = ["--no-color", "--no-ext-diff", "--no-textconv", base, "--", *paths]
    try:
        raw = run_git(cwd, ["diff", *options])
        stat = run_git(cwd, ["diff", "--stat", *options]).decode("utf-8", errors="replace")
    except PlanError as error:
        raise PlanError(f"reviewDiff cannot diff against base {base!r}: {error}") from error
    full_path = worker_dir / "review.diff"
    full_path.write_bytes(raw)
    diff = raw.decode("utf-8", errors="replace")
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", stat + diff))])

    def block(language: str, text: str) -> str:
        separator = "" if not text or text.endswith("\n") else "\n"
        return f"{fence}{language}\n{text}{separator}{fence}"

    def assemble(stat_text: str, diff_text: str, note: str) -> str:
        section = (f"## Diff under review\n\nBase: {base}. The runner computed this diff for you; "
                   f"you do not need a shell to read it.\n\n{block('', stat_text)}\n\n{block('diff', diff_text)}\n")
        return f"{worker['task'].rstrip()}\n\n{section}" + (f"\n{note}\n" if note else "")

    def truncated(length: int) -> str:
        return f"Diff truncated at {length} characters; ask the lead for the rest by path."

    cap = REVIEW_DIFF_MAX_CHARS
    task = assemble(stat, diff[:cap], truncated(cap) if len(diff) > cap else "")
    as_argument = worker["provider"] in ("agy", "kimi") or (
        worker["provider"] == "custom" and worker.get("promptTransport") == "argument")
    if not as_argument or argument_length(task) <= ARGUMENT_PROMPT_LIMIT:
        return task
    cap = min(cap, len(diff))
    while True:
        task = assemble(stat, diff[:cap], f"{truncated(cap)} The full diff is in the file {full_path}")
        excess = argument_length(task) - ARGUMENT_PROMPT_LIMIT
        if excess <= 0 or not (cap or stat):
            return task
        if cap:
            cap = max(0, cap - excess)
        else:
            stat = stat[:max(0, len(stat) - excess)]


def trust_remedy(directory: Path, alternative: str) -> str:
    return (f"the user (not the lead, which must not run it by itself) can add it to policy.trust.cwdRoots with "
            f'`orchestrate.py policy set --trust-cwd-root "{directory}"`, or {alternative}')


def repository_worktrees(root: Path) -> List[Path]:
    """Every worktree of the repository holding root; empty outside git."""
    try:
        listing = run_git(root, ["worktree", "list", "--porcelain"], timeout=30).decode("utf-8", errors="replace")
    except PlanError:
        return []
    found: List[Path] = []
    for block in listing.split("\n\n"):
        lines = block.strip().splitlines()
        # A bare entry is the git directory itself, and a prunable one no longer holds its checkout.
        if not lines or not lines[0].startswith("worktree ") or any(
            line == "bare" or line.split(" ", 1)[0] == "prunable" for line in lines[1:]
        ):
            continue
        found.append(Path(lines[0][len("worktree "):]).resolve())
    return found


def validate_attachments(
    raw: Any,
    worker_id: str,
    cwd: Path,
    isolate: bool,
    allowed_roots: Optional[Sequence[Path]] = None,
    explicit: bool = False,
) -> List[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise PlanError(f"worker {worker_id} attachments must be an array")
    if len(raw) > MAX_ATTACHMENTS:
        raise PlanError(f"worker {worker_id} attachments may contain at most {MAX_ATTACHMENTS} files")
    resolved: List[str] = []
    seen_names: Dict[str, Path] = {}
    for value in raw:
        text = require_string(value, f"worker {worker_id}.attachments")
        path = Path(text).expanduser()
        explicitly_absolute = path.is_absolute()
        if not explicitly_absolute:
            path = cwd / path
        path = path.resolve()
        if (allowed_roots is not None and not (explicit and explicitly_absolute)
                and not any(is_inside(path, root) for root in allowed_roots)):
            raise PlanError(
                f"worker {worker_id} attachment {path} is outside the allowed trust roots "
                f"(cwdRoots, plan directory, or orchestration folder: {', '.join(str(root) for root in allowed_roots)}); "
                + trust_remedy(path.parent, "move the file inside the checkout")
            )
        if not path.is_file():
            raise PlanError(f"worker {worker_id} attachment does not exist: {text}")
        size = path.stat().st_size
        if size > MAX_ATTACHMENT_BYTES:
            raise PlanError(f"worker {worker_id} attachment {path.name} exceeds 2 MB limit")
        if not isolate and size >= MAX_INLINE_ATTACHMENT_BYTES:
            raise PlanError(
                f"worker {worker_id} attachment {path.name} is {size} bytes; "
                f"non-isolated workers only inline attachments under 200 KB"
            )
        name = path.name
        key = name.casefold()
        if key in seen_names and seen_names[key] != path:
            raise PlanError(f"worker {worker_id} has duplicate attachment filename: {name}")
        if key not in seen_names:
            seen_names[key] = path
            resolved.append(str(path))
    return resolved


def validate_relative_path(value: Any, label: str) -> str:
    text = require_string(value, label).replace("\\", "/")
    path = Path(text)
    if any(character in text for character in UNSAFE_SEED_CHARACTERS) or path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise PlanError(f"{label} must be a safe relative path")
    return text


def load_task(worker: Dict[str, Any], plan_dir: Path, orchestration: Optional[Path] = None) -> str:
    inline = worker.get("task")
    task_file = worker.get("taskFile")
    if (inline is None) == (task_file is None):
        raise PlanError(f"worker {worker.get('id', '?')} must set exactly one of task or taskFile")
    if inline is not None:
        task = require_string(inline, "worker.task")
    else:
        path = Path(require_string(task_file, "worker.taskFile"))
        if not path.is_absolute():
            path = plan_dir / path
        path = path.resolve()
        roots = [plan_dir, *([orchestration] if orchestration is not None else [])]
        if not any(is_inside(path, root) for root in roots):
            raise PlanError(f"taskFile {path} escapes the plan directory or orchestration folder; copy the brief into one of them")
        try:
            task = path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise PlanError(f"cannot read task file {path}: {error}") from error
        if not task:
            raise PlanError(f"task file {path} is empty")
    contract = WORKER_CONTRACT
    if worker.get("mode") == "write":
        contract = f"{contract}\n- {FORMATTER_SCOPE_NOTE}"
        if not re.search(r"test.{0,40}budget|budget.{0,40}test|(?:at most|maximum|max|only|no more than)\s+(?:\d+|one|two|once|twice).{0,40}(?:test|run|execution)|test.{0,50}(?:at most|no more than|twice|\bonce\b|\b\d+\s*times)", task, re.I):
            contract = f"{contract}\n- {TEST_BUDGET_NOTE}"
    return f"{task.rstrip()}\n\n{contract}\n"


def freellm_guard_errors(item: Mapping[str, Any], task_text: str) -> List[str]:
    errors = []
    paths = item.get("allowedPaths")
    if not isinstance(paths, list) or not paths or len(paths) > FREELLM_MAX_PATHS:
        errors.append(f"FreeLLMAPI requires allowedPaths with 1 to {FREELLM_MAX_PATHS} entries")
    tokens = math.ceil(len(task_text) / 4)
    if tokens > FREELLM_MAX_BRIEF_TOKENS:
        errors.append(f"FreeLLMAPI brief is {tokens} estimated tokens; limit is {FREELLM_MAX_BRIEF_TOKENS}")
    if not item.get("acceptance"):
        errors.append("FreeLLMAPI requires acceptance")
    if item.get("mode") != "write":
        errors.append("FreeLLMAPI requires mode: write")
    if item.get("isolate") is not True:
        errors.append("FreeLLMAPI requires isolate: true")
    if "role" in item and (not isinstance(item["role"], str) or item["role"] not in FREELLM_ROLES):
        errors.append("FreeLLMAPI role must be chore, scout or executor")
    return errors


def expand_freellmapi(item: Dict[str, Any], task_text: str, env: Mapping[str, str]) -> Dict[str, Any]:
    errors = freellm_guard_errors(item, task_text)
    if errors:
        raise PlanError("; ".join(errors))
    cwd = Path(item.get("cwd", ".")).expanduser().resolve()
    current = []
    for path in item["allowedPaths"]:
        source = (cwd / path.replace("\\", "/")).resolve()
        if is_inside(source, cwd) and source.is_file():
            try:
                content = source.read_text(encoding="utf-8", errors="replace")
            except OSError as read_error:
                raise PlanError(f"cannot read current file {path}: {read_error}") from read_error
            separator = "" if content.endswith("\n") else "\n"
            current.append(f"```file:{path}\n{content}{separator}```")
        else:
            current.append(f"{path} (new file)")
    task = task_text + "\n\n## Current files\n\n" + "\n\n".join(current) + "\n\n" + FREELLM_DIFF_INSTRUCTION
    errors = freellm_guard_errors(item, task)
    if errors:
        raise PlanError("; ".join(errors))
    # Refuse before detect() probes the app when no key has been authorized.
    if not env.get("FREELLMAPI_API_KEY", "").strip():
        raise PlanError("FreeLLMAPI requires a key; " + FREELLM_KEY_HINT)
    detected = freellmapi.detect(env)
    if not detected["hasKey"]:
        raise PlanError("FreeLLMAPI requires a key; " + FREELLM_KEY_HINT)
    if not detected["installed"] or not detected["running"] or not detected["baseUrl"]:
        raise PlanError("FreeLLMAPI is unavailable; open the FreeLLMAPI app")
    db = Path(detected["dbPath"]) if detected.get("dbPath") else None
    models = freellmapi.catalog(db) if db else []
    if not models:
        models = freellmapi.http_catalog(detected["baseUrl"], env["FREELLMAPI_API_KEY"].strip(), 3)
    tokens = math.ceil(len(task) / 4)
    # Logical models are what the app routes and load-balances; the worker re-chooses and retries.
    model = freellmapi.plan_choice(detected, env["FREELLMAPI_API_KEY"].strip(), tokens,
                                   freellmapi.DEFAULT_MAX_OUTPUT, dt.date.today().isoformat())
    if model is None:
        contexts = []
        for entry in models:
            try:
                contexts.append(int(entry.get("context", 0)))
            except (TypeError, ValueError, OverflowError):
                pass
        raise PlanError(f"No FreeLLMAPI model fits this brief ({tokens} estimated input tokens; "
                        f"largest available context {max(contexts, default=0)}); shorten the brief or use a paid provider")
    trust = copy.deepcopy(item.get("trust") or {})
    trust["workerEnv"] = list(dict.fromkeys([*trust.get("workerEnv", []), "FREELLMAPI_API_KEY"]))
    original = copy.deepcopy(item)
    original.pop("taskFile", None)
    original["task"] = task_text
    return {**item, "provider": "custom", "command": sys.executable,
            "args": [str(Path(__file__).resolve().with_name("freellmapi.py")), "--approved-context",
                     "--input-tokens", str(tokens), "--context-tokens", str(model["context"]),
                     "--max-output-tokens", str(freellmapi.DEFAULT_MAX_OUTPUT)],
            "promptTransport": "stdin", "outputFormat": "json", "freellmModel": model["model"],
            "freellmBaseUrl": detected["baseUrl"], "freeProposal": True, "trust": trust,
            "freellmOriginal": original, "task": task}


def extract_patch(text: str) -> Optional[str]:
    normalized = text.replace("\r\n", "\n")
    match = re.search(r"^```diff[^\S\n]*\n(.*?)^```[^\S\n]*(?:\n|$)", normalized, re.MULTILINE | re.DOTALL)
    return match.group(1).rstrip("\n") + "\n" if match else None


def extract_files(text: str) -> Optional[Dict[str, str]]:
    normalized = text.replace("\r\n", "\n")
    matches = re.finditer(r"^```file:(\S+)[^\S\n]*\n(.*?)^```[^\S\n]*(?:\n|$)",
                          normalized, re.MULTILINE | re.DOTALL)
    files = {match.group(1): match.group(2).rstrip("\n") + "\n" for match in matches}
    return files or None


def validate_plan(
    raw: Any,
    plan_path: Path,
    policy: Optional[Dict[str, Any]] = None,
    strategy_override: Optional[str] = None,
    policy_path: Optional[Path] = None,
    orchestration: Optional[Path] = None,
    allow_strong: bool = False,
    extra_cwd_roots: Sequence[Path] = (),
) -> Dict[str, Any]:
    settings = playbook_settings(policy_path)
    policy = validate_policy(policy or DEFAULT_POLICY)
    usage = None
    if policy_path is not None:
        try:
            usage = usage_payload(policy_path, refresh=False)
        except (OSError, PlanError, ValueError):
            pass
    lead = routing.lead_family(os.environ, policy, available_builtin_providers())
    lead_root = checkout_root(Path.cwd()) or Path.cwd().resolve()
    cwd_roots = [
        lead_root,
        *(Path(root) for root in policy["trust"]["cwdRoots"]),
        *(Path(root).expanduser().resolve() for root in extra_cwd_roots),
    ]
    orchestration = orchestration or current_folder()
    worktree_roots: Optional[List[Path]] = None  # listed once, only if a cwd needs it
    if not isinstance(raw, dict):
        raise PlanError("plan must be a JSON object")
    unknown = set(raw) - {
        "version",
        "title",
        "why",
        "playbook",
        "phase",
        "strategy",
        "preset",
        "maxConcurrent",
        "defaultTimeoutSeconds",
        "budget",
        "workers",
        "allowConserved",
    }
    if unknown:
        raise PlanError(f"unknown plan fields: {', '.join(sorted(unknown))}")
    allowed_conserved = validate_provider_list(raw.get("allowConserved", []), "plan.allowConserved", allow_empty=True)
    policy["conserveProviders"] = [p for p in policy["conserveProviders"] if p not in allowed_conserved]
    if raw.get("version") != PLAN_VERSION:
        raise PlanError(f"plan.version must be {PLAN_VERSION}")
    title = optional_note(raw.get("title"), "plan.title", NOTE_LIMITS["title"])
    why = optional_note(raw.get("why"), "plan.why", NOTE_LIMITS["why"])
    playbook = optional_name(raw.get("playbook"), "plan.playbook")
    phase = optional_name(raw.get("phase"), "plan.phase")
    if strategy_override is None and "strategy" in raw and "preset" in raw:
        raise PlanError("use strategy, not strategy and legacy preset together")
    strategy_value = strategy_override or raw.get(
        "strategy", raw.get("preset", policy["defaultStrategy"])
    )
    requested_strategy = normalized_strategy(strategy_value, "plan.strategy")
    requested_concurrency = raw.get("maxConcurrent")
    if requested_concurrency is not None:
        if not isinstance(requested_concurrency, int) or isinstance(requested_concurrency, bool):
            raise PlanError("maxConcurrent must be an integer")
        if not 1 <= requested_concurrency <= MAX_WORKERS:
            raise PlanError(f"maxConcurrent must be between 1 and {MAX_WORKERS}")
    default_timeout = raw.get("defaultTimeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
    if not isinstance(default_timeout, int) or isinstance(default_timeout, bool):
        raise PlanError("defaultTimeoutSeconds must be an integer")
    if not 1 <= default_timeout <= 86400:
        raise PlanError("defaultTimeoutSeconds must be between 1 and 86400")
    workers = raw.get("workers")
    if not isinstance(workers, list) or not workers:
        raise PlanError("workers must be a non-empty array")
    if len(workers) > MAX_WORKERS:
        raise PlanError(f"a plan may contain at most {MAX_WORKERS} workers")

    seen = set()
    normalized_workers: List[Dict[str, Any]] = []
    for index, item in enumerate(workers):
        if not isinstance(item, dict):
            raise PlanError(f"workers[{index}] must be an object")
        unknown = set(item) - {
            "id",
            "why",
            "provider",
            "mode",
            "cwd",
            "task",
            "taskFile",
            "timeoutSeconds",
            "isolate",
            "seedPaths",
            "attachments",
            "attach",
            "model",
            "effort",
            "tier",
            "resume",
            "command",
            "args",
            "promptTransport",
            "outputFormat",
            "allowUnsafe",
            "mcp",
            "claudeSkills",
            "idleTimeoutSeconds",
            "allowedPaths",
            "forbiddenPaths",
            "acceptance",
            "acceptanceRetries",
            "finalize",
            "requires",
            "allowCommands",
            "role",
            "reviewDiff",
            "worktreeRecipe",
            "strategy",
            "budget",
            "auditOf",
        }
        if unknown:
            raise PlanError(
                f"worker {item.get('id', index)} has unknown fields: {', '.join(sorted(unknown))}"
            )
        worker_id = require_string(item.get("id"), f"workers[{index}].id")
        if not ID_PATTERN.fullmatch(worker_id):
            raise PlanError(f"worker id {worker_id!r} is not safe")
        if worker_id in seen:
            raise PlanError(f"duplicate worker id {worker_id}")
        seen.add(worker_id)
        requested_provider = normalized_provider(item.get("provider"))
        mode = item.get("mode", "read-only")
        if mode not in ("read-only", "write"):
            raise PlanError(f"worker {worker_id} mode must be read-only or write")
        if mode == "read-only" and requested_provider not in ("auto", "freellmapi") and not PROVIDER_CAPABILITIES[requested_provider]["readOnly"]:
            raise PlanError(f"worker {worker_id}: {requested_provider} cannot enforce read-only; choose codex, claude or agy, "
                            "or use mode: write with isolate: true in a disposable worktree")
        cwd = Path(require_string(item.get("cwd"), f"worker {worker_id}.cwd")).expanduser()
        if not cwd.is_absolute():
            cwd = (plan_path.parent / cwd).resolve()
        cwd = cwd.resolve()
        if not any(is_inside(cwd, root) for root in cwd_roots):
            if worktree_roots is None:
                worktree_roots = repository_worktrees(lead_root)
            if not any(is_inside(cwd, root) for root in worktree_roots):
                allowed = ", ".join(str(root) for root in dict.fromkeys([*cwd_roots, *worktree_roots]))
                raise PlanError(
                    f"worker {worker_id} cwd {cwd} is outside the allowed roots ({allowed}); "
                    + trust_remedy(cwd, "move the worker inside the checkout")
                )
        if not cwd.is_dir():
            raise PlanError(f"worker {worker_id} cwd is not a directory: {cwd}")
        timeout = item.get("timeoutSeconds", default_timeout)
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 86400:
            raise PlanError(f"worker {worker_id} timeoutSeconds must be between 1 and 86400")
        isolate = item.get("isolate", False)
        if not isinstance(isolate, bool):
            raise PlanError(f"worker {worker_id} isolate must be a boolean")
        if isolate and mode != "write":
            raise PlanError(f"worker {worker_id} only needs isolate in write mode")
        seed_paths = item.get("seedPaths", [])
        if not isinstance(seed_paths, list):
            raise PlanError(f"worker {worker_id} seedPaths must be an array")
        seed_paths = [
            validate_relative_path(value, f"worker {worker_id}.seedPaths") for value in seed_paths
        ]
        if seed_paths and not isolate:
            raise PlanError(f"worker {worker_id} seedPaths requires isolate")
        attachment_roots = [
            *cwd_roots,
            plan_path.parent.resolve(),
            *([orchestration.resolve()] if orchestration is not None else []),
        ]
        attachments = validate_attachments(
            item.get("attachments", []), worker_id, cwd, isolate, allowed_roots=attachment_roots
        )
        attach = validate_attachments(
            item.get("attach", []), worker_id, cwd, isolate, allowed_roots=attachment_roots, explicit=True
        )
        # Validate the combined count and filenames as well as each alias's trust rules.
        all_attachments = validate_attachments(attachments + attach, worker_id, cwd, isolate)
        worktree_recipe = item.get("worktreeRecipe", True)
        if not isinstance(worktree_recipe, bool):
            raise PlanError(f"worker {worker_id} worktreeRecipe must be a boolean")
        recipe = load_worktree_recipe(cwd) if isolate and worktree_recipe else None
        recipe_trusted = False
        recipe_warning = None
        if recipe is not None:
            seed_paths = list(dict.fromkeys([*recipe["seedPaths"], *seed_paths]))
            trusted_recipes = policy["trust"].get("worktreeRecipes", {})
            if recipe["setup"]:
                expected_hash = trusted_recipes.get(recipe["path"])
                recipe_trusted = expected_hash == recipe["sha256"]
                cmds = "; ".join(command_line([s["command"], *s["args"]]) for s in recipe["setup"])
                if recipe_trusted:
                    recipe_warning = (
                        f"worktree recipe {WORKTREE_RECIPE_FILE}: {len(recipe['seedPaths'])} seed paths, "
                        f"{len(recipe['setup'])} setup commands"
                    )
                elif expected_hash is not None:
                    recipe_warning = (
                        f"worktree recipe {WORKTREE_RECIPE_FILE} setup commands skipped (recipe hash changed; "
                        f"commands: {cmds}; update policy.trust.worktreeRecipes[{recipe['path']!r}] = {recipe['sha256']!r} to allow)"
                    )
                else:
                    recipe_warning = (
                        f"worktree recipe {WORKTREE_RECIPE_FILE} setup commands not trusted and will not run "
                        f"({cmds}; add policy.trust.worktreeRecipes[{recipe['path']!r}] = {recipe['sha256']!r} to allow)"
                    )
            else:
                recipe_warning = (
                    f"worktree recipe {WORKTREE_RECIPE_FILE}: {len(recipe['seedPaths'])} seed paths, 0 setup commands"
                )
        path_guard = validate_path_guard(item, worker_id, mode, isolate)
        acceptance = validate_acceptance(item.get("acceptance"), worker_id, mode)
        review_diff = validate_review_diff(item.get("reviewDiff"), worker_id, mode)
        acceptance_retries = item.get("acceptanceRetries", 1)
        if (
            not isinstance(acceptance_retries, int)
            or isinstance(acceptance_retries, bool)
            or not 0 <= acceptance_retries <= 3
        ):
            raise PlanError(f"worker {worker_id} acceptanceRetries must be between 0 and 3")
        finalize = item.get("finalize", True)
        if not isinstance(finalize, bool):
            raise PlanError(f"worker {worker_id} finalize must be a boolean")
        requires = item.get("requires", [])
        if not isinstance(requires, list) or not all(
                isinstance(tool, str) and SAFE_NAME_PATTERN.fullmatch(tool) and not tool.startswith("-") for tool in requires):
            raise PlanError(f"worker {worker_id}.requires must be an array of program names such as php or npm")
        allow_commands = item.get("allowCommands")
        if allow_commands is not None and (not isinstance(allow_commands, list) or not all(
                isinstance(command, str) and command.strip() and "\n" not in command and len(command) <= 500
                for command in allow_commands)):
            raise PlanError(f"worker {worker_id}.allowCommands must be an array of single-line command strings")
        allow_explicit = allow_commands is not None
        allow_commands = list(allow_commands or [])
        if acceptance:
            allow_commands.append(command_line([acceptance["command"], *acceptance["args"]]))
        allow_commands = list(dict.fromkeys(
            normalize_allowed_command(command, f"worker {worker_id}.allowCommands") for command in allow_commands))
        model = optional_name(item.get("model"), f"worker {worker_id}.model")
        effort = optional_name(item.get("effort"), f"worker {worker_id}.effort")
        tier = item.get("tier", "standard")
        if tier not in MODEL_TIERS:
            raise PlanError(f"worker {worker_id} tier must be one of {', '.join(MODEL_TIERS)}")
        if tier != "standard" and (model or effort):
            raise PlanError(
                f"worker {worker_id} cannot combine tier {tier} with an explicit model or effort"
            )
        role = optional_name(item.get("role"), f"worker {worker_id}.role")
        audit_of = item.get("auditOf")
        if audit_of is not None:
            audit_of = require_string(audit_of, f"worker {worker_id}.auditOf")
        worker_why = optional_note(item.get("why"), f"worker {worker_id}.why", NOTE_LIMITS["workerWhy"])
        worker_strategy = item.get("strategy")
        if worker_strategy is not None and worker_strategy != DELEGATE_STRATEGY:
            raise PlanError(f"worker {worker_id} strategy must be {DELEGATE_STRATEGY!r}")
        worker_budget = validate_budget(item.get("budget"), f"worker {worker_id}.budget")
        if worker_strategy == DELEGATE_STRATEGY:
            if mode != "write":
                raise PlanError(f"worker {worker_id} strategy delegate requires mode: write")
            if not isolate:
                raise PlanError(f"worker {worker_id} strategy delegate requires isolate: true")
            if not worker_budget:
                raise PlanError(f"worker {worker_id} strategy delegate requires budget")
            if "maxCalls" not in worker_budget:
                raise PlanError(f"worker {worker_id} strategy delegate budget requires maxCalls")
        tier_note = None
        if (mode == "write" and tier == "strong" and role not in STRONG_ROLES
                and worker_strategy != DELEGATE_STRATEGY
                and not allow_strong and not re.search(r"\buser\b", worker_why or "", re.IGNORECASE)):
            tier = "standard"
            tier_note = "strong reserved for review and fixes; ran on standard"
        resume = optional_name(item.get("resume"), f"worker {worker_id}.resume")
        if worker_strategy == DELEGATE_STRATEGY and resume:
            raise PlanError(f"worker {worker_id} strategy delegate cannot combine with resume")
        if resume and isolate:
            raise PlanError(f"worker {worker_id} cannot combine resume with isolate")
        mcp = item.get("mcp", False)
        if not isinstance(mcp, bool):
            raise PlanError(f"worker {worker_id} mcp must be a boolean")
        claude_skills = item.get("claudeSkills", False)
        if not isinstance(claude_skills, bool):
            raise PlanError(f"worker {worker_id} claudeSkills must be a boolean")
        if claude_skills and requested_provider != "claude":
            raise PlanError(f"worker {worker_id} claudeSkills requires an explicit Claude provider")
        idle_timeout = item.get("idleTimeoutSeconds")
        if idle_timeout is not None and (
            not isinstance(idle_timeout, int) or isinstance(idle_timeout, bool) or not 5 <= idle_timeout <= 86400
        ):
            raise PlanError(f"worker {worker_id} idleTimeoutSeconds must be between 5 and 86400")
        task = load_task(item, plan_path.parent, orchestration)
        normalized = {
            "id": worker_id,
            "why": worker_why,
            "provider": requested_provider,
            "requestedProvider": requested_provider,
            "mode": mode,
            "cwd": str(cwd),
            "timeoutSeconds": timeout,
            "isolate": isolate,
            "seedPaths": seed_paths,
            "attachments": attachments,
            "attach": attach,
            "worktreeRecipe": worktree_recipe,
            "worktreeSetup": recipe["setup"] if recipe is not None and recipe_trusted else [],
            "worktreeRecipeSetup": recipe["setup"] if recipe is not None else [],
            "worktreeSetupTrusted": recipe_trusted,
            "worktreeRecipeSummary": recipe_warning,
            "worktreeRecipePath": recipe["path"] if recipe is not None else None,
            "model": model,
            "effort": effort,
            "tier": tier,
            "tierNote": tier_note,
            "resume": resume,
            "mcp": mcp,
            "claudeSkills": claude_skills,
            "idleTimeoutSeconds": idle_timeout,
            "pathGuard": path_guard,
            "acceptance": acceptance,
            "acceptanceRetries": acceptance_retries,
            "finalize": finalize,
            "reviewDiff": review_diff,
            "requires": requires,
            "allowCommands": allow_commands,
            "allowCommandsExplicit": allow_explicit,
            "pinnedModel": bool(model or effort),
            "role": role,
            "roleProviders": list(settings.get("roles", {}).get(role, [])) if role else [],
            "strategy": worker_strategy,
            "budget": worker_budget,
            "auditOf": audit_of,
            "task": task,
            "trust": copy.deepcopy(policy["trust"]),
        }
        if requested_provider == "freellmapi":
            expanded = expand_freellmapi({**item, "cwd": str(cwd), "trust": normalized["trust"]}, task, os.environ)
            original = copy.deepcopy(normalized)
            for key in ("provider", "command", "args", "promptTransport", "outputFormat", "freellmModel",
                        "freellmBaseUrl", "freeProposal", "trust", "task", "allowedPaths"):
                normalized[key] = expanded[key]
            normalized["freellmOriginal"] = original
            task = normalized["task"]
            requested_provider = "custom"
            normalized.update(validate_custom(expanded, worker_id, normalized["trust"]))
        elif requested_provider == "custom":
            normalized.update(validate_custom(item, worker_id, policy["trust"]))
        chosen_provider = choose_provider(requested_provider, normalized, policy, usage, lead)
        if worker_strategy == DELEGATE_STRATEGY and not PROVIDER_CAPABILITIES.get(chosen_provider, {}).get("resume"):
            raise PlanError(
                f"worker {worker_id}: {chosen_provider} cannot run strategy delegate (delegate needs resume)"
            )
        if claude_skills and chosen_provider != "claude":
            raise PlanError(f"worker {worker_id} needs Claude skills; select Claude or remove claudeSkills")
        normalized["provider"] = chosen_provider
        if worker_strategy == DELEGATE_STRATEGY:
            task = f"{task.rstrip()}\n\n{format_delegate_brief(normalized)}\n"
            normalized["task"] = task
        if chosen_provider == requested_provider:
            normalized["routingNote"] = None
        elif requested_provider == "auto":
            normalized["routingNote"] = normalized.get("routingReason") or (
                f"selected by role {role}" if role and chosen_provider in normalized["roleProviders"]
                else "selected by provider order")
        else:
            normalized["routingNote"] = (
                f"conserved provider {requested_provider} replaced by providerSwitch=automatic"
            )
        prompt_in_argument = chosen_provider in ("agy", "kimi") or (
            chosen_provider == "custom" and normalized["promptTransport"] == "argument"
        )
        effective_task = task_with_attachments_preview(
            task, all_attachments, isolate, chosen_provider, ATTACH_DIR if attach else ATTACHMENTS_DIR
        )
        if prompt_in_argument and max(len(effective_task), argument_length(effective_task)) > ARGUMENT_PROMPT_LIMIT:
            raise PlanError(
                f"worker {worker_id} task is {len(effective_task)} characters, but {chosen_provider} takes its prompt "
                f"as an argument limited to {ARGUMENT_PROMPT_LIMIT} here; shorten it or point to files"
            )
        normalized["estimatedPromptTokens"] = estimated_prompt_tokens(effective_task)
        normalized_workers.append(normalized)

    budget = {**policy["budget"], **validate_budget(raw.get("budget"), "plan.budget")}
    token_limit = budget.get("maxEstimatedPromptTokens")
    if token_limit is not None:
        estimate = sum(worker["estimatedPromptTokens"] for worker in normalized_workers)
        if estimate > token_limit:
            raise PlanError(
                f"estimated prompt tokens {estimate} exceed budget maxEstimatedPromptTokens {token_limit}"
            )

    strategy, max_concurrent = enforce_strategy(
        requested_strategy, normalized_workers, requested_concurrency, policy
    )
    if strategy == "economy":
        worker = normalized_workers[0]
        if "tier" not in workers[0] and not worker["model"] and not worker["effort"]:
            normalized_workers = [{**worker, "tier": "cheap"}]
    normalized_workers = [resolve_model_tier(worker, policy, settings, policy_path) for worker in normalized_workers]

    return {
        "version": PLAN_VERSION,
        "title": title,
        "why": why,
        "playbook": playbook,
        "phase": phase,
        "strategy": strategy,
        "requestedStrategy": requested_strategy,
        "allowConserved": allowed_conserved,
        "maxConcurrent": max_concurrent,
        "defaultTimeoutSeconds": default_timeout,
        "budget": budget,
        "policy": policy,
        "workers": normalized_workers,
    }


def format_delegate_brief(worker: Dict[str, Any]) -> str:
    """Build the delegate sub-master instructions appended only to strategy=delegate briefs."""
    children_budget, _ = split_delegate_budget(worker["budget"])
    parent_allowed = (worker.get("pathGuard") or {}).get("allowed")
    skeleton = scaffold_plan("parallel", 2, "<worktree>", worker["provider"])
    for entry in skeleton["workers"]:
        entry.pop("cwd", None)
        if parent_allowed:
            entry["allowedPaths"] = list(parent_allowed)
    return DELEGATE_BRIEF.format(
        subplan_file=SUBPLAN_FILE,
        children_budget=json.dumps(children_budget, ensure_ascii=False),
        allowed_paths=json.dumps(parent_allowed, ensure_ascii=False) if parent_allowed else "none",
        skeleton=json.dumps(skeleton, indent=2, ensure_ascii=False),
    )


def extract_subplan(worktree: Path) -> Tuple[Optional[Any], Optional[str]]:
    """Read and remove SUBPLAN_FILE from the worktree before diff capture or pathGuard."""
    subplan_path = worktree / SUBPLAN_FILE
    if not subplan_path.is_file():
        return None, None
    try:
        text = subplan_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return None, f"cannot read {SUBPLAN_FILE}: {error}"
    finally:
        try:
            subplan_path.unlink()
        except OSError:
            pass
        try:
            if subplan_path.parent.name == ".alethe":
                subplan_path.parent.rmdir()
        except OSError:
            pass
    try:
        return json.loads(text), None
    except json.JSONDecodeError as error:
        return None, f"invalid JSON in {SUBPLAN_FILE}: {error}"


def split_delegate_budget(budget: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split a delegate unit budget into (children_budget, audit_reserve)."""
    total_calls = budget.get("maxCalls")
    if not isinstance(total_calls, int) or isinstance(total_calls, bool) or total_calls <= 1:
        raise PlanError("no calls left for children")
    reserve: Dict[str, Any] = {"maxCalls": 1}
    children: Dict[str, Any] = {"maxCalls": total_calls - 1}
    for key in ("maxReportedTokens", "maxWallSeconds"):
        value = budget.get(key)
        if value is None:
            continue
        reserved = math.ceil(AUDIT_RESERVE_FRACTION * value)
        remaining = value - reserved
        if remaining < 1:
            raise PlanError(f"no {key} left for children")
        reserve[key] = reserved
        children[key] = remaining
    max_cost = budget.get("maxReportedCostUsd")
    if max_cost is not None:
        reserved_cost = math.ceil(round(AUDIT_RESERVE_FRACTION * max_cost * 100, 6)) / 100
        remaining_cost = round(max_cost - reserved_cost, 6)
        if remaining_cost < 0.01:
            raise PlanError("no maxReportedCostUsd left for children")
        reserve["maxReportedCostUsd"] = reserved_cost
        children["maxReportedCostUsd"] = remaining_cost
    for key, value in budget.items():
        if key not in ("maxCalls", "maxReportedTokens", "maxWallSeconds", "maxReportedCostUsd"):
            children[key] = value
    return children, reserve


def remaining_delegate_budget(budget: Dict[str, Any], unit_tracker: "BudgetTracker") -> Dict[str, Any]:
    """Return the unit budget left after spent calls, tokens, cost, and elapsed wall seconds."""
    with unit_tracker.lock:
        spent_calls = unit_tracker.calls
        spent_tokens = unit_tracker.reported_tokens if unit_tracker.tokens_seen else 0
        spent_cost = unit_tracker.reported_cost if unit_tracker.cost_seen else 0.0
        elapsed = time.monotonic() - unit_tracker.started_clock
    remaining = dict(budget)
    if "maxCalls" in remaining:
        left = remaining["maxCalls"] - spent_calls
        if left <= 1:
            raise PlanError("no calls left for children")
        remaining["maxCalls"] = left
    if "maxReportedTokens" in remaining:
        left = remaining["maxReportedTokens"] - spent_tokens
        if left < 2:
            raise PlanError("no maxReportedTokens left for children")
        remaining["maxReportedTokens"] = left
    if "maxWallSeconds" in remaining:
        left = math.floor(remaining["maxWallSeconds"] - elapsed)
        if left < 2:
            raise PlanError("no maxWallSeconds left for children")
        remaining["maxWallSeconds"] = left
    if "maxReportedCostUsd" in remaining:
        left = round(remaining["maxReportedCostUsd"] - spent_cost, 6)
        if left < 0.02:
            raise PlanError("no maxReportedCostUsd left for children")
        remaining["maxReportedCostUsd"] = left
    return remaining


def _strip_dot_slash(pattern: str) -> str:
    text = re.sub(r"/+", "/", pattern.replace("\\", "/"))
    while text.startswith("./"):
        text = text[2:]
    return text


def _normalize_glob_for_containment(pattern: str) -> str:
    text = re.sub(r"/+", "/", pattern.replace("\\", "/"))
    anchored = "/" in text
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts:
        parts = ["."]
    norm = "/".join(parts)
    if not anchored and norm != "**":
        return "**/" + norm
    return norm


def _compile_glob_nfa(norm: str) -> Tuple[List[Dict[str, Any]], int]:
    icase = os.name == "nt"
    states: List[Dict[str, Any]] = []

    def new_state() -> int:
        states.append({"eps": set(), "any": set(), "non_slash": set(), "chars": {}})
        return len(states) - 1

    cur = new_state()
    idx = 0
    while idx < len(norm):
        if norm.startswith("**/", idx):
            s_in = new_state()
            nxt = new_state()
            states[cur]["eps"].add(nxt)
            states[cur]["non_slash"].add(s_in)
            states[cur]["chars"].setdefault("/", set()).add(cur)
            states[s_in]["non_slash"].add(s_in)
            states[s_in]["chars"].setdefault("/", set()).add(cur)
            cur = nxt
            idx += 3
        elif norm.startswith("**", idx):
            states[cur]["any"].add(cur)
            idx += 2
        elif norm[idx] == "*":
            states[cur]["non_slash"].add(cur)
            idx += 1
        elif norm[idx] == "?":
            nxt = new_state()
            states[cur]["non_slash"].add(nxt)
            cur = nxt
            idx += 1
        else:
            ch = norm[idx]
            key = ch.lower() if icase and ch != "/" else ch
            nxt = new_state()
            states[cur]["chars"].setdefault(key, set()).add(nxt)
            cur = nxt
            idx += 1
    return states, cur


def _nfa_eps_closure(states: Sequence[Dict[str, Any]], seed: Iterable[int]) -> set:
    closure = set(seed)
    stack = list(closure)
    while stack:
        state = stack.pop()
        for nxt in states[state]["eps"]:
            if nxt not in closure:
                closure.add(nxt)
                stack.append(nxt)
    return closure


def _nfa_step(states: Sequence[Dict[str, Any]], current: Iterable[int], sym: Optional[str]) -> set:
    reached = set()
    for state in current:
        node = states[state]
        reached.update(node["any"])
        if sym != "/":
            reached.update(node["non_slash"])
        if sym is not None:
            reached.update(node["chars"].get(sym, ()))
    return _nfa_eps_closure(states, reached)


def pattern_contained_in(child_pattern: str, parent_pattern: str) -> bool:
    """Return True iff every path matched by child_pattern is structurally contained in parent_pattern."""
    c_norm = _normalize_glob_for_containment(child_pattern)
    p_norm = _normalize_glob_for_containment(parent_pattern)
    c_nfa, c_accept = _compile_glob_nfa(c_norm)
    p_nfa, p_accept = _compile_glob_nfa(p_norm)
    alphabet: List[Optional[str]] = sorted(
        {sym for node in (*c_nfa, *p_nfa) for sym in node["chars"]} | {"/"}
    )
    alphabet.append(None)
    p_start = frozenset(_nfa_eps_closure(p_nfa, (0,)))
    c_start = _nfa_eps_closure(c_nfa, (0,))
    visited = {(cs, p_start) for cs in c_start}
    stack = list(visited)
    while stack:
        cs, p_dfa = stack.pop()
        if cs == c_accept and p_accept not in p_dfa:
            return False
        for sym in alphabet:
            c_nexts = _nfa_step(c_nfa, (cs,), sym)
            if not c_nexts:
                continue
            p_next = frozenset(_nfa_step(p_nfa, p_dfa, sym))
            for c_next in c_nexts:
                pair = (c_next, p_next)
                if pair not in visited:
                    if len(visited) >= 10000:
                        return False
                    visited.add(pair)
                    stack.append(pair)
    return True


def validate_subplan(
    raw: Any,
    parent: Dict[str, Any],
    available: Dict[str, Any],
    policy: Dict[str, Any],
    policy_path: Path,
    base_cwd: Path,
) -> Dict[str, Any]:
    """Validate a sub-master subplan against the parent unit's scope, tier, and budget."""
    if not isinstance(raw, dict):
        raise PlanError("subplan must be a JSON object")
    candidate = copy.deepcopy(raw)
    candidate.pop("cwd", None)
    raw_workers = candidate.get("workers")
    if isinstance(raw_workers, list):
        for item in raw_workers:
            if isinstance(item, dict):
                if item.get("tier") == "strong":
                    raise PlanError(
                        f"child worker {item.get('id', '?')} cannot use tier strong"
                    )
                item["cwd"] = str(base_cwd)
    sub_budget = validate_budget(candidate.get("budget"), "subplan.budget")
    for key, value in sub_budget.items():
        limit = available.get(key)
        if limit is not None and value > limit:
            raise PlanError(
                f"subplan budget.{key} ({value}) exceeds available ({limit})"
            )
    candidate["budget"] = {**available, **sub_budget}
    extra_roots = [base_cwd]
    if parent.get("cwd"):
        extra_roots.append(Path(parent["cwd"]))
    plan = validate_plan(
        candidate,
        base_cwd / SUBPLAN_FILE,
        policy=policy,
        policy_path=policy_path,
        allow_strong=False,
        extra_cwd_roots=extra_roots,
    )
    parent_guard = parent.get("pathGuard")
    parent_allowed = parent_guard.get("allowed") if isinstance(parent_guard, dict) else None
    parent_forbidden = list(parent_guard.get("forbidden") or []) if isinstance(parent_guard, dict) else []
    parent_frozen = list(parent_guard.get("frozen") or []) if isinstance(parent_guard, dict) else []
    for worker in plan["workers"]:
        if worker.get("strategy") is not None:
            raise PlanError(
                f"child worker {worker['id']} cannot use strategy {worker['strategy']}"
            )
        if worker.get("tier") == "strong":
            raise PlanError(f"child worker {worker['id']} cannot use tier strong")
        if not worker.get("isolate"):
            raise PlanError(f"child worker {worker['id']} must use isolate: true")
        child_guard = worker.get("pathGuard")
        child_allowed = child_guard.get("allowed") if isinstance(child_guard, dict) else None
        child_forbidden = list(child_guard.get("forbidden") or []) if isinstance(child_guard, dict) else []
        child_frozen = list(child_guard.get("frozen") or []) if isinstance(child_guard, dict) else []
        if parent_allowed is not None:
            if not child_allowed:
                raise PlanError(
                    f"child worker {worker['id']} must set allowedPaths within parent allowedPaths"
                )
            for pattern in child_allowed:
                if not any(pattern_contained_in(pattern, allowed) for allowed in parent_allowed):
                    raise PlanError(
                        f"child worker {worker['id']} allowedPaths {pattern!r} is outside parent allowedPaths"
                    )
        if parent_guard is not None:
            for pattern in child_allowed or ():
                if any(pattern_contained_in(pattern, forbidden) for forbidden in parent_forbidden):
                    raise PlanError(
                        f"child worker {worker['id']} allowedPaths {pattern!r} matches parent forbiddenPaths"
                    )
                if (
                    not any(char in pattern for char in "*?[")
                    and any(pattern_contained_in(pattern, frozen) for frozen in parent_frozen)
                    and (base_cwd / _strip_dot_slash(pattern)).exists()
                ):
                    raise PlanError(
                        f"child worker {worker['id']} allowedPaths {pattern!r} targets an existing frozen path"
                    )
            for forbidden in parent_forbidden:
                if not any(pattern_contained_in(forbidden, cf) for cf in child_forbidden):
                    raise PlanError(
                        f"child worker {worker['id']} forbiddenPaths drops parent forbidden rule {forbidden!r}"
                    )
            for frozen in parent_frozen:
                if not any(pattern_contained_in(frozen, cz) for cz in [*child_frozen, *child_forbidden]):
                    raise PlanError(
                        f"child worker {worker['id']} forbiddenPaths drops parent frozen rule {frozen!r}"
                    )
        if isinstance(child_guard, dict) and child_allowed:
            normalized_allowed = [
                _strip_dot_slash(p) if "/" in _strip_dot_slash(p) else p
                for p in child_allowed
            ]
            child_guard["allowed"] = normalized_allowed
            child_guard["literalAllowed"] = sorted(
                p for p in normalized_allowed if not any(char in p for char in "*?[")
            )
    return plan


def unsafe_argument(args: Sequence[str]) -> Optional[str]:
    def unsafe_setting(setting: str) -> bool:
        key, separator, value = setting.partition("=")
        if not separator:
            return False
        key = key.strip().strip("\"'").lower().replace("-", "_")
        value = value.strip().strip("\"'").lower().replace("_", "-")
        leaf = key.rsplit(".", 1)[-1]
        if leaf in ("sandbox", "sandbox_mode", "sandbox_permissions"):
            return value not in ("read-only", "workspace-write", "use-default", "restricted")
        if leaf in ("approval_policy", "approval", "permission_mode", "defaultmode"):
            return value in ("never", "none", "off", "false", "disabled", "bypasspermissions", "bypass", "yolo", "allow-all")
        if any(word in key for word in ("sandbox", "approval", "permission")):
            if any(word in key for word in ("disable", "skip", "bypass", "dangerously")):
                return value not in ("false", "off", "0")
            return value in ("false", "off", "disabled", "danger-full-access", "bypasspermissions")
        return False

    for index, argument in enumerate(args):
        flag, separator, attached = argument.partition("=")
        value = attached if separator else args[index + 1] if index + 1 < len(args) else ""
        if flag in UNSAFE_FLAGS or flag.startswith("--dangerously-"):
            return argument
        if flag in ("-a", "--ask-for-approval", "--approval-policy") and value.lower() in ("never", "none", "off"):
            return argument
        if flag in ("--sandbox", "-s") and value.lower() not in ("read-only", "workspace-write"):
            return argument
        if argument.startswith("-s") and not argument.startswith("--") and len(argument) > 2:
            if argument[2:].lstrip("=").lower() == "danger-full-access":
                return argument
        if flag == "--permission-mode" and value.lower() in ("bypasspermissions", "bypass", "yolo"):
            return argument
        config = value if flag in ("-c", "--config") else argument[2:] if argument.startswith("-c") and not argument.startswith("--") else ""
        if config and unsafe_setting(config):
            return argument
    return None


def check_custom_safety(args: Sequence[str], allow_unsafe: bool, trust: Dict[str, Any], worker_id: str) -> None:
    if allow_unsafe and not trust.get("allowUnsafe", False):
        raise PlanError(f"worker {worker_id}: allowUnsafe requires the user to set trust.allowUnsafe: true in the saved user policy")
    unsafe = unsafe_argument(args)
    if unsafe and not allow_unsafe:
        raise PlanError(f"worker {worker_id} uses an unsafe flag ({unsafe}); require allowUnsafe in the plan "
                        "and user-authorized trust.allowUnsafe in the saved policy")


def validate_custom(worker: Dict[str, Any], worker_id: str, trust: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    command = require_string(worker.get("command"), f"worker {worker_id}.command")
    args = worker.get("args", [])
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise PlanError(f"worker {worker_id}.args must be an array of strings")
    transport = worker.get("promptTransport", "stdin")
    if transport not in ("stdin", "argument"):
        raise PlanError(f"worker {worker_id}.promptTransport must be stdin or argument")
    output_format = worker.get("outputFormat", "text")
    if output_format not in ("text", "json", "jsonl"):
        raise PlanError(f"worker {worker_id}.outputFormat must be text, json or jsonl")
    allow_unsafe = worker.get("allowUnsafe", False)
    if not isinstance(allow_unsafe, bool):
        raise PlanError(f"worker {worker_id}.allowUnsafe must be a boolean")
    check_custom_safety(args, allow_unsafe, trust or {}, worker_id)
    return {
        "command": command,
        "args": args,
        "promptTransport": transport,
        "outputFormat": output_format,
        "allowUnsafe": allow_unsafe,
    }


@functools.lru_cache(maxsize=1)
def git_hooks_directory() -> tempfile.TemporaryDirectory:
    return tempfile.TemporaryDirectory(prefix="alethe-empty-hooks-")


def internal_git(cwd: Path, args: Sequence[str], input_bytes: Optional[bytes], timeout: float,
                 index_file: Optional[Path] = None) -> subprocess.CompletedProcess:
    environment = {key: value for key, value in os.environ.items()
                   if key not in ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
                   and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    if index_file is not None:
        environment["GIT_INDEX_FILE"] = str(index_file)
    # System config stays: it is admin-owned and carries core.autocrlf on Git for Windows.
    hooks = git_hooks_directory()
    # check-ignore takes literal paths already and rejects pathspec magic.
    literal = [] if args and args[0] == "check-ignore" else ["--literal-pathspecs"]
    return subprocess.run(["git", *literal, "-c", "core.hooksPath=" + hooks.name,
                           "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
                          input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False, env=environment)


def run_git(
    cwd: Path, args: Sequence[str], input_bytes: Optional[bytes] = None, timeout: float = GIT_TIMEOUT_SECONDS
) -> bytes:
    try:
        result = internal_git(cwd, args, input_bytes, timeout)
        if result.returncode != 0 and not result.stderr.strip():
            result = internal_git(cwd, args, input_bytes, timeout)
    except subprocess.TimeoutExpired as error:
        raise PlanError(f"git {' '.join(args)} timed out after {timeout:g}s") from error
    except OSError as error:
        raise PlanError(f"cannot run git; install or repair git: {error}") from error
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise PlanError(f"git {' '.join(args)} failed (exit {result.returncode}): {message or 'no output'}")
    return result.stdout


def is_inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([str(path.resolve()), str(root.resolve())]) == str(root.resolve())
    except ValueError:
        return False


def reject_seed_symlinks(path: Path) -> None:
    if linked_path(path):
        raise PlanError(f"seed path is a symlink: {path}")
    if not path.is_dir():
        return
    for current, directories, files in os.walk(path, followlinks=False):
        for name in [*directories, *files]:
            candidate = Path(current) / name
            if linked_path(candidate):
                raise PlanError(f"seed path contains a symlink: {candidate}")


def is_attachment_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return any(normalized == folder or normalized.startswith(f"{folder}/")
               for folder in (ATTACHMENTS_DIR, ATTACH_DIR))


def exclude_attachments(root: Path, folder: str = ATTACHMENTS_DIR) -> None:
    if not in_git_worktree(root):
        return
    with EXCLUDE_LOCK:
        if git_returncode(root, ["check-ignore", "-q", f"{folder}/probe"]) == 0:
            return
        exclude = Path(run_git(root, ["rev-parse", "--git-path", "info/exclude"]).decode().strip())
        if not exclude.is_absolute():
            exclude = root / exclude
        existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write(f"/{folder}/\n")


def _unlink_if_linked(path: Path) -> None:
    if not linked_path(path):
        return
    try:
        path.unlink()
    except OSError:
        path.rmdir()


def _copy_attachments_to_dir(attachments: Sequence[str], root: Path, dest_dir: Path) -> List[Path]:
    # A link at the leaf can be replaced only after all its ancestors are safe.
    safe_destination(root, dest_dir.parent)
    _unlink_if_linked(dest_dir)
    safe_destination(root, dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    copied: List[Path] = []
    for raw_path in attachments:
        src = Path(raw_path)
        target = dest_dir / src.name
        safe_destination(root, target.parent)
        _unlink_if_linked(target)
        safe_target = safe_destination(root, target)
        if safe_target.exists():
            safe_target.chmod(safe_target.stat().st_mode | 0o200)
            safe_target.unlink()
        shutil.copy2(src, safe_target)
        copied.append(safe_target)
    return copied


def task_with_attachments_preview(
    task: str, attachments: Sequence[str], isolate: bool, provider: str, folder: str = ATTACHMENTS_DIR
) -> str:
    if not attachments:
        return task
    base = task.rstrip()
    if isolate or provider == "agy":
        notes = [f"Attached file {Path(raw).name} is at {folder}/{Path(raw).name}" for raw in attachments]
        return base + "\n\n" + "\n".join(notes) + "\n"
    sections = []
    for raw in attachments:
        src = Path(raw)
        content = src.read_text(encoding="utf-8", errors="replace")
        sections.append(f"## Attachment: {src.name}\n\n{content.rstrip()}")
    return base + "\n\n" + "\n\n".join(sections) + "\n"


def apply_worker_attachments(worker: Dict[str, Any], cwd: Path, worker_dir: Optional[Path] = None) -> str:
    attachments = list(dict.fromkeys([*(worker.get("attachments") or []), *(worker.get("attach") or [])]))
    if not attachments:
        return worker["task"]
    task = worker["task"].rstrip()
    folder = ATTACH_DIR if worker.get("attach") else ATTACHMENTS_DIR
    if worker["isolate"]:
        dest_dir = cwd / folder
        copied = _copy_attachments_to_dir(attachments, cwd, dest_dir)
        if worker.get("attach"):
            for path in copied:
                path.chmod(path.stat().st_mode & ~0o222)
        if in_git_worktree(cwd):
            exclude_attachments(cwd, folder)
        notes = [f"Attached file {Path(raw).name} is at {folder}/{Path(raw).name}" for raw in attachments]
        return task + "\n\n" + "\n".join(notes) + "\n"
    if worker["provider"] == "agy" and worker_dir is not None:
        dest_dir = worker_dir / ATTACHMENTS_DIR
        copied = _copy_attachments_to_dir(attachments, worker_dir, dest_dir)
        notes = [f"Attached file {dest.name} is at {dest}" for dest in copied]
        return task + "\n\n" + "\n".join(notes) + "\n"
    sections = []
    for raw_path in attachments:
        src = Path(raw_path)
        content = src.read_text(encoding="utf-8", errors="replace")
        sections.append(f"## Attachment: {src.name}\n\n{content.rstrip()}")
    return task + "\n\n" + "\n\n".join(sections) + "\n"


def exclude_worktrees(root: Path) -> None:
    with EXCLUDE_LOCK:
        ignored = git_returncode(root, ["check-ignore", "-q", ".alethe/worktrees/probe"]) == 0
        if ignored:
            return
        exclude = Path(run_git(root, ["rev-parse", "--git-path", "info/exclude"]).decode().strip())
        if not exclude.is_absolute():
            exclude = root / exclude
        existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            if existing and not existing.endswith("\n"):
                handle.write("\n")
            handle.write(WORKTREE_EXCLUDE + "\n")


def linked_path(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        return bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
    except FileNotFoundError:
        return False


def safe_destination(root: Path, target: Path) -> Path:
    root = root.resolve()
    target = target.absolute()
    if not is_inside(target, root):
        raise PlanError(f"destination escapes the repository: {target}; use a directory inside {root}")
    try:
        parts = target.relative_to(root).parts
    except ValueError as error:
        raise PlanError(f"destination must be under the repository: {target}") from error
    current = root
    for part in parts:
        current = current / part
        if linked_path(current):
            raise PlanError(f"destination contains a symlink or junction: {current}; remove the link first")
    return target.resolve()


def git_common_dir(cwd: Path) -> Path:
    return (cwd / run_git(cwd, ["rev-parse", "--git-common-dir"]).decode("utf-8").strip()).resolve()


def worktree_home(checkout: Path) -> Path:
    """The checkout that should hold new worktrees, so that paths never nest inside alethe worktrees."""
    root = checkout
    while root.parent.name == "worktrees" and root.parent.parent.name == ".alethe":
        root = root.parent.parent.parent
    if root == checkout:
        return checkout
    try:
        top = Path(run_git(root, ["rev-parse", "--show-toplevel"]).decode("utf-8").strip()).resolve()
        if top == root and git_common_dir(root) == git_common_dir(checkout):
            return root
    except PlanError:
        pass
    return checkout


def worktree_recipe_path(cwd: Path) -> Path:
    checkout = checkout_root(cwd)
    root = worktree_home(checkout) if checkout is not None else cwd
    return root / WORKTREE_RECIPE_FILE


def load_worktree_recipe(cwd: Path) -> Optional[Dict[str, Any]]:
    """Read and validate .alethe/worktree.json at the root of the worker's repository, if present."""
    path = worktree_recipe_path(cwd).resolve()
    if not path.exists():
        return None
    try:
        raw_bytes = path.read_bytes()
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PlanError(f"cannot read {path}: {error}") from error
    if not isinstance(raw, dict):
        raise PlanError(f"{path} must be a JSON object")
    unknown = set(raw) - {"seedPaths", "setup"}
    if unknown:
        raise PlanError(f"{path} has unknown fields: {', '.join(sorted(unknown))}")
    seed_paths = raw.get("seedPaths", [])
    if not isinstance(seed_paths, list):
        raise PlanError(f"{path}.seedPaths must be an array")
    validated_seeds = list(dict.fromkeys(
        validate_relative_path(value, f"{path}.seedPaths") for value in seed_paths
    ))
    setup = validate_prepare(raw.get("setup", []), f"{path}.setup", max_commands=MAX_WORKTREE_SETUP_COMMANDS)
    return {
        "path": str(path),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "seedPaths": validated_seeds,
        "setup": setup,
    }


def prepare_worktree(worker: Dict[str, Any], run_id: str) -> Path:
    origin = Path(worker["cwd"])
    checkout = Path(run_git(origin, ["rev-parse", "--show-toplevel"]).decode().strip()).resolve()
    root = worktree_home(checkout)
    target = root / ".alethe" / "worktrees" / f"skill-{run_id}-{worker['id']}"
    safe_destination(root, target)
    if target.exists():
        raise PlanError(f"worktree target already exists: {target}")
    head = run_git(origin, ["rev-parse", "HEAD"]).decode().strip()
    exclude_worktrees(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    safe_destination(root, target)
    run_git(root, ["worktree", "add", "--detach", str(target), head])

    seed_paths = list(worker.get("seedPaths") or [])
    if worker.get("worktreeRecipe", True) and "worktreeSetup" not in worker:
        recipe = load_worktree_recipe(origin)
        if recipe is not None:
            seed_paths = list(dict.fromkeys([*recipe["seedPaths"], *seed_paths]))
    try:
        seed_worktree(checkout, target, seed_paths, root)
    except Exception as error:
        raise WorktreeSeedError(target, str(error)) from error
    return target


class WorktreeSeedError(PlanError):
    def __init__(self, worktree: Path, message: str) -> None:
        super().__init__(message)
        self.worktree = worktree


def seed_worktree(root: Path, target: Path, seed_paths: Sequence[str], home: Optional[Path] = None) -> None:
    """Copy uncommitted seed paths from the root checkout; home is the checkout that holds the target."""
    home = home or root
    safe_destination(home, target)
    if not seed_paths:
        return
    for relative in seed_paths:
        validate_relative_path(relative, "seedPaths")
        source = root / relative
        if not is_inside(source, root):
            raise PlanError(f"seed path escapes the repository: {relative}")
        reject_seed_symlinks(source)
        safe_destination(home, target / relative)
        reject_seed_symlinks(target / relative)
    patch = run_git(root, ["diff", "--binary", "HEAD", "--", *seed_paths])
    if patch.strip():
        run_git(target, ["apply", "-"], patch)
    untracked = run_git(root, ["ls-files", "--others", "--exclude-standard", "-z", "--", *seed_paths])
    for raw in untracked.split(b"\0"):
        if not raw:
            continue
        relative = raw.decode("utf-8", errors="surrogateescape")
        source = root / relative
        if not is_inside(source, root):
            raise PlanError(f"seed path escapes the repository: {relative}")
        reject_seed_symlinks(source)
        destination = target / relative
        safe_destination(home, destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        safe_destination(home, destination)
        shutil.copy2(source, destination, follow_symlinks=False)


def git_returncode(cwd: Path, args: Sequence[str]) -> int:
    try:
        return internal_git(cwd, args, None, GIT_TIMEOUT_SECONDS).returncode
    except subprocess.TimeoutExpired as error:
        raise PlanError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_SECONDS:g}s") from error


def command_output(args: Sequence[str], cache: Dict[str, str], lock: threading.Lock) -> str:
    key = "\0".join(args)
    with lock:
        if key in cache:
            return cache[key]
    for _attempt in range(2):
        try:
            result = subprocess.run(
                list(args),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                env=worker_environment(),
            )
            output = result.stdout or ""
            if result.returncode == 0 and output.strip():
                with lock:
                    cache[key] = output
                return output
        except (OSError, subprocess.TimeoutExpired):
            pass
    return ""


def command_help(launch: Sequence[str], cache: Dict[str, str], lock: threading.Lock) -> str:
    return command_output([*launch, "--help"], cache, lock)


def known_install_paths(name: str) -> List[Path]:
    """Places a CLI installs itself without adding to PATH."""
    suffix = ".exe" if os.name == "nt" else ""
    if name == "agy":
        # The Antigravity installer puts agy here and leaves PATH alone on Windows.
        return [Path.home() / ".gemini" / "bin" / f"agy{suffix}", Path.home() / ".antigravity" / "bin" / f"agy{suffix}"]
    return []


def find_executable(name: str) -> Optional[str]:
    resolved = shutil.which(name)
    if resolved:
        return resolved
    for candidate in known_install_paths(name):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve())
    return None


def resolve_executable(name: str) -> str:
    expanded = str(Path(name).expanduser())
    if os.path.dirname(expanded):
        path = Path(expanded)
        if not path.is_file():
            raise PlanError(f"executable not found: {name}")
        return str(path.resolve())
    resolved = find_executable(name)
    if not resolved:
        raise PlanError(f"executable not found on PATH: {name}")
    return resolved


def runs_through_cmd(command: str, args: Sequence[str] = ()) -> bool:
    """True for a .cmd/.bat target or cmd.exe itself, whose arguments cmd re-parses."""
    name = Path(command.replace("\\", "/")).name.lower()
    return name in ("cmd", "cmd.exe") or name.endswith(BATCH_SUFFIXES)


def is_batch_file(executable: str) -> bool:
    return os.name == "nt" and Path(executable).suffix.lower() in BATCH_SUFFIXES


def shim_target(shim: Path) -> Optional[List[str]]:
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = [line for line in text.splitlines() if "%*" in line]
    if not lines:
        return None
    head = lines[-1].split("%*", 1)[0].rsplit("&", 1)[-1]
    tokens = re.findall(r'"([^"]+)"', head)
    if not tokens or re.sub(r'"[^"]*"', "", head).strip():
        return None
    folder = str(shim.parent) + "\\"
    launch: List[str] = []
    for token in tokens:
        if token == "%_prog%":
            bundled = shim.parent / "node.exe"
            node = str(bundled) if bundled.is_file() else shutil.which("node")
            if not node:
                return None
            launch.append(node)
            continue
        value = token.replace("%~dp0", folder).replace("%dp0%", folder)
        if "%" in value or not Path(value).is_file():
            return None
        launch.append(str(Path(value).resolve()))
    return launch


def launch_command(executable: str) -> List[str]:
    if not is_batch_file(executable):
        return [executable]
    # cmd.exe cuts a batch argument at a newline and runs what follows an unbalanced quote.
    return shim_target(Path(executable)) or [executable]


def refuse_batch_arguments(args: Sequence[str]) -> None:
    if not (is_batch_file(args[0]) or (os.name == "nt" and Path(args[0]).name.lower() in ("cmd", "cmd.exe"))):
        return
    if any(BATCH_UNSAFE.search(arg) for arg in args[1:]):
        raise PlanError(
            f"{Path(args[0]).name} is a batch file and cmd.exe would rewrite its arguments; "
            "point the worker at the real executable or send the prompt through stdin"
        )


def in_git_worktree(cwd: Path) -> bool:
    return git_returncode(cwd, ["rev-parse", "--is-inside-work-tree"]) == 0


def build_invocation(
    worker: Dict[str, Any],
    cwd: Path,
    worker_dir: Path,
    help_cache: Dict[str, str],
    help_lock: threading.Lock,
    timeout: int,
    cost_cap: Optional[float] = None,
) -> Tuple[List[str], bool, str, Path]:
    provider = worker["provider"]
    mode = worker["mode"]
    model = worker["model"]
    effort = worker["effort"]
    resume = worker["resume"]
    result_path = worker_dir / "result.md"

    if provider == "codex":
        launch = launch_command(resolve_executable("codex"))
        help_text = command_help(launch, help_cache, help_lock)
        if not help_text.strip():
            raise PlanError("cannot read Codex --help; repair the CLI/help command before starting a worker")
        features = command_output([*launch, "features", "list"], help_cache, help_lock) if "--disable" in help_text else ""
        if "--disable" in help_text and not features.strip():
            raise PlanError("cannot read Codex features list to disable nested agents; repair the CLI before starting a worker")
        args = list(launch)
        for feature in NESTED_AGENT_FEATURES:
            if "--disable" in help_text and re.search(rf"^{feature}\s", features, re.MULTILINE):
                args += ["--disable", feature]
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        args += ["exec", "--sandbox", sandbox]
        if resume:
            args.append("resume")
        args += ["--json", "--output-last-message", str(result_path)]
        if not resume:
            args += ["--cd", str(cwd)]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--config", f"model_reasoning_effort={effort}"]
        if not worker["mcp"]:
            args += ["--config", "mcp_servers={}"]
        if not in_git_worktree(cwd):
            args.append("--skip-git-repo-check")
        if resume:
            args.append(resume)
        args.append("-")
        return args, True, "jsonl", result_path

    if provider == "claude":
        launch = launch_command(resolve_executable("claude"))
        help_text = command_help(launch, help_cache, help_lock)
        if not help_text.strip():
            raise PlanError("cannot read Claude --help for safety flags; repair the CLI/help command before starting a worker")
        # A read-only reviewer in plan mode answers with a plan; it reviews in default mode with the edit
        # tools removed, and keeps plan mode only on a CLI that cannot remove them.
        can_disallow = "--disallowedTools" in help_text
        if mode != "read-only":
            permission = "acceptEdits"
        else:
            permission = "default" if can_disallow else "plan"
        args = [
            *launch,
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            permission,
        ]
        claude_skills = worker.get("claudeSkills", False)
        if claude_skills and not all(flag in help_text for flag in ("--setting-sources", "--disallowedTools")):
            raise PlanError("Claude skills require a CLI that can restrict settings sources and disallow nested agents")
        if "--setting-sources" in help_text:
            args += ["--setting-sources", "user"]
        if "--permission-prompts" in help_text:
            args += ["--permission-prompts", "none"]
        if mode == "write" and "--allowedTools" in help_text:
            allowed = merged_allow_commands(worker, cwd)
            acceptance = worker.get("acceptance")
            if acceptance:
                allowed.append(command_line([acceptance["command"], *acceptance.get("args", [])]))
            if allowed:
                args += ["--allowedTools", *[f"Bash({command}:*)" for command in dict.fromkeys(allowed)]]
        if not claude_skills and "--disable-slash-commands" in help_text:
            args.append("--disable-slash-commands")
        if can_disallow:
            blocked = [CLAUDE_AGENT_TOOLS, *([CLAUDE_EDIT_TOOLS] if mode == "read-only" else [])]
            args += ["--disallowedTools", ",".join(blocked)]
        if not worker["mcp"] and "--strict-mcp-config" in help_text:
            args.append("--strict-mcp-config")
        if cost_cap is not None and "--max-budget-usd" in help_text:
            args += ["--max-budget-usd", f"{cost_cap:.2f}"]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if resume:
            args += ["--resume", resume]
        return args, True, "jsonl", result_path

    if provider == "agy":
        launch = launch_command(resolve_executable("agy"))
        agent_mode = "plan" if mode == "read-only" else "accept-edits"
        # The prompt must be attached to --print: agy otherwise treats the next flag as the
        # prompt and drops the real one.
        args = [
            *launch,
            "--output-format",
            "json",
            "--mode",
            agent_mode,
            "--print-timeout",
            f"{timeout}s",
        ]
        help_text = command_help(launch, help_cache, help_lock)
        # agy 1.4.9 ignores --mode plan when slash expansion is disabled.
        if mode != "read-only" and "--disable-slash-commands" in help_text:
            args.append("--disable-slash-commands")
        if "--add-dir" in help_text:
            args += ["--add-dir", str(cwd)]
            if worker.get("reviewDiff") or ((worker.get("attachments") or worker.get("attach")) and not worker.get("isolate")):
                # A diff or non-isolated attachment is read from the worker folder.
                args += ["--add-dir", str(worker_dir)]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        if resume:
            args += ["--conversation", resume]
        task = worker["task"]
        if mode == "read-only":
            task += (
                "\n\nShell commands are denied in this run; use only file reading and search tools, "
                "and do not stop after a denial: finish the task and end with the STATUS/SUMMARY handoff."
            )
        allowed = merged_allow_commands(worker, cwd) if mode == "write" else []
        if allowed and "--settings" in help_text:
            # Headless accept-edits denies every shell command; agy allows only exact command strings.
            settings_path = worker_dir / "agy-settings.json"
            atomic_write_json(settings_path, {"permissions": {"allow": [f"command({command})" for command in allowed]}})
            args += ["--settings", str(settings_path)]
            task += ("\n\nShell commands allowed here, typed exactly as written and nothing else:\n"
                     + "\n".join(f"- {command}" for command in allowed))
        args.append(f"--print={task}")
        return args, False, "json", result_path

    if provider == "kimi":
        launch = launch_command(resolve_executable("kimi"))
        # Prompt mode always runs in Kimi's auto permission mode and refuses --plan and --yolo.
        args = [*launch, "--output-format", "stream-json"]
        if model:
            args += ["--model", model]
        if resume:
            args += ["--session", resume]
        args.append(f"--prompt={worker['task']}")
        return args, False, "jsonl", result_path

    launch = launch_command(resolve_executable(worker["command"]))
    replacements = {"{cwd}": str(cwd), "{result}": str(result_path)}
    custom_args = []
    for raw in worker["args"]:
        value = raw
        for marker, replacement in replacements.items():
            value = value.replace(marker, replacement)
        custom_args.append(value)
    check_custom_safety(custom_args, worker.get("allowUnsafe", False), worker.get("trust", {}), worker.get("id", "?"))
    stdin_prompt = worker["promptTransport"] == "stdin"
    if not stdin_prompt:
        custom_args.append(worker["task"])
    return [*launch, *custom_args], stdin_prompt, worker["outputFormat"], result_path


def worker_environment(provider: str = "custom", trust: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    prefixes = {"claude": ("ANTHROPIC_", "CLAUDE_CODE_"), "codex": ("OPENAI_", "CODEX_"),
                "agy": ("GEMINI_", "GOOGLE_"), "kimi": ("MOONSHOT_", "KIMI_")}.get(provider, ())
    allowed = {name.upper() for name in (trust or {}).get("workerEnv", [])}
    environment = {key: value for key, value in os.environ.items() if key != "CLAUDECODE" and (
        not re.search(r"(?:^|_)(TOKEN|KEY|SECRET|PASSWORD|CREDENTIALS)$", key, re.IGNORECASE)
        or key.upper().startswith(prefixes) or key.upper() in allowed)}
    environment[WORKER_ENV_FLAG] = "1"
    environment.setdefault("PYTHONUTF8", "1")
    environment.setdefault("PYTHONIOENCODING", "utf-8")
    return environment


def windows_kernel() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        "SetInformationJobObject": ([wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        "AssignProcessToJobObject": ([wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        "CloseHandle": ([wintypes.HANDLE], wintypes.BOOL),
        "OpenProcess": ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        "GetExitCodeProcess": ([wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        "TerminateProcess": ([wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result
    return kernel


class WindowsJob:
    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self.lock = threading.Lock()
        self.kernel = windows_kernel()
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(
            self.handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process: subprocess.Popen) -> None:
        import ctypes

        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self) -> None:
        with self.lock:
            handle, self.handle = self.handle, None
        if handle:
            self.kernel.CloseHandle(handle)


def resume_windows_process(process: subprocess.Popen) -> None:
    import ctypes
    from ctypes import wintypes

    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes, resume.restype = [wintypes.HANDLE], ctypes.c_long
    if resume(int(process._handle)) != 0:
        raise OSError("could not resume suspended worker")


def close_process_job(process: subprocess.Popen) -> bool:
    job = getattr(process, "_alethe_job", None)
    if job is None:
        return False
    job.close()
    return True


def pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = windows_kernel()
        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == WINDOWS_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def stop_windows_pid(pid: int) -> None:
    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=PROCESS_STOP_TIMEOUT_SECONDS, check=False,
        )
        if result.returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    if not pid_alive(pid):
        return
    import ctypes

    kernel = windows_kernel()
    handle = kernel.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        raise PlanError(f"cannot stop worker PID {pid}: {ctypes.WinError(ctypes.get_last_error())}")
    try:
        if not kernel.TerminateProcess(handle, 1):
            raise PlanError(f"cannot stop worker PID {pid}: {ctypes.WinError(ctypes.get_last_error())}")
    finally:
        kernel.CloseHandle(handle)


def process_start_time(pid: int) -> Optional[str]:
    """Return an OS process identity, never an inference from PID liveness."""
    try:
        if sys.platform.startswith("linux"):
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"{boot}:{fields[19]}"
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel = windows_kernel()
            handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                get_times = kernel.GetProcessTimes
                get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
                get_times.restype = wintypes.BOOL
                times = [wintypes.FILETIME() for _ in range(4)]
                if not get_times(handle, *(ctypes.byref(value) for value in times)):
                    return None
                return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            finally:
                kernel.CloseHandle(handle)
        result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True,
                                text=True, timeout=2, check=False, env={**os.environ, "LC_ALL": "C"})
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def stop_recorded_pid(pid: Any, identity: Optional[str] = None) -> bool:
    if not pid_alive(pid) or pid == os.getpid():
        return True
    if not isinstance(identity, str) or not identity or process_start_time(pid) != identity:
        return False
    if os.name == "nt":
        stop_windows_pid(pid)
        return True
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return True


def effective_run_state(state: Dict[str, Any]) -> Dict[str, Any]:
    runner_pid = state.get("runnerPid")
    if state.get("status") != "running" or runner_pid is None or pid_alive(runner_pid):
        return state
    workers = {
        key: {**entry, "status": "interrupted"} if entry.get("status") in ("running", "queued") else entry
        for key, entry in state["workers"].items()
    }
    return {**state, "status": "interrupted", "workers": workers}


def start_process(
    args: Sequence[str],
    cwd: Path,
    stdin: Any,
    stdout: Any,
    stderr: Any,
    env: Optional[Dict[str, str]] = None,
) -> subprocess.Popen:
    refuse_batch_arguments(args)
    options: Dict[str, Any] = {
        "args": list(args),
        "cwd": str(cwd),
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "shell": False,
        "env": env,
    }
    job = None
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            job = WindowsJob()
        except OSError:
            pass
        if job is not None:
            # Assign before resuming so descendants inherit job ownership.
            options["creationflags"] |= WINDOWS_CREATE_SUSPENDED
    else:
        options["start_new_session"] = True
    try:
        process = subprocess.Popen(**options)
    except BaseException:
        if job is not None:
            job.close()
        raise
    if job is not None:
        try:
            try:
                job.assign(process)
                process._alethe_job = job
            except OSError:
                job.close()
            resume_windows_process(process)
        except BaseException:
            job.close()
            process.kill()
            process.wait()
            raise
    return process


def stop_process_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        if not close_process_job(process):
            stop_windows_pid(process.pid)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def feed_stdin(stream: Any, data: bytes) -> None:
    def write() -> None:
        try:
            stream.write(data)
            stream.close()
        except (OSError, ValueError):
            pass

    threading.Thread(target=write, daemon=True).start()


def exit_code_of(process: subprocess.Popen) -> int:
    return process.returncode if process.returncode is not None else -1


def stop_requested(run_dir: Path, state: Optional["BatchState"] = None) -> bool:
    if (run_dir / STOP_FILE).exists():
        return True
    extra = state.value.get("parentStopFile") if state is not None else None
    return bool(extra and Path(extra).exists())


def watch_process(
    process: subprocess.Popen,
    worker_id: str,
    timeout: int,
    idle_timeout: Optional[int],
    logs: Sequence[Path],
    state: Optional["BatchState"],
    stop_path: Optional[Path] = None,
) -> Tuple[int, Optional[str]]:
    started = time.monotonic()
    last_size = 0
    last_change = last_refresh = started
    stop_files = [
        p for p in (stop_path or (state.path.parent / STOP_FILE if state is not None else None),) if p is not None
    ]
    if state is not None and state.value.get("parentStopFile"):
        stop_files.append(Path(state.value["parentStopFile"]))
    while True:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            stop_process_tree(process)
            return exit_code_of(process), "timed_out"
        try:
            code = process.wait(timeout=min(POLL_SECONDS, remaining))
            return code, "stopped" if any(p.exists() for p in stop_files) else None
        except subprocess.TimeoutExpired:
            pass
        if any(p.exists() for p in stop_files):
            stop_process_tree(process)
            return exit_code_of(process), "stopped"
        now = time.monotonic()
        size = sum(file_bytes(path) for path in logs)
        if size != last_size:
            last_size, last_change = size, now
        if idle_timeout is not None and now - last_change >= idle_timeout:
            stop_process_tree(process)
            return exit_code_of(process), "stalled"
        if state is not None and now - last_refresh >= STATE_REFRESH_SECONDS:
            last_refresh = now
            try:
                state.update_worker(worker_id, {"outputBytes": size, "idleSeconds": round(now - last_change)})
            except OSError:
                pass


def json_values(text: str, output_format: str) -> List[Any]:
    if not text.strip():
        return []
    if output_format == "json":
        try:
            return [json.loads(text)]
        except json.JSONDecodeError:
            pass
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return [json.loads(line)]
                except json.JSONDecodeError:
                    continue
        return []
    if output_format == "jsonl":
        values = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                values.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return values
    return []


def text_from_value(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        return ""
    for key in ("result", "output", "text", "content", "response"):
        text = value.get(key)
        if isinstance(text, str) and text.strip():
            return text.strip()
    message = value.get("message")
    if isinstance(message, str):
        return message.strip()
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict) and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            return "".join(parts).strip()
    for key in ("part", "data", "response"):
        nested = value.get(key)
        if isinstance(nested, dict):
            text = text_from_value(nested)
            if text:
                return text
    return ""


def result_text_from_values(values: Sequence[Any]) -> str:
    for value in reversed(values):
        if isinstance(value, dict) and value.get("type") == "result":
            text = text_from_value(value)
            if text:
                return text
    chunks = []
    for value in values:
        if not isinstance(value, dict):
            continue
        kind = value.get("type") or value.get("role")
        if kind not in ("assistant", "message", "text", "output"):
            continue
        text = text_from_value(value)
        if text:
            chunks.append(text)
    if chunks:
        return "\n".join(chunks).strip()
    for value in reversed(values):
        if isinstance(value, dict) and value.get("type") in ("rate_limit_event", "system"):
            continue
        text = text_from_value(value)
        if text:
            return text
    return ""


def extract_session(values: Sequence[Any]) -> Optional[str]:
    for value in reversed(values):
        if not isinstance(value, dict):
            continue
        for key in (
            "session_id",
            "sessionId",
            "sessionID",
            "conversation_id",
            "conversationId",
            "thread_id",
        ):
            session = value.get(key)
            if isinstance(session, str) and session.strip():
                return session.strip()
    return None


def extract_metrics(values: Sequence[Any]) -> Dict[str, Any]:
    metrics: Dict[str, Any] = {}
    turns = []
    final = None
    cumulative = None
    partial = None
    for value in values:
        if not isinstance(value, dict):
            continue
        usage = value.get("usage") or value.get("tokenUsage") or value.get("token_usage")
        payload = value.get("payload") if isinstance(value.get("payload"), dict) else value
        if payload.get("type") == "token_count":
            info = payload.get("info") or {}
            usage = info.get("total_token_usage") or info.get("last_token_usage") or usage
            if info.get("total_token_usage"):
                cumulative = normalized_usage(info["total_token_usage"])
        message = value.get("message")
        if not usage and isinstance(message, dict):
            usage = message.get("usage")
        if isinstance(usage, dict) and usage:
            metrics["usage"] = normalized_usage(usage)
            if value.get("type") == "turn.completed":
                turns.append(normalized_usage(usage))
                partial = None
            else:
                partial = metrics["usage"]
            if value.get("type") == "result":
                final = metrics["usage"]
        cost = number(value.get("total_cost_usd"))
        if cost is not None:
            metrics["totalCostUsd"] = cost
        models = value.get("modelUsage")
        if isinstance(models, dict):
            metrics["costByModel"] = {str(model): data["costUSD"] for model, data in models.items()
                if isinstance(data, dict) and number(data.get("costUSD")) is not None}
        part = value.get("part")
        if isinstance(part, dict):
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                metrics["usage"] = normalized_usage(tokens)
            part_cost = number(part.get("cost"))
            if part_cost is not None:
                metrics["totalCostUsd"] = part_cost
    if turns:
        counted = turns + ([partial] if partial is not None and cumulative is None else [])
        metrics["usage"] = {key: sum(turn.get(key, 0) for turn in counted) for key in set().union(*counted)}
    if cumulative is not None:
        metrics["usage"] = cumulative
    if final is not None:
        metrics["usage"] = final
    return metrics


def classify_result(
    provider: str,
    output_format: str,
    stdout_path: Path,
    result_path: Path,
    exit_code: int,
    timed_out: bool,
    mode: Optional[str] = None,
) -> Tuple[str, str, List[Any], Optional[str]]:
    stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
    values = json_values(stdout_text, output_format)
    error: Optional[str] = None
    text = ""

    if result_path.is_file():
        text = result_path.read_text(encoding="utf-8", errors="replace").strip()
    else:
        text = stdout_text.strip() if output_format == "text" else result_text_from_values(values)
        if text:
            result_path.write_text(text + "\n", encoding="utf-8")

    if timed_out:
        return "timed_out", text, values, "worker exceeded its deadline"
    if exit_code != 0:
        return "failed", text, values, f"worker exited with status {exit_code}"
    if output_format in ("json", "jsonl") and not values:
        return "failed", text, values, "worker output was not valid structured JSON"
    if provider in ("claude", "agy") and values:
        final = next((value for value in reversed(values) if not isinstance(value, dict)
                      or value.get("type") not in ("rate_limit_event", "system")), None)
        if isinstance(final, dict):
            if final.get("is_error") is True or str(final.get("subtype", "")).startswith("error"):
                error = f"worker returned {final.get('subtype', 'an error result')}"
            if provider == "claude" and final.get("type") != "result":
                error = "Claude output did not end with a result object"
    if not text and extract_details(values)["permissionDenials"]:
        error = "permission denied: worker produced no result after denied actions"
    if error:
        return "failed", text, values, error
    if not text:
        return "failed", text, values, "worker produced no final result"
    handoff = parse_handoff(text)
    if (
        provider == "agy"
        and mode == "read-only"
        and handoff["workerStatus"] is None
        and handoff["workerSummary"] is None
        and extract_details(values)["permissionDenials"]
    ):
        return "failed", text, values, "incomplete: worker stopped after a denied action without a STATUS/SUMMARY handoff"
    return "succeeded", text, values, None


def capture_diff(cwd: Path, worker_dir: Path, isolated: bool) -> Tuple[Optional[Path], Optional[str]]:
    if not in_git_worktree(cwd):
        return None, None
    try:
        run_git(cwd, ["rev-parse", "--verify", "--quiet", "HEAD"], timeout=30)
    except PlanError:
        return None, "the repository has no commits yet, so there is no diff to capture"
    try:
        if isolated:
            untracked = run_git(cwd, ["ls-files", "--others", "--exclude-standard", "-z"])
            paths = [
                decoded
                for value in untracked.split(b"\0")
                if value
                for decoded in (value.decode("utf-8", errors="surrogateescape"),)
                if not is_attachment_path(decoded)
            ]
            if paths:
                run_git(cwd, ["add", "-N", "--", *paths])
        status = run_git(cwd, ["status", "--short"])
        (worker_dir / "status.txt").write_bytes(status)
        patch = run_git(cwd, ["diff", "--binary", "HEAD"])
    except PlanError as error:
        return None, str(error)
    if not patch.strip():
        return None, None
    diff_path = worker_dir / "diff.patch"
    diff_path.write_bytes(patch)
    return diff_path, None


RED_ONLY_PROMPT = (
    "You stopped at TDD red. Implement the production code so the new tests pass; do not weaken the tests."
)


def red_only_diff(cwd: Path, result_text: str, acceptance: Optional[Dict[str, Any]]) -> bool:
    """Require failing checks (or an explicit red handoff) and a nonempty test-only diff."""
    failed = acceptance is not None and acceptance.get("passed") is False
    reported_red = re.search(
        r"\b(?:tests?\s+(?:(?:are|is|still|now|currently)\s+)*(?:fail(?:s|ing|ed)?|red)\b"
        r"|(?:new\s+)?tests?\s+(?:do(?:es)?\s+not|don't|doesn't)\s+pass\b"
        r"|failing\s+(?:new\s+)?tests?\b|TDD\s+red\b|red\s+phase\b"
        r"|FAILED\s*\((?:failures|errors)=)", result_text, re.IGNORECASE,
    )
    if not failed and not reported_red:
        return False
    try:
        paths = [path for path in run_git(cwd, ["diff", "--no-renames", "--name-only", "-z", "HEAD"])
                 .decode("utf-8", errors="surrogateescape").split("\0") if path and not is_attachment_path(path)]
    except PlanError:
        return False
    return bool(paths) and all(
        any(part.lower() in {"tests", "test", "spec", "__tests__"} for part in path.replace("\\", "/").split("/")[:-1])
        or re.search(r"test|spec", path.replace("\\", "/").rsplit("/", 1)[-1], re.IGNORECASE)
        for path in paths
    )


def checkout_changed(cwd: Path) -> bool:
    try:
        return bool(run_git(cwd, ["status", "--porcelain", "--untracked-files=all"], timeout=60).strip())
    except PlanError:
        return False


def checkout_root(cwd: Path) -> Optional[Path]:
    try:
        return Path(run_git(cwd, ["rev-parse", "--show-toplevel"], timeout=30).decode().strip()).resolve()
    except PlanError:
        return None


def file_fingerprint(path: Path) -> str:
    try:
        if path.is_symlink():
            return "link:" + os.readlink(path)
        if path.is_dir():
            return "dir"
        size = path.stat().st_size
        if size > FINGERPRINT_MAX_BYTES:
            return f"size:{size}:{path.stat().st_mtime_ns}"
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "missing"


def checkout_snapshot(root: Path, ignore: Sequence[Path] = ()) -> Optional[Dict[str, str]]:
    try:
        raw = run_git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=all"], timeout=120)
    except PlanError:
        return None
    tokens = raw.decode("utf-8", errors="surrogateescape").split("\0")
    entries: Dict[str, str] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 4:
            continue
        code, path = token[:2], token[3:]
        if "R" in code or "C" in code:
            index += 1
        if is_attachment_path(path):
            continue
        absolute = root / path
        if any(is_inside(absolute, folder) for folder in ignore):
            continue
        entries[path] = f"{code}:{file_fingerprint(absolute)}"
        if len(entries) > SNAPSHOT_LIMIT:
            return None
    return entries


def changed_paths(before: Dict[str, str], after: Dict[str, str]) -> List[str]:
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


@functools.lru_cache(maxsize=512)
def path_pattern(pattern: str) -> "re.Pattern[str]":
    """Gitignore-like: ** spans folders, * stays in one; a pattern without / matches at any depth."""
    body = ""
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            body += "(?:.*/)?"
            index += 3
        elif pattern.startswith("**", index):
            body += ".*"
            index += 2
        elif pattern[index] == "*":
            body += "[^/]*"
            index += 1
        elif pattern[index] == "?":
            body += "[^/]"
            index += 1
        else:
            body += re.escape(pattern[index])
            index += 1
    prefix = "" if "/" in pattern else "(?:.*/)?"
    return re.compile(f"^{prefix}{body}(?:/.*)?$", re.IGNORECASE if os.name == "nt" else 0)


def matches_any(path: str, patterns: Sequence[str]) -> bool:
    return any(path_pattern(pattern).match(path) for pattern in patterns)


# A drive letter glued to a name ("C:Users", "C*Herd...") or a reserved character, including the
# U+F000 private-use stand-ins that Cygwin, MSYS and WSL write for characters Windows refuses.
JUNK_NAME = re.compile(r"(?:^|/)[A-Za-z][:*\uf03a\uf02a]|[:*?<>|\\\"\x00-\x1f\uf001-\uf07f]")


def path_guard_violations(
    guard: Dict[str, Any], before: Dict[str, str], after: Dict[str, str]
) -> List[Dict[str, str]]:
    violations = []
    for path in changed_paths(before, after):
        if is_attachment_path(path):
            continue
        # A path is tracked unless git lists it as untracked; clean tracked files are absent from status.
        code = after.get(path) or before.get(path, "")
        existed = not code.startswith("??") and not code.startswith("A")
        if JUNK_NAME.search(path):
            reason = "junk name (drive letter or reserved character)"
        elif matches_any(path, guard["forbidden"]):
            reason = "forbidden path"
        elif existed and guard["frozen"] and matches_any(path, guard["frozen"]):
            reason = "existing file in a frozen path"
        elif guard["allowed"] is not None and not matches_any(path, guard["allowed"]):
            reason = "outside allowedPaths" + (" (untracked file)" if path not in before and after.get(path, "").startswith("??") else "")
        else:
            continue
        violations.append({"path": path, "reason": reason})
    return violations[:MAX_LISTED_PATHS]


def acceptance_environment() -> Dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if key != "CLAUDECODE" and key != WORKER_ENV_FLAG}
    environment.setdefault("PYTHONUTF8", "1")
    environment.setdefault("PYTHONIOENCODING", "utf-8")
    return environment


def run_step_commands(
    steps: Sequence[Dict[str, Any]],
    target: Path,
    log_path: Path,
    *,
    environment: Optional[Dict[str, str]] = None,
    registry: Optional["ProcessRegistry"] = None,
    stop_path: Optional[Path] = None,
    parent_stop_path: Optional[Path] = None,
    tracker: Optional["BudgetTracker"] = None,
    unit_tracker: Optional["BudgetTracker"] = None,
) -> List[Dict[str, Any]]:
    """Run command steps in order; a failure is recorded and never stops the caller."""
    env = acceptance_environment() if environment is None else environment
    stop_paths = [path for path in (stop_path, parent_stop_path) if path is not None]
    records: List[Dict[str, Any]] = []
    with log_path.open("wb", buffering=0) as log_file:
        for step in steps:
            if any(path.exists() for path in stop_paths) or (registry is not None and registry.stopping):
                break
            step_timeout: float = step["timeoutSeconds"]
            remaining_wall = _min_remaining_wall(tracker, unit_tracker)
            if remaining_wall is not None:
                if remaining_wall <= 0:
                    break
                step_timeout = min(step_timeout, remaining_wall)
            record: Dict[str, Any] = {"command": [step["command"], *step["args"]], "exitCode": None, "timedOut": False}
            process: Optional[subprocess.Popen] = None
            registered = False
            try:
                launch = [*launch_command(resolve_executable(step["command"])), *step["args"]]
                process = start_process(launch, target, subprocess.DEVNULL, log_file, subprocess.STDOUT, env)
                if registry is not None:
                    registry.add(process)
                    registered = True
                deadline = time.monotonic() + step_timeout
                while True:
                    if any(path.exists() for path in stop_paths) or (registry is not None and registry.stopping):
                        stop_process_tree(process)
                        record["stopped"] = True
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        stop_process_tree(process)
                        record["timedOut"] = True
                        break
                    try:
                        record["exitCode"] = process.wait(timeout=min(POLL_SECONDS, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        pass
            except (OSError, PlanError) as error:
                record["error"] = str(error)
                log_file.write(f"{step['command']}: {error}\n".encode("utf-8", errors="replace"))
            finally:
                if process is not None:
                    close_process_job(process)
                    if registered and registry is not None:
                        registry.remove(process)
            records.append(record)
            if record.get("stopped"):
                break
    return records


@contextlib.contextmanager
def acceptance_lock(acceptance: Optional[Dict[str, Any]], timeout: Optional[float] = None):
    """Machine-wide advisory lock; OS ownership also releases it on process death."""
    name = (acceptance or {}).get("lock")
    if not name:
        yield
        return
    timeout = (acceptance or {}).get("timeoutSeconds", DEFAULT_ACCEPTANCE_TIMEOUT) if timeout is None else timeout
    root = orchestrations_home() / "locks"
    root.mkdir(parents=True, exist_ok=True)
    path = root / (hashlib.sha256(name.encode("utf-8")).hexdigest() + ".lock")
    with path.open("a+b") as handle:
        if path.stat().st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise PlanError(f"Timed out waiting for acceptance lock {name!r} after {timeout}s")
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run_prepare(acceptance: Dict[str, Any], cwd: Path, worker_dir: Path) -> List[Dict[str, Any]]:
    """Run the prepare commands in order; a failure is recorded and never stops the acceptance check."""
    target = cwd / acceptance["cwd"] if acceptance["cwd"] else cwd
    return run_step_commands(acceptance["prepare"], target, worker_dir / "prepare.log")


def run_worktree_setup(
    steps: Sequence[Dict[str, Any]],
    cwd: Path,
    worker_dir: Path,
    *,
    trust: Optional[Dict[str, Any]] = None,
    registry: Optional["ProcessRegistry"] = None,
    stop_path: Optional[Path] = None,
    parent_stop_path: Optional[Path] = None,
    tracker: Optional["BudgetTracker"] = None,
    unit_tracker: Optional["BudgetTracker"] = None,
) -> List[Dict[str, Any]]:
    """Run worktree setup commands in order before the worker starts; failures are recorded and do not stop it."""
    return run_step_commands(
        steps,
        cwd,
        worker_dir / "worktree-setup.log",
        environment=worker_environment("custom", trust),
        registry=registry,
        stop_path=stop_path,
        parent_stop_path=parent_stop_path,
        tracker=tracker,
        unit_tracker=unit_tracker,
    )


def run_acceptance(acceptance: Dict[str, Any], cwd: Path, worker_dir: Path) -> Dict[str, Any]:
    target = cwd / acceptance["cwd"] if acceptance["cwd"] else cwd
    log_path = worker_dir / "acceptance.log"
    record: Dict[str, Any] = {
        "command": [acceptance["command"], *acceptance["args"]], "cwd": str(target),
        "exitCode": None, "timedOut": False, "durationSeconds": 0.0, "logPath": str(log_path), "tail": "", "error": None,
    }
    if acceptance.get("lock"):
        record["lock"] = acceptance["lock"]
    started = time.monotonic()
    environment = acceptance_environment()
    try:
        launch = [*launch_command(resolve_executable(acceptance["command"])), *acceptance["args"]]
        with log_path.open("wb") as log_file:
            process = start_process(launch, target, subprocess.DEVNULL, log_file, subprocess.STDOUT, environment)
            try:
                record["exitCode"] = process.wait(timeout=acceptance["timeoutSeconds"])
            except subprocess.TimeoutExpired:
                stop_process_tree(process)
                record["timedOut"] = True
            finally:
                close_process_job(process)
    except (OSError, PlanError) as error:
        record["error"] = str(error)
    record["durationSeconds"] = round(time.monotonic() - started, 3)
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    record["tail"] = text[-ACCEPTANCE_TAIL_CHARS:]
    record["passed"] = record["exitCode"] == 0 and not record["timedOut"] and record["error"] is None
    return record


class CheckoutRegistry:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active: Dict[Path, Dict[str, str]] = {}
        self.overlaps: Dict[str, Dict[str, str]] = {}

    def enter(self, root: Path, worker_id: str, mode: str) -> None:
        with self.lock:
            active = self.active.setdefault(root, {})
            mine = self.overlaps.setdefault(worker_id, {})
            for other, other_mode in active.items():
                mine[other] = other_mode
                self.overlaps.setdefault(other, {})[worker_id] = mode
            active[worker_id] = mode

    def leave(self, root: Path, worker_id: str) -> Dict[str, str]:
        with self.lock:
            self.active.get(root, {}).pop(worker_id, None)
            return dict(self.overlaps.pop(worker_id, {}))


def parse_handoff(text: str) -> Dict[str, Any]:
    status = verdict = summary = None
    for match in HANDOFF_LINE.finditer(text or ""):
        key, value = match.group(1).upper(), match.group(2).strip()
        if key == "STATUS":
            candidate = value.split()[0].strip(".,;:").upper()
            status = candidate if candidate in WORKER_STATUSES else status
        elif key == "VERDICT":
            candidate = re.sub(r"[\s-]+", "_", value.strip(".,;: ")).upper()
            verdict = next((option for option in VERDICTS if candidate.startswith(option)), verdict)
        else:
            summary = value
    if summary and len(summary) > NOTE_LIMITS["workerWhy"]:
        summary = summary[: NOTE_LIMITS["workerWhy"] - 3].rstrip() + "..."
    blocked_parts = [
        {"id": match.group(1).strip(), "reason": match.group(2).strip()}
        for match in BLOCKED_PART_LINE.finditer(text or "")
    ]
    result: Dict[str, Any] = {"workerStatus": status, "workerSummary": summary, "verdict": verdict}
    if blocked_parts:
        result["blockedParts"] = blocked_parts
    return result


def extract_details(values: Sequence[Any]) -> Dict[str, List[str]]:
    denials: List[str] = []
    billed: List[str] = []
    for value in values:
        if not isinstance(value, dict):
            continue
        for raw in (value.get("permission_denials"), value.get("denied_actions")):
            if isinstance(raw, list):
                denials.extend(str(item.get("tool_name") or item.get("toolName") or item.get("display_name")
                                   or item.get("action") or item.get("tool") or "tool") if isinstance(item, dict)
                              else item if isinstance(item, str) else "tool" for item in raw)
        usage = value.get("modelUsage")
        if isinstance(usage, dict) and usage:
            billed = sorted(str(key) for key in usage)
    return {"permissionDenials": denials, "billedModels": billed}


def tail_text(path: Path, lines: int = 20) -> str:
    size = file_bytes(path)
    if not size:
        return ""
    with path.open("rb") as handle:
        handle.seek(max(0, size - 65536))
        text = handle.read().decode("utf-8", errors="replace")
    kept = [line for line in text.splitlines() if line.strip()]
    return "\n".join(kept[-lines:])


def classify_failure(
    status: str, error: Optional[str], stderr_path: Path, result_text: str, stalled: bool
) -> Tuple[Optional[str], Optional[str]]:
    if status == "succeeded":
        return None, None
    if stalled:
        return "stalled", None
    if status == "timed_out":
        return "timed_out", None
    if str(error or "").startswith("executable not found"):
        return "not_installed", None
    if str(error or "").startswith("incomplete:"):
        return "incomplete", None
    text = "\n".join(part for part in (error or "", tail_text(stderr_path), (result_text or "")[-4000:]) if part)
    for kind, pattern in FAILURE_PATTERNS:
        if pattern.search(text):
            if kind != "rate_limited":
                return kind, None
            reset = re.search(r"\b(?:resets?|try again|retry)\b[^\n.]{0,60}", text, re.IGNORECASE)
            return kind, reset.group(0).strip() if reset else None
    if "structured JSON" in str(error) or "result object" in str(error):
        return "invalid_output", None
    if "no final result" in str(error):
        return "no_result", None
    return "error", None


class BatchState:
    def __init__(self, path: Path, initial: Dict[str, Any]) -> None:
        self.path = path
        self.value = initial
        self.lock = threading.Lock()
        atomic_write_json(self.path, self.value)

    def update_worker(self, worker_id: str, patch: Dict[str, Any]) -> None:
        with self.lock:
            self.value["workers"][worker_id].update(patch)
            atomic_write_json(self.path, self.value)

    def update_budget(self, usage: Dict[str, Any]) -> None:
        with self.lock:
            self.value["budgetUsage"] = usage
            atomic_write_json(self.path, self.value)

    def finish(self, status: str, extra: Optional[Dict[str, Any]] = None) -> None:
        with self.lock:
            self.value["status"] = status
            self.value["finishedAt"] = now_iso()
            if extra:
                self.value.update(extra)
            atomic_write_json(self.path, self.value)


class ProcessRegistry:
    def __init__(self) -> None:
        self.processes: Dict[int, subprocess.Popen] = {}
        self.stopping = False
        self.lock = threading.Lock()

    def add(self, process: subprocess.Popen) -> None:
        with self.lock:
            self.processes[process.pid] = process
            stopping = self.stopping
        if stopping:
            stop_process_tree(process)

    def remove(self, process: subprocess.Popen) -> None:
        with self.lock:
            self.processes.pop(process.pid, None)

    def stop_all(self) -> None:
        with self.lock:
            processes = list(self.processes.values())
            self.stopping = True
        for process in processes:
            stop_process_tree(process)


def orchestration_refusal(
    limits: Dict[str, Any],
    used: Dict[str, Any],
    calls: int = 0,
    cost: Optional[float] = None,
    tokens: Optional[int] = None,
) -> Optional[str]:
    max_calls = limits.get("maxCalls")
    if max_calls is not None and int(used.get("calls") or 0) + calls >= max_calls:
        return f"orchestration budget maxCalls {max_calls} exhausted"
    spent = [value for value in (number(used.get("reportedCostUsd")), cost) if value is not None]
    max_cost = limits.get("maxReportedCostUsd")
    if max_cost is not None and spent and sum(spent) >= max_cost:
        return f"orchestration budget maxReportedCostUsd {max_cost} exhausted"
    counted = [value for value in (number(used.get("reportedTokens")), tokens) if value is not None]
    max_tokens = limits.get("maxReportedTokens")
    if max_tokens is not None and counted and sum(counted) >= max_tokens:
        return f"orchestration budget maxReportedTokens {max_tokens} exhausted"
    return None


class BudgetTracker:
    """Thread-safe batch budget. Gates are checked at worker submit time, so with
    maxConcurrent > 1 they are approximate: already-running workers finish."""

    def __init__(
        self,
        budget: Dict[str, Any],
        outer: Optional[Dict[str, Any]] = None,
        max_concurrent: int = 1,
        workers: int = 1,
        state: Optional[BatchState] = None,
        forward: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        parents: Sequence["BudgetTracker"] = (),
        parent_prefix: str = "",
    ) -> None:
        self.budget = budget
        self.state = state
        self.forward = forward
        self.parents: Tuple[BudgetTracker, ...] = tuple(parent for parent in parents if parent is not None)
        self.parent_prefix = parent_prefix
        self.outer_limits: Dict[str, Any] = (outer or {}).get("limits", {})
        self.outer_used: Dict[str, Any] = (outer or {}).get("used", {})
        self.max_concurrent = max_concurrent
        self.workers = workers
        self.finished: set = set()
        self.reserved: Dict[str, float] = {}
        self._unforwarded_calls: Dict[str, int] = {}
        self.lock = threading.Lock()
        self.calls = 0
        self.started_clock = time.monotonic()
        self.reported_cost = 0.0
        self.cost_seen = False
        self.reported_tokens = 0
        self.tokens_seen = False

    def _parent_key(self, worker_id: str) -> str:
        return f"{self.parent_prefix}{worker_id}" if self.parent_prefix else f"child:{id(self)}:{worker_id}"

    def _all_parents(self) -> List["BudgetTracker"]:
        seen: List[BudgetTracker] = []
        queue = list(self.parents)
        while queue:
            current = queue.pop(0)
            if current not in seen:
                seen.append(current)
                queue.extend(current.parents)
        return seen

    def remaining_wall(self) -> Optional[float]:
        limits = []
        limit = self.budget.get("maxWallSeconds")
        if limit is not None:
            limits.append(limit - (time.monotonic() - self.started_clock))
        for parent in self.parents:
            parent_wall = parent.remaining_wall()
            if parent_wall is not None:
                limits.append(parent_wall)
        return min(limits) if limits else None

    def remaining_cost(self) -> Optional[float]:
        limits = []
        plan_limit = self.budget.get("maxReportedCostUsd")
        if plan_limit is not None:
            limits.append(plan_limit - self.reported_cost)
        outer_limit = self.outer_limits.get("maxReportedCostUsd")
        if outer_limit is not None:
            limits.append(outer_limit - (number(self.outer_used.get("reportedCostUsd")) or 0) - self.reported_cost)
        return min(limits) if limits else None

    def _own_refusal(self) -> Optional[str]:
        max_calls = self.budget.get("maxCalls")
        if max_calls is not None and self.calls >= max_calls:
            return f"budget maxCalls {max_calls} exhausted"
        max_wall = self.budget.get("maxWallSeconds")
        if max_wall is not None and time.monotonic() - self.started_clock >= max_wall:
            return f"budget maxWallSeconds {max_wall} exhausted"
        max_cost = self.budget.get("maxReportedCostUsd")
        if max_cost is not None and self.cost_seen and self.reported_cost >= max_cost:
            return f"budget maxReportedCostUsd {max_cost} exhausted"
        max_tokens = self.budget.get("maxReportedTokens")
        if max_tokens is not None and self.tokens_seen and self.reported_tokens >= max_tokens:
            return f"budget maxReportedTokens {max_tokens} exhausted"
        return orchestration_refusal(
            self.outer_limits,
            self.outer_used,
            self.calls,
            self.reported_cost if self.cost_seen else None,
            self.reported_tokens if self.tokens_seen else None,
        )

    def refusal(self) -> Optional[str]:
        own = self._own_refusal()
        if own is not None:
            return own
        for parent in self.parents:
            with parent.lock:
                parent_refusal = parent.refusal()
            if parent_refusal is not None:
                return parent_refusal
        return None

    def _free_cost_locked(self) -> Optional[float]:
        remaining = self.remaining_cost()
        return remaining - sum(self.reserved.values()) if remaining is not None else None

    def _commit_admit_locked(self, worker_id: str, cap: Optional[float], *, track_worker: bool = True) -> None:
        if cap is not None:
            self.reserved[worker_id] = cap
        self.calls += 1
        if track_worker:
            self.finished.discard(worker_id)
            self._unforwarded_calls[worker_id] = self._unforwarded_calls.get(worker_id, 0) + 1
        if self.state is not None:
            self.state.update_budget(self.usage_snapshot())

    def admit(self, worker_id: str, wants_cost_cap: bool = False) -> Tuple[Optional[str], Optional[float]]:
        import contextlib

        ancestors = self._all_parents()
        with contextlib.ExitStack() as stack:
            stack.enter_context(self.lock)
            for parent in ancestors:
                stack.enter_context(parent.lock)
            for tracker in (self, *ancestors):
                refusal = tracker._own_refusal()
                if refusal is not None:
                    return refusal, None
            cap = None
            if wants_cost_cap:
                free_values = [
                    value
                    for value in (tracker._free_cost_locked() for tracker in (self, *ancestors))
                    if value is not None
                ]
                if free_values:
                    free = min(free_values)
                    pending = self.workers - len(self.finished - {worker_id})
                    slots = max(1, min(self.max_concurrent, pending) - len(self.reserved))
                    cap = math.floor(max(0.0, free) / slots * 100) / 100
                    if cap < 0.01:
                        return "budget maxReportedCostUsd leaves less than $0.01 for this worker", None
            self._commit_admit_locked(worker_id, cap, track_worker=True)
            child_key = self._parent_key(worker_id)
            for parent in ancestors:
                parent._commit_admit_locked(child_key, cap, track_worker=False)
            return None, cap

    def _record_metrics(self, metrics: Dict[str, Any]) -> None:
        cost = metrics.get("totalCostUsd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            self.cost_seen = True
            self.reported_cost += cost
        tokens = reported_total_tokens(metrics.get("usage"))
        if tokens is not None:
            self.tokens_seen = True
            self.reported_tokens += tokens
        if self.state is not None:
            self.state.update_budget(self.usage_snapshot())

    def charge(self, worker_id: str, metrics: Dict[str, Any]) -> None:
        """Record a completed turn's usage and release its reservation without finishing the worker."""
        with self.lock:
            self.reserved.pop(worker_id, None)
            self._record_metrics(metrics)
            if self._unforwarded_calls.get(worker_id, 0) > 0:
                self._unforwarded_calls[worker_id] -= 1
        child_key = self._parent_key(worker_id)
        for parent in self._all_parents():
            with parent.lock:
                parent.reserved.pop(child_key, None)
                parent._record_metrics(metrics)
        if self.forward is not None:
            self.forward(worker_id, metrics)

    def finish(self, worker_id: str, metrics: Dict[str, Any]) -> None:
        forward_pending = False
        with self.lock:
            if worker_id in self.finished:
                return
            self.finished.add(worker_id)
            self.reserved.pop(worker_id, None)
            self._record_metrics(metrics)
            if self._unforwarded_calls.get(worker_id, 0) > 0:
                self._unforwarded_calls[worker_id] -= 1
                forward_pending = True
        if forward_pending:
            child_key = self._parent_key(worker_id)
            for parent in self._all_parents():
                with parent.lock:
                    parent.reserved.pop(child_key, None)
                    parent._record_metrics(metrics)
            if self.forward is not None:
                self.forward(worker_id, metrics)

    def usage_snapshot(self) -> Dict[str, Any]:
        return {
            "calls": self.calls,
            "wallSeconds": round(time.monotonic() - self.started_clock, 3),
            "reportedCostUsd": round(self.reported_cost, 6) if self.cost_seen else None,
            "reportedTokens": self.reported_tokens if self.tokens_seen else None,
        }

    def usage(self) -> Dict[str, Any]:
        with self.lock:
            return self.usage_snapshot()


def _min_remaining_wall(*trackers: Optional[BudgetTracker]) -> Optional[float]:
    walls = [tracker.remaining_wall() for tracker in trackers if tracker is not None]
    known = [wall for wall in walls if wall is not None]
    return min(known) if known else None


def _admit_with_unit(
    tracker: BudgetTracker,
    unit_tracker: Optional[BudgetTracker],
    worker_id: str,
    wants_cost_cap: bool,
) -> Tuple[Optional[str], Optional[float]]:
    if unit_tracker is None:
        return tracker.admit(worker_id, wants_cost_cap)
    import contextlib

    tracker_ancestors = tracker._all_parents()
    with contextlib.ExitStack() as stack:
        stack.enter_context(tracker.lock)
        for parent in tracker_ancestors:
            stack.enter_context(parent.lock)
        stack.enter_context(unit_tracker.lock)
        for item in (tracker, *tracker_ancestors, unit_tracker):
            refusal = item._own_refusal()
            if refusal is not None:
                return refusal, None
        cap: Optional[float] = None
        if wants_cost_cap:
            caps = []
            tracker_free = [
                value
                for value in (item._free_cost_locked() for item in (tracker, *tracker_ancestors))
                if value is not None
            ]
            if tracker_free:
                pending = tracker.workers - len(tracker.finished - {worker_id})
                slots = max(1, min(tracker.max_concurrent, pending) - len(tracker.reserved))
                caps.append(math.floor(max(0.0, min(tracker_free)) / slots * 100) / 100)
            unit_free = unit_tracker._free_cost_locked()
            if unit_free is not None:
                caps.append(math.floor(max(0.0, unit_free) * 100) / 100)
            if caps:
                cap = min(caps)
                if cap < 0.01:
                    return "budget maxReportedCostUsd leaves less than $0.01 for this worker", None
        tracker._commit_admit_locked(worker_id, cap, track_worker=True)
        child_key = tracker._parent_key(worker_id)
        for parent in tracker_ancestors:
            parent._commit_admit_locked(child_key, cap, track_worker=False)
        unit_tracker._commit_admit_locked(worker_id, cap, track_worker=True)
        return None, cap


class NestedRun:
    """Links a sub-wave run_batch to the parent unit's budget, run folder and STOP file."""

    def __init__(
        self,
        parent_tracker: BudgetTracker,
        parent_worker_id: str,
        parent_run_dir: Path,
        stop_file: Path,
        unit_tracker: Optional[BudgetTracker] = None,
    ) -> None:
        self.parent_tracker = parent_tracker
        self.parent_worker_id = parent_worker_id
        self.parent_run_dir = parent_run_dir
        self.stop_file = stop_file
        self.unit_tracker = unit_tracker


def environment_issue(*texts: Optional[str]) -> Optional[str]:
    for text in texts:
        for line in (text or "").splitlines():
            if ENVIRONMENT_PROBLEM.search(line):
                return line.strip()[:300]
    return None


def provider_limits_path(policy_path: Path) -> Path:
    return policy_path.parent / PROVIDER_LIMITS_FILE


def record_provider_limit(policy_path: Path, provider: str, tools: Sequence[str], evidence: str) -> None:
    """Remember that a provider's sandbox could not reach a tool, so later plans route around it."""
    path = provider_limits_path(policy_path)
    data = read_optional_json(path)
    data = data if isinstance(data, dict) and isinstance(data.get("providers"), dict) else {"version": 1, "providers": {}}
    entry = data["providers"].setdefault(provider, {})
    for tool in tools:
        entry[tool] = {"seenAt": now_iso(), "evidence": evidence}
    atomic_write_json(path, data)


def recent_provider_limits(policy_path: Path, now: Optional[dt.datetime] = None) -> Dict[str, Dict[str, Any]]:
    data = read_optional_json(provider_limits_path(policy_path))
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        return {}
    current = now or dt.datetime.now(dt.timezone.utc)
    recent: Dict[str, Dict[str, Any]] = {}
    for provider, tools in data["providers"].items():
        for tool, entry in (tools.items() if isinstance(tools, dict) else []):
            seen = timestamp(entry.get("seenAt")) if isinstance(entry, dict) else None
            if seen is not None and current - seen < dt.timedelta(days=PROVIDER_LIMIT_DAYS):
                recent.setdefault(provider, {})[tool] = entry
    return recent


def keep_read_only_evidence(root: Path, before: Dict[str, str], after: Dict[str, str], worker_dir: Path) -> List[str]:
    """Keep evidence for changed paths that started clean, without modifying the checkout."""
    changed = [path for path in changed_paths(before, after) if path not in before]
    if not changed:
        return []
    tracked = [path for path in changed if not after.get(path, "").startswith("??")]
    untracked = [path for path in changed if after.get(path, "").startswith("??")]
    if tracked:
        patch = run_git(root, ["diff", "--binary", "HEAD", "--", *tracked])
        (worker_dir / "readonly-violation.patch").write_bytes(patch)
    kept = worker_dir / "readonly-violation"
    for path in untracked:
        source = root / path
        if source.is_file() and not source.is_symlink():
            target = kept / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
    return changed


def revert_read_only_changes(root: Path, before: Dict[str, str], after: Dict[str, str], worker_dir: Path) -> List[str]:
    """Keep evidence, then undo read-only writes in an isolated checkout."""
    changed = keep_read_only_evidence(root, before, after, worker_dir)
    tracked = [path for path in changed if not after.get(path, "").startswith("??")]
    if tracked:
        run_git(root, ["checkout", "HEAD", "--", *tracked])
    for path in changed:
        if after.get(path, "").startswith("??"):
            source = root / path
            if source.is_file() and not source.is_symlink():
                source.unlink()
    return changed


QUOTA_FAILURES = ("quota_low", "rate_limited")


def run_worker_with_failover(
    worker: Dict[str, Any],
    run_id: str,
    run_dir: Path,
    state: BatchState,
    help_cache: Dict[str, str],
    help_lock: threading.Lock,
    registry: ProcessRegistry,
    tracker: BudgetTracker,
    checkouts: CheckoutRegistry,
) -> Dict[str, Any]:
    """Run a unit; with providerSwitch automatic, move it to the next provider when its quota runs out."""
    tried: List[str] = []
    attempts: List[Dict[str, Any]] = list(worker.get("failover") or [])
    original_task = worker.get("originalTask") or worker["task"]
    worker = {**worker, "originalTask": original_task}
    restarted = False
    handoff_error: Optional[str] = None
    attempt = 0
    fix_turns = 0
    red_only_resumed = False
    if worker.get("budget") and worker.get("strategy") != DELEGATE_STRATEGY:
        tracker = BudgetTracker(worker["budget"], max_concurrent=1, workers=1, parents=(tracker,))
    while True:
        outcome = run_worker(worker, run_id if not attempt else f"{run_id}-r{attempt}", run_dir, state,
                             help_cache, help_lock, registry, tracker, checkouts)
        if outcome.get("baseCommit"):
            worker = {**worker, "baseCommit": outcome["baseCommit"]}
        if stop_requested(run_dir, state):
            break
        if worker.get("freeProposal") and outcome.get("failureKind") in {
                "invalid_output", "acceptance_failed", "rate_limited", "error", "timed_out"}:
            try:
                policy_path = Path(state.value["policyPath"])
                policy = load_policy(policy_path)
                usage = usage_payload(policy_path, refresh=False)
                available = available_builtin_providers()
                candidates = [p for p in BUILTIN_PROVIDERS if p in available
                              and p not in policy["conserveProviders"]
                              and p not in usage.get("monthlyBlocked", [])]
                lead = routing.lead_family(os.environ, policy, available)
                first_choice, last_resort = routing.spare_lead_choices(policy, lead)
                target, _, _ = routing.pick_provider(
                    candidates, usage, first_choice, policy["providerOrder"], last_resort=last_resort
                )
                settings = playbook_settings(policy_path) if target else None
            except (OSError, PlanError):
                target = None
            if not target:
                break
            attempt += 1
            keep = run_dir / "workers" / f"{worker['id']}.attempt-{attempt}-freellmapi"
            try:
                os.replace(run_dir / "workers" / worker["id"], keep)
            except OSError:
                break
            reason = "free attempt failed: " + outcome["failureKind"]
            attempts = [*attempts, {"from": "freellmapi", "to": target, "reason": reason, "at": now_iso()}]
            feedback = (outcome.get("acceptance") or {}).get("tail") or outcome.get("error") or reason
            original = copy.deepcopy(worker["freellmOriginal"])
            original_task = original["task"]
            worker = resolve_model_tier({**original, "provider": target, "tier": "cheap",
                                         "model": None, "effort": None, "pinnedModel": False,
                                         "task": original_task + "\n\nPrevious free attempt failed: " + feedback,
                                         "originalTask": original_task, "failover": attempts}, policy, settings)
            worker.pop("reuseWorktree", None)
            continue
        if (worker.get("continued") and worker["isolate"]
                and outcome.get("failureKind") == "acceptance_failed" and not restarted):
            attempt += 1
            worker_dir = run_dir / "workers" / worker["id"]
            keep = run_dir / "workers" / f"{worker['id']}.attempt-{attempt}-{worker['provider']}-continued"
            try:
                os.replace(worker_dir, keep)
            except OSError as error:
                handoff_error = str(error)
                break
            restarted = True
            restart = {**worker, "continued": False, "restarted": True}
            try:
                wt = Path(outcome["worktree"]) if outcome.get("worktree") else None
                if wt is None or not wt.is_dir():
                    raise PlanError("continued attempt has no isolated worktree to reset")
                run_git(wt, ["reset", "--hard", "HEAD"])
                run_git(wt, ["clean", "-fd"])
                restart.update(reuseWorktree=str(wt), task=handoff.restart_brief(
                    original_task, (outcome.get("acceptance") or {}).get("tail", "")))
            except (OSError, PlanError) as error:
                handoff_error = str(error)
                outcome["handoffError"] = handoff_error
                atomic_write_json(keep / "outcome.json", outcome)
                restart.pop("reuseWorktree", None)
                restart["task"] = original_task
            attempts = [*attempts, {"from": worker["provider"], "to": worker["provider"],
                                   "reason": "continued attempt failed acceptance; clean restart",
                                   "restarted": True, "at": now_iso()}]
            worker = {**restart, "failover": attempts}
            continue
        if (
            (outcome.get("failureKind") == "acceptance_failed"
             or (outcome.get("failureKind") == "red_only" and not red_only_resumed))
            and worker.get("mode") == "write"
            and (outcome.get("failureKind") == "red_only"
                 or (worker.get("isolate") and worker.get("acceptance")))
            and not worker.get("freeProposal")
            and (not worker.get("continued") or outcome.get("failureKind") == "red_only")
            and worker.get("strategy") != DELEGATE_STRATEGY
            and (outcome.get("failureKind") == "red_only"
                 or fix_turns < worker.get("acceptanceRetries", 1))
        ):
            is_red = outcome.get("failureKind") == "red_only"
            wt = Path(outcome["worktree"]) if outcome.get("worktree") else (
                Path(worker["cwd"]) if is_red and not worker.get("isolate") else None)
            if wt is None or not wt.is_dir():
                break
            with tracker.lock:
                budget_refusal = tracker.refusal()
            if budget_refusal is not None:
                break
            attempt += 1
            fix_turns += 1
            worker_dir = run_dir / "workers" / worker["id"]
            keep = run_dir / "workers" / f"{worker['id']}.attempt-{attempt}-{worker['provider']}-fix"
            try:
                os.replace(worker_dir, keep)
            except OSError:
                break
            acc = outcome.get("acceptance") or {}
            acc_cmd = command_line(
                acc.get("command") or [worker["acceptance"]["command"], *worker["acceptance"]["args"]]
            ) if worker.get("acceptance") else ""
            acc_tail = acc.get("tail", "")
            reason = "red_only; implement production code" if is_red else f"acceptance failed; fix turn {fix_turns}"
            if is_red:
                red_only_resumed = True
            attempts = [
                *attempts,
                {
                    "from": worker["provider"],
                    "to": worker["provider"],
                    "reason": reason,
                    "fix": True,
                    "at": now_iso(),
                },
            ]
            worker = {
                **worker,
                "reuseWorktree": str(wt),
                "task": (original_task + "\n\n" + RED_ONLY_PROMPT if is_red
                         else handoff.fix_brief(original_task, acc_cmd, acc_tail)),
                "failover": attempts,
            }
            if is_red:
                worker["resume"] = (outcome.get("sessionId") if PROVIDER_CAPABILITIES.get(
                    worker["provider"], {}).get("resume") else None)
            continue
        if outcome.get("failureKind") not in (*QUOTA_FAILURES, "model_unavailable"):
            break
        tried.append(worker["provider"])
        try:
            policy_path = Path(state.value["policyPath"])
            policy = load_policy(policy_path)
            usage = usage_payload(policy_path, refresh=False)
            target = failover_target(worker, usage, policy, tried, True, recent_provider_limits(policy_path))
            settings = playbook_settings(policy_path) if target else None
        except (OSError, PlanError):
            target = None
        if not target:
            break
        attempt += 1
        worker_dir = run_dir / "workers" / worker["id"]
        keep = run_dir / "workers" / f"{worker['id']}.attempt-{attempt}-{worker['provider']}"
        try:
            os.replace(worker_dir, keep)
        except OSError:
            break
        if outcome["failureKind"] == "rate_limited":
            reason = f"{worker['provider']} stopped on its usage limit"
        elif outcome["failureKind"] == "model_unavailable":
            reason = f"model unavailable on {worker['provider']}"
        else:
            reason = f"{worker['provider']} reached quota.stopAt before it started"
        next_worker = {**moved_worker(worker, target, reason, policy, settings),
                       "task": original_task, "continued": False}
        next_worker.pop("reuseWorktree", None)
        if outcome["failureKind"] == "rate_limited" and worker["mode"] == "write" and not restarted:
            try:
                def read_attempt(name: str) -> Optional[str]:
                    try:
                        return (keep / name).read_text(encoding="utf-8", errors="replace")
                    except FileNotFoundError:
                        return None

                package = handoff.build_handoff(worker["provider"], reason, read_attempt("diff.patch"),
                                                read_attempt("status.txt") or "", read_attempt("result.md"))
                package_path = run_dir / "workers" / f"{worker['id']}.handoff-{attempt}.json"
                atomic_write_json(package_path, package)
                if worker["isolate"] and outcome.get("worktree") and Path(outcome["worktree"]).is_dir():
                    next_worker["reuseWorktree"] = outcome["worktree"]
                next_worker.update(task=handoff.continuation_brief(original_task, package), continued=True)
                next_worker["failover"][-1].update(continued=True, handoff=str(package_path))
            except (OSError, PlanError) as error:
                handoff_error = str(error)
                outcome["handoffError"] = handoff_error
                atomic_write_json(keep / "outcome.json", outcome)
                next_worker.pop("reuseWorktree", None)
                if not worker["isolate"]:
                    next_worker["task"] += (
                        f"\n\nA previous attempt on {worker['provider']} stopped at its usage limit and may have left "
                        "partial edits in this checkout. Read `git status` and `git diff` first and continue from them.")
        worker = next_worker
        attempts = worker["failover"]
    if handoff_error is not None:
        outcome["handoffError"] = handoff_error
    if red_only_resumed:
        outcome["redOnlyResumed"] = True
        state.update_worker(worker["id"], {"redOnlyResumed": True})
    if attempts or handoff_error is not None:
        outcome["failover"] = attempts
        atomic_write_json(run_dir / "workers" / worker["id"] / "outcome.json", outcome)
        state.update_worker(worker["id"], {"failover": attempts, **(
            {"handoffError": handoff_error} if handoff_error is not None else {})})
    return outcome


def merge_worker_metrics(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """Combine usage and cost metrics from an initial turn and a finalize turn."""
    merged = copy.deepcopy(base)
    base_cost = number(merged.get("totalCostUsd"))
    extra_cost = number(extra.get("totalCostUsd"))
    if base_cost is not None or extra_cost is not None:
        merged["totalCostUsd"] = round((base_cost or 0.0) + (extra_cost or 0.0), 6)
    base_usage = merged.get("usage") if isinstance(merged.get("usage"), dict) else {}
    extra_usage = extra.get("usage") if isinstance(extra.get("usage"), dict) else {}
    if base_usage or extra_usage:
        keys = set(base_usage) | set(extra_usage)
        merged["usage"] = {key: int(base_usage.get(key, 0)) + int(extra_usage.get(key, 0)) for key in keys}
    return merged


def resume_session_turn(
    worker: Dict[str, Any],
    session_id: str,
    prompt: str,
    worker_dir: Path,
    run_dir: Path,
    cwd: Path,
    tag: str,
    tracker: BudgetTracker,
    policy: Dict[str, Any],
    *,
    help_cache: Optional[Dict[str, str]] = None,
    help_lock: Optional[threading.Lock] = None,
    registry: Optional[ProcessRegistry] = None,
    state: Optional[BatchState] = None,
    unit_tracker: Optional[BudgetTracker] = None,
) -> Dict[str, Any]:
    """Run one resumed turn for an existing worker session, charging budget and returning turn results."""
    if not PROVIDER_CAPABILITIES.get(worker["provider"], {}).get("resume"):
        return {"status": "skipped", "reason": "no resume", "text": "", "sessionId": None, "metrics": {}, "changed": []}
    if not session_id:
        return {"status": "skipped", "reason": "no sessionId", "text": "", "sessionId": None, "metrics": {}, "changed": []}
    if stop_requested(run_dir, state):
        return {"status": "skipped", "reason": "stopped on request", "text": "", "sessionId": None, "metrics": {}, "changed": []}

    worker_id = worker["id"]
    refusal, cost_cap = _admit_with_unit(tracker, unit_tracker, worker_id, worker["provider"] == "claude")
    if refusal is not None:
        return {"status": "skipped", "reason": refusal, "text": "", "sessionId": None, "metrics": {}, "changed": []}

    cache = help_cache if help_cache is not None else {}
    lock = help_lock if help_lock is not None else threading.Lock()
    proc_registry = registry if registry is not None else ProcessRegistry()
    process: Optional[subprocess.Popen] = None
    turn_metrics: Dict[str, Any] = {}
    changed: List[str] = []
    prior_result: Optional[bytes] = None
    turn_result_path: Optional[Path] = None
    try:
        turn_root = checkout_root(cwd)
        turn_before = checkout_snapshot(turn_root, ignore=[run_dir]) if turn_root else None
        turn_worker = {**worker, "resume": session_id, "task": prompt}
        turn_stdout = worker_dir / f"{tag}-stdout.log"
        turn_stderr = worker_dir / f"{tag}-stderr.log"
        (worker_dir / f"{tag}-prompt.txt").write_text(prompt, encoding="utf-8")
        turn_timeout = worker["timeoutSeconds"]
        remaining_wall = _min_remaining_wall(tracker, unit_tracker)
        if remaining_wall is not None:
            turn_timeout = max(1, int(min(turn_timeout, remaining_wall)))
        turn_args, stdin_prompt, output_format, turn_result_path = build_invocation(
            turn_worker, cwd, worker_dir, cache, lock, turn_timeout, cost_cap
        )
        if turn_result_path.is_file():
            prior_result = turn_result_path.read_bytes()
            turn_result_path.unlink()
        with turn_stdout.open("wb") as out_file, turn_stderr.open("wb") as err_file:
            stdin_mode = subprocess.PIPE if stdin_prompt else subprocess.DEVNULL
            env = worker_environment(worker["provider"], worker.get("trust"))
            process = start_process(turn_args, cwd, stdin_mode, out_file, err_file, env)
            proc_registry.add(process)
            if stdin_prompt and process.stdin is not None:
                feed_stdin(process.stdin, prompt.encode("utf-8"))
            exit_code, ended = watch_process(
                process, worker_id, turn_timeout,
                None if worker["provider"] == "agy" else worker["idleTimeoutSeconds"],
                (turn_stdout, turn_stderr), state, stop_path=run_dir / STOP_FILE,
            )
            close_process_job(process)
            proc_registry.remove(process)
            process = None
        turn_status, turn_text, turn_values, turn_error = classify_result(
            worker["provider"], output_format, turn_stdout, turn_result_path,
            exit_code, ended is not None, mode=worker["mode"],
        )
        if ended == "stalled":
            turn_error = f"worker printed nothing for {worker['idleTimeoutSeconds']}s"
        turn_metrics = extract_metrics(turn_values)
        turn_after = checkout_snapshot(turn_root, ignore=[run_dir]) if turn_root and turn_before is not None else None
        changed = changed_paths(turn_before, turn_after) if turn_before is not None and turn_after is not None else []
        if turn_status == "succeeded" and turn_text:
            return {
                "status": "ok",
                "reason": None,
                "text": turn_text,
                "sessionId": extract_session(turn_values),
                "metrics": turn_metrics,
                "changed": changed,
            }
        if prior_result is not None and turn_result_path is not None:
            turn_result_path.write_bytes(prior_result)
        return {
            "status": "failed",
            "reason": turn_error or "worker produced no final result",
            "text": turn_text,
            "sessionId": extract_session(turn_values),
            "metrics": turn_metrics,
            "changed": changed,
        }
    except Exception as exc:
        if process is not None:
            stop_process_tree(process)
            proc_registry.remove(process)
        if prior_result is not None and turn_result_path is not None:
            turn_result_path.write_bytes(prior_result)
        return {
            "status": "failed",
            "reason": str(exc),
            "text": "",
            "sessionId": None,
            "metrics": turn_metrics,
            "changed": changed,
        }
    finally:
        tracker.charge(worker_id, turn_metrics)
        if unit_tracker is not None:
            unit_tracker.charge(worker_id, turn_metrics)


def _validate_extracted_subplan(
    worktree: Path,
    worker: Dict[str, Any],
    children_budget: Dict[str, Any],
    policy: Dict[str, Any],
    policy_path: Path,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    raw, json_error = extract_subplan(worktree)
    if json_error is not None:
        return None, json_error
    if raw is None:
        return None, f"missing {SUBPLAN_FILE}"
    try:
        return validate_subplan(raw, worker, children_budget, policy, policy_path, worktree), None
    except PlanError as plan_error:
        return None, str(plan_error)


def _diff_patch_files(worktree: Path, diff_path: Path) -> List[str]:
    if not diff_path.is_file():
        return []
    try:
        raw = run_git(worktree, ["apply", "--numstat", "-z", str(diff_path)], timeout=60)
        files: List[str] = []
        for entry in raw.decode("utf-8", errors="surrogateescape").split("\0"):
            if not entry:
                continue
            parts = entry.split("\t", 2)
            if len(parts) == 3 and parts[2]:
                files.append(parts[2])
        if files:
            return files
    except PlanError:
        pass
    text = diff_path.read_text(encoding="utf-8", errors="replace")
    return [match.group(1) for match in re.finditer(r"^diff --git a/.+? b/(.+)$", text, re.MULTILINE)]


def format_audit_prompt(children: Sequence[Dict[str, Any]]) -> str:
    """Format the audit resume prompt header followed by one summary line per child."""
    lines = [AUDIT_PROMPT_HEADER]
    for child in children:
        cid = child["id"]
        patch_ref = f"children/workers/{cid}/diff.patch"
        acc = child.get("acceptance") or "none"
        raw_files = list(child.get("files") or [])
        if not raw_files:
            files = "none"
        else:
            kept_files: List[str] = []
            used_len = 0
            for path in raw_files:
                sep = 1 if kept_files else 0
                if kept_files and used_len + sep + len(path) > AUDIT_FILES_CHAR_LIMIT:
                    break
                if not kept_files and len(path) > AUDIT_FILES_CHAR_LIMIT:
                    kept_files.append(path[: max(1, AUDIT_FILES_CHAR_LIMIT - 3)] + "...")
                    break
                kept_files.append(path)
                used_len += sep + len(path)
            files = ",".join(kept_files)
            if len(kept_files) < len(raw_files) or files.endswith("..."):
                omitted = len(raw_files) - len(kept_files)
                extra = f"+{omitted} more, " if omitted > 0 else ""
                files += f",...({extra}see {patch_ref})"
        raw_conflict = child.get("conflict")
        if raw_conflict:
            conflict = " ".join(str(raw_conflict).split())
            if len(conflict) > AUDIT_CONFLICT_CHAR_LIMIT:
                suffix = f"... (truncated; see {patch_ref})"
                head_len = max(0, AUDIT_CONFLICT_CHAR_LIMIT - len(suffix))
                conflict = conflict[:head_len].rstrip() + suffix
        else:
            conflict = "none"
        raw_summary = child.get("summary")
        summary = " ".join(str(raw_summary).split()) if raw_summary else "-"
        lines.append(
            f"{cid} {child.get('status') or 'unknown'} aceite={acc} "
            f"arquivos={files} conflito={conflict} SUMMARY: {summary}"
        )
    return "\n".join(lines) + "\n"


def run_delegate_subwave(
    worker: Dict[str, Any],
    subplan: Dict[str, Any],
    worktree: Path,
    worker_dir: Path,
    run_dir: Path,
    tracker: BudgetTracker,
    policy_path: Path,
    *,
    unit_tracker: Optional[BudgetTracker] = None,
) -> Dict[str, Any]:
    """Run the child sub-wave for a delegate unit and apply accepted child patches."""
    children_dir = worker_dir / "children"
    parent_state = read_optional_json(run_dir / "state.json")
    allow_low_quota = bool(isinstance(parent_state, dict) and parent_state.get("allowLowQuota"))
    nested = NestedRun(tracker, worker["id"], run_dir, run_dir / STOP_FILE, unit_tracker=unit_tracker)
    run_batch(
        worktree / SUBPLAN_FILE,
        children_dir,
        policy_path,
        None,
        allow_low_quota=allow_low_quota,
        raw_plan=subplan,
        nested=nested,
    )
    child_state = read_optional_json(children_dir / "state.json")
    child_plan = read_optional_json(children_dir / "plan.json")
    planned_children = {
        entry["id"]: entry
        for entry in (child_plan.get("workers") or [] if isinstance(child_plan, dict) else [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    state_workers = child_state.get("workers", {}) if isinstance(child_state, dict) else {}
    stopped = bool(
        (isinstance(child_state, dict) and child_state.get("status") in ("stopped", "interrupted"))
        or (run_dir / STOP_FILE).exists()
    )

    children: List[Dict[str, Any]] = []
    for child_worker in subplan.get("workers", []):
        cid = child_worker["id"]
        cdir = children_dir / "workers" / cid
        outcome = read_optional_json(cdir / "outcome.json")
        if not isinstance(outcome, dict):
            entry = state_workers.get(cid)
            outcome = entry if isinstance(entry, dict) else {}
        planned = planned_children.get(cid, {})
        child_status = outcome.get("status") or "failed"
        acc = outcome.get("acceptance")
        if isinstance(acc, dict) and "passed" in acc:
            acceptance_status: Optional[str] = "passed" if acc["passed"] else "failed"
        else:
            acceptance_status = None
        diff_path = cdir / "diff.patch"
        files = _diff_patch_files(worktree, diff_path)
        conflict: Optional[str] = None
        if not stopped and child_status == "succeeded" and acceptance_status != "failed" and diff_path.is_file():
            try:
                apply_result = internal_git(worktree, ["apply", "--3way", str(diff_path)], None, GIT_TIMEOUT_SECONDS)
            except (OSError, subprocess.TimeoutExpired) as error:
                conflict = str(error)
            else:
                if apply_result.returncode != 0:
                    stderr_text = apply_result.stderr.decode("utf-8", errors="replace").strip()
                    stdout_text = apply_result.stdout.decode("utf-8", errors="replace").strip()
                    conflict = stderr_text or stdout_text or f"git apply --3way failed (exit {apply_result.returncode})"
        summary = outcome.get("workerSummary") or result_summary(cdir / "result.md")
        billed = outcome.get("billedModels")
        model = planned.get("model") or child_worker.get("model") or (
            billed[0] if isinstance(billed, list) and billed else None
        )
        children.append(
            {
                "id": cid,
                "provider": outcome.get("provider") or child_worker.get("provider"),
                "model": model,
                "status": child_status,
                "acceptance": acceptance_status,
                "files": files,
                "conflict": conflict,
                "summary": summary,
            }
        )
    return {"children": children, "stopped": stopped}


def run_worker(
    worker: Dict[str, Any],
    run_id: str,
    run_dir: Path,
    state: BatchState,
    help_cache: Dict[str, str],
    help_lock: threading.Lock,
    registry: ProcessRegistry,
    tracker: BudgetTracker,
    checkouts: CheckoutRegistry,
) -> Dict[str, Any]:
    worker_id = worker["id"]
    worker_dir = run_dir / "workers" / worker_id
    worker_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = worker_dir / "prompt.txt"
    stdout_path = worker_dir / "stdout.log"
    stderr_path = worker_dir / "stderr.log"
    outcome_path = worker_dir / "outcome.json"
    prompt_path.write_text(worker["task"], encoding="utf-8")
    started_clock = time.monotonic()
    outcome: Dict[str, Any] = {
        "id": worker_id,
        "provider": worker["provider"],
        "status": "failed",
        "exitCode": None,
        "timedOut": False,
        "startedAt": now_iso(),
        "finishedAt": None,
        "durationSeconds": 0.0,
        "cwd": worker["cwd"],
        "originCwd": worker["cwd"],
        "worktree": None,
        "resultPath": None,
        "stdoutPath": None,
        "stderrPath": None,
        "diffPath": None,
        "diffError": None,
        "sessionId": None,
        "metrics": {},
        "costCapUsd": None,
        "error": None,
        "failureKind": None,
        "resetHint": None,
        "workerStatus": None,
        "workerSummary": None,
        "verdict": None,
        "permissionDenials": [],
        "billedModels": [],
        "readOnlyViolation": None,
        "touchedFiles": None,
        "dirtyBefore": None,
        "sharedCheckoutWith": [],
        "scopeViolations": None,
        "acceptance": None,
        "environmentIssue": None,
        "revertedFiles": None,
        "readOnlyWrites": None,
        "finalize": None,
    }

    def settle(**fields: Any) -> Dict[str, Any]:
        outcome.update(fields)
        outcome["finishedAt"] = now_iso()
        outcome["durationSeconds"] = round(time.monotonic() - started_clock, 3)
        try:
            policy_path = Path(state.value["policyPath"])
            if worker["provider"] in QUOTA_PROVIDERS and stdout_path.is_file():
                values = json_values(stdout_path.read_text(encoding="utf-8", errors="replace"), "jsonl")
                outcome["quota"] = worker_quota(worker["provider"], values, policy_path)
            else:
                save_usage(policy_path, None)
        except (OSError, PlanError) as error:
            outcome["quotaError"] = str(error)
        atomic_write_json(outcome_path, outcome)
        cost = outcome.get("metrics", {}).get("totalCostUsd")
        if cost is not None:
            try:
                entry = {"provider": worker["provider"], "at": outcome["finishedAt"], "usd": float(cost)}
                with USAGE_LOCK:
                    with Path(state.value["policyPath"]).with_name("alethe-spend.jsonl").open(
                        "a", encoding="utf-8"
                    ) as ledger:
                        ledger.write(json.dumps(entry) + "\n")
            except OSError as error:
                outcome["spendError"] = str(error)
                atomic_write_json(outcome_path, outcome)
        state.update_worker(worker_id, outcome)
        return outcome

    if stop_requested(run_dir, state):
        tracker.finish(worker_id, {})
        return settle(status="skipped", error="stopped on request", failureKind="stopped")
    missing = [tool for tool in worker.get("requires") or [] if find_executable(tool) is None]
    if missing:
        tracker.finish(worker_id, {})
        return settle(status="failed", failureKind="environment",
                      error=f"required program not found on PATH: {', '.join(missing)}",
                      environmentIssue=f"missing on the host: {', '.join(missing)}")
    if not state.value.get("allowLowQuota"):
        try:
            quota_stop = quota_refusal([worker], Path(state.value["policyPath"]))
        except (OSError, PlanError):
            quota_stop = None
        if quota_stop is not None:
            tracker.finish(worker_id, {})
            return settle(status="skipped", error=quota_stop, failureKind="quota_low")
    hinted_task = graphify_task(worker, Path(worker["cwd"]))
    if hinted_task is not None:
        worker = {**worker, "task": hinted_task}
        prompt_path.write_text(worker["task"], encoding="utf-8")
    if worker.get("reviewDiff"):
        # Before the budget admits the unit: a bad ref must cost no provider call.
        try:
            worker = {**worker, "task": review_diff_task(worker, Path(worker["cwd"]), worker_dir)}
            prompt_path.write_text(worker["task"], encoding="utf-8")
        except (OSError, PlanError) as error:
            tracker.finish(worker_id, {})
            return settle(status="failed", failureKind="error", error=str(error))
    is_delegate = worker.get("strategy") == DELEGATE_STRATEGY
    unit_tracker = (
        BudgetTracker(worker["budget"], max_concurrent=1, workers=1)
        if is_delegate and worker.get("budget")
        else None
    )
    refusal, cost_cap = _admit_with_unit(tracker, unit_tracker, worker_id, worker["provider"] == "claude")
    if refusal is not None:
        tracker.finish(worker_id, {})
        if unit_tracker is not None:
            unit_tracker.finish(worker_id, {})
        return settle(status="skipped", error=refusal, failureKind="budget")

    process: Optional[subprocess.Popen] = None
    root: Optional[Path] = None
    metrics: Dict[str, Any] = {}
    charged_first = False
    try:
        reuse = Path(worker["reuseWorktree"]) if worker.get("reuseWorktree") else None
        creating_worktree = worker["isolate"] and not (reuse is not None and reuse.is_dir())
        cwd = reuse if not creating_worktree and reuse is not None else (
            prepare_worktree(worker, run_id) if worker["isolate"] else Path(worker["cwd"]))
        outcome.update(cwd=str(cwd), worktree=str(cwd) if worker["isolate"] or cwd == reuse else None)
        if creating_worktree and worker.get("worktreeSetup"):
            parent_stop = Path(state.value["parentStopFile"]) if state.value.get("parentStopFile") else None
            outcome["worktreeSetup"] = run_worktree_setup(
                worker["worktreeSetup"],
                cwd,
                worker_dir,
                trust=worker.get("trust"),
                registry=registry,
                stop_path=run_dir / STOP_FILE,
                parent_stop_path=parent_stop,
                tracker=tracker,
                unit_tracker=unit_tracker,
            )
            if in_git_worktree(cwd) and not stop_requested(run_dir, state):
                run_git(cwd, ["add", "-A"])
                run_git(cwd, ["-c", "user.name=alethe", "-c", "user.email=alethe@local",
                              "commit", "--allow-empty", "-qm", "alethe: worktree setup baseline"])
        if outcome["worktree"]:
            previous = read_optional_json(worker_dir / "outcome.json") or {}
            outcome["baseCommit"] = worker.get("baseCommit") or previous.get("baseCommit") or run_git(cwd, ["rev-parse", "HEAD"]).decode().strip()
            for field in ("integrationBase", "integrationParent", "pathGuard"):
                if worker.get(field) is not None:
                    outcome[field] = copy.deepcopy(worker[field])
        if worker.get("attachments") or worker.get("attach"):
            worker = {**worker, "task": apply_worker_attachments(worker, cwd, worker_dir)}
            prompt_path.write_text(worker["task"], encoding="utf-8")
        timeout = worker["timeoutSeconds"]
        remaining_wall = _min_remaining_wall(tracker, unit_tracker)
        if remaining_wall is not None:
            timeout = max(1, int(min(timeout, remaining_wall)))
        args, stdin_prompt, output_format, result_path = build_invocation(
            worker, cwd, worker_dir, help_cache, help_lock, timeout, cost_cap
        )
        applied_cost_cap = cost_cap if "--max-budget-usd" in args else None
        outcome["costCapUsd"] = applied_cost_cap
        guard = worker.get("pathGuard")
        guard_root = checkout_root(cwd) if guard else None
        if guard and guard_root is None:
            raise PlanError(f"worker {worker_id} allowedPaths need a Git checkout to check its changes")
        guard_before = checkout_snapshot(guard_root, ignore=[run_dir]) if guard_root else None
        if guard and guard_before is None:
            raise PlanError(f"worker {worker_id}: cannot snapshot the worktree to enforce allowedPaths")
        before = None
        if not worker["isolate"]:
            root = checkout_root(cwd)
            if root is not None:
                checkouts.enter(root, worker_id, worker["mode"])
                before = checkout_snapshot(root, ignore=[run_dir])
        state.update_worker(
            worker_id,
            {
                "status": "running",
                "startedAt": outcome["startedAt"],
                "cwd": str(cwd),
                "worktree": outcome["worktree"],
                "baseCommit": outcome.get("baseCommit"),
                "pathGuard": worker.get("pathGuard"),
                "costCapUsd": applied_cost_cap,
            },
        )
        with stdout_path.open("wb") as stdout_file, stderr_path.open("wb") as stderr_file:
            stdin_mode = subprocess.PIPE if stdin_prompt else subprocess.DEVNULL
            if stop_requested(run_dir, state):
                if root is not None:
                    checkouts.leave(root, worker_id)
                tracker.finish(worker_id, {})
                if unit_tracker is not None:
                    unit_tracker.finish(worker_id, {})
                return settle(status="skipped", error="stopped on request", failureKind="stopped")
            environment = worker_environment(worker["provider"], worker.get("trust"))
            if worker.get("freeProposal"):
                # No FREELLMAPI_MODEL: the worker picks among logical models and retries the next on 5xx/429.
                environment.pop("FREELLMAPI_MODEL", None)
                environment.update(FREELLMAPI_BASE_URL=worker["freellmBaseUrl"])
            process = start_process(args, cwd, stdin_mode, stdout_file, stderr_file, environment)
            registry.add(process)
            outcome["pid"] = process.pid
            outcome["processStartTime"] = process_start_time(process.pid)
            state.update_worker(worker_id, {"pid": process.pid, "processStartTime": outcome["processStartTime"]})
            if stdin_prompt and process.stdin is not None:
                feed_stdin(process.stdin, worker["task"].encode("utf-8"))
            exit_code, ended = watch_process(
                process, worker_id, timeout, None if worker["provider"] == "agy" else worker["idleTimeoutSeconds"],
                (stdout_path, stderr_path), state
            )
            close_process_job(process)
            registry.remove(process)
        overlapped = checkouts.leave(root, worker_id) if root is not None else {}
        status, result_text, values, error = classify_result(
            worker["provider"], output_format, stdout_path, result_path, exit_code, ended is not None,
            mode=worker["mode"],
        )
        if ended == "stalled":
            error = f"worker printed nothing for {worker['idleTimeoutSeconds']}s"
        metrics = extract_metrics(values)
        details = extract_details(values)
        if not result_text and details["permissionDenials"] and status == "failed":
            error = "permission denied: " + ", ".join(details["permissionDenials"])
        handoff = parse_handoff(result_text)
        session_id = extract_session(values)
        kind, reset_hint = classify_failure(status, error, stderr_path, result_text, ended == "stalled")
        if ended == "stopped":
            status, error, kind, reset_hint = "stopped", "stopped on request", "stopped", None
        scope_violations = acceptance = None
        delegate_children: List[Dict[str, Any]] = []
        delegate_blocked: List[Dict[str, str]] = list(handoff.get("blockedParts") or [])
        delegate_children_budget: Optional[Dict[str, Any]] = None
        delegate_audit_reserve: Optional[Dict[str, Any]] = None
        if (worker["provider"] == "agy" and worker["mode"] == "write" and status == "failed"
                and kind == "permission_denied" and ended is None and checkout_changed(cwd)):
            # agy refused a shell command but still edited files: the runner's own checks decide.
            status, kind, error = "succeeded", None, None
        if (
            is_delegate
            and status == "succeeded"
            and handoff.get("workerStatus") == "DELEGATE"
        ):
            policy_path = Path(state.value["policyPath"])
            try:
                del_policy = load_policy(policy_path)
            except (OSError, PlanError):
                del_policy = dict(DEFAULT_POLICY)
            if not PROVIDER_CAPABILITIES.get(worker["provider"], {}).get("resume") or not session_id:
                extract_subplan(cwd)
                status, kind, reset_hint = "failed", "error", None
                error = "delegate needs resume: sub-master produced no sessionId"
            else:
                tracker.charge(worker_id, metrics)
                if unit_tracker is not None:
                    unit_tracker.charge(worker_id, metrics)
                charged_first = True
                subplan: Optional[Dict[str, Any]] = None
                subplan_error: Optional[str] = None
                try:
                    rem_budget = (
                        remaining_delegate_budget(worker["budget"], unit_tracker)
                        if unit_tracker is not None
                        else worker["budget"]
                    )
                    delegate_children_budget, delegate_audit_reserve = split_delegate_budget(rem_budget)
                except PlanError as budget_error:
                    extract_subplan(cwd)
                    status, kind, reset_hint = "failed", "budget", None
                    error = str(budget_error)
                else:
                    subplan, subplan_error = _validate_extracted_subplan(
                        cwd, worker, delegate_children_budget, del_policy, policy_path
                    )
                if status == "succeeded" and subplan_error is not None:
                    retry_prompt = (
                        f"Your subplan in {SUBPLAN_FILE} was rejected: {subplan_error}\n\n"
                        f"Fix {SUBPLAN_FILE} and end with STATUS: DELEGATE."
                    )
                    retry_turn = resume_session_turn(
                        worker, session_id, retry_prompt, worker_dir, run_dir, cwd, "subplan-retry",
                        tracker, del_policy,
                        help_cache=help_cache, help_lock=help_lock, registry=registry, state=state,
                        unit_tracker=unit_tracker,
                    )
                    metrics = merge_worker_metrics(metrics, retry_turn["metrics"])
                    if retry_turn["sessionId"]:
                        session_id = retry_turn["sessionId"]
                    if retry_turn["status"] != "ok":
                        if retry_turn["reason"] == "stopped on request" or stop_requested(run_dir, state):
                            status, kind, reset_hint = "failed", "stopped", None
                            error = "stopped on request"
                        elif retry_turn["status"] == "skipped" and "budget" in str(retry_turn["reason"] or ""):
                            status, kind, reset_hint = "failed", "budget", None
                            error = f"subplan rejected ({subplan_error}); retry skipped: {retry_turn['reason']}"
                        else:
                            status, kind, reset_hint = "failed", "subplan_rejected", None
                            error = f"subplan rejected ({subplan_error}); retry failed: {retry_turn['reason']}"
                    else:
                        try:
                            rem_budget = (
                                remaining_delegate_budget(worker["budget"], unit_tracker)
                                if unit_tracker is not None
                                else worker["budget"]
                            )
                            delegate_children_budget, delegate_audit_reserve = split_delegate_budget(rem_budget)
                        except PlanError as budget_error:
                            extract_subplan(cwd)
                            status, kind, reset_hint = "failed", "budget", None
                            error = str(budget_error)
                        else:
                            subplan, subplan_error = _validate_extracted_subplan(
                                cwd, worker, delegate_children_budget, del_policy, policy_path
                            )
                            if subplan_error is not None:
                                status, kind, reset_hint = "failed", "subplan_rejected", None
                                error = f"subplan rejected twice: {subplan_error}"
                if status == "succeeded" and subplan is not None:
                    if stop_requested(run_dir, state):
                        status, kind, reset_hint = "failed", "stopped", None
                        error = "stopped on request"
                    else:
                        subwave = run_delegate_subwave(
                            worker, subplan, cwd, worker_dir, run_dir, tracker, policy_path,
                            unit_tracker=unit_tracker,
                        )
                        delegate_children = list(subwave.get("children") or [])
                        if subwave.get("stopped") or stop_requested(run_dir, state):
                            status, kind, reset_hint = "failed", "stopped", None
                            error = "stopped on request"
                        else:
                            audit_prompt = format_audit_prompt(delegate_children)
                            audit_turn = resume_session_turn(
                                worker, session_id, audit_prompt, worker_dir, run_dir, cwd, "audit",
                                tracker, del_policy,
                                help_cache=help_cache, help_lock=help_lock, registry=registry, state=state,
                                unit_tracker=unit_tracker,
                            )
                            if audit_turn["status"] == "skipped":
                                if audit_turn["reason"] == "stopped on request" or stop_requested(run_dir, state):
                                    status, kind, reset_hint = "failed", "stopped", None
                                    error = "stopped on request"
                                else:
                                    status, kind, reset_hint = "failed", "budget", None
                                    error = f"audit skipped: {audit_turn['reason']}"
                            else:
                                metrics = merge_worker_metrics(metrics, audit_turn["metrics"])
                                if audit_turn["sessionId"]:
                                    session_id = audit_turn["sessionId"]
                                if audit_turn["status"] != "ok":
                                    if stop_requested(run_dir, state):
                                        status, kind, reset_hint = "failed", "stopped", None
                                        error = "stopped on request"
                                    else:
                                        status, kind, reset_hint = "failed", "error", None
                                        error = f"audit turn failed: {audit_turn['reason']}"
                                else:
                                    result_text = audit_turn["text"]
                                    handoff = parse_handoff(result_text)
                                    delegate_blocked = list(handoff.get("blockedParts") or [])
                                    if handoff.get("workerStatus") == "DELEGATE":
                                        extract_subplan(cwd)
                                        delegate_blocked.append({"id": "audit", "reason": "pediu outra sub-onda"})
        if is_delegate:
            extract_subplan(cwd)
        if worker.get("freeProposal") and status == "succeeded":
            files = extract_files(result_text)
            try:
                if files:
                    def normalize_file_path(path):
                        path = path.replace("\\", "/")
                        while path.startswith("./"):
                            path = path[2:]
                        return path

                    allowed = {normalize_file_path(path) for path in worker.get("allowedPaths", [])}
                    for path in files:
                        relative = normalize_file_path(path)
                        if (relative.startswith("/") or re.match(r"^[A-Za-z]:", relative)
                                or ".." in relative.split("/") or relative not in allowed
                                or not is_inside((cwd / relative).resolve(), cwd.resolve())):
                            raise PlanError(f"FreeLLMAPI returned invalid file path: {path}")
                    (worker_dir / "proposal.files.json").write_bytes(
                        json.dumps(files, ensure_ascii=False).encode("utf-8"))
                    for path, content in files.items():
                        target = cwd / normalize_file_path(path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(content.encode("utf-8"))
                else:
                    patch = extract_patch(result_text)
                    if patch is None:
                        raise PlanError("FreeLLMAPI returned no file blocks or diff")
                    proposal = worker_dir / "proposal.patch"
                    proposal.write_bytes(patch.encode("utf-8"))
                    run_git(cwd, ["apply", "--recount", "--check", str(proposal)])
                    run_git(cwd, ["apply", "--recount", str(proposal)])
            except (OSError, PlanError) as proposal_error:
                status, kind, error = "failed", "invalid_output", str(proposal_error)
        prepare = (worker.get("acceptance") or {}).get("prepare")
        with acceptance_lock(worker.get("acceptance") if status == "succeeded" else None):
            if prepare and status == "succeeded" and worker["mode"] == "write" and worker["isolate"]:
                # A worker already out of scope gets no host command run over its files.
                early = checkout_snapshot(guard_root, ignore=[run_dir]) if guard_root else None
                if not guard or (early is not None and not path_guard_violations(guard, guard_before, early)):
                    outcome["prepare"] = run_prepare(worker["acceptance"], cwd, worker_dir)
            if guard and guard_root is not None and guard_before is not None:
                guard_after = checkout_snapshot(guard_root, ignore=[run_dir])
                if guard_after is None:
                    scope_violations = [{"path": "*", "reason": "cannot snapshot the worktree after the run"}]
                else:
                    scope_violations = path_guard_violations(guard, guard_before, guard_after)
                if scope_violations and status == "succeeded":
                    status, kind, reset_hint = "failed", "scope_violation", None
                    error = "changed paths outside its scope: " + ", ".join(
                        f"{item['path']} ({item['reason']})" for item in scope_violations[:5])
            if worker.get("acceptance") and status == "succeeded":
                acceptance = run_acceptance(worker["acceptance"], cwd, worker_dir)
                if not acceptance["passed"]:
                    status, kind, reset_hint = "failed", "acceptance_failed", None
                    reason = acceptance["error"] or (
                        "timed out" if acceptance["timedOut"] else f"exited {acceptance['exitCode']}")
                    error = f"acceptance check {reason}"
                    if handoff.get("workerStatus") == "DONE":
                        error += " although the worker reported STATUS: DONE"
        diff_path, diff_error = (
            capture_diff(cwd, worker_dir, worker["isolate"]) if worker["mode"] == "write" else (None, None)
        )
        if is_delegate and status == "succeeded":
            has_failed_child = any(
                child.get("status") != "succeeded" or child.get("acceptance") == "failed"
                for child in delegate_children
            )
            if delegate_blocked or has_failed_child:
                status = "partial"
        touched = dirty_before = violation = None
        writer_nearby = any(mode == "write" for mode in overlapped.values())
        if before is not None and root is not None and not writer_nearby:
            after = checkout_snapshot(root, ignore=[run_dir])
            if after is not None:
                touched = changed_paths(before, after)[:MAX_LISTED_PATHS]
                if worker["mode"] == "read-only":
                    violation = bool(touched)
                    if violation:
                        writes = [path for path in changed_paths(before, after) if path not in before][:MAX_LISTED_PATHS]
                        reverted = []
                        try:
                            if worker["isolate"]:
                                reverted = revert_read_only_changes(root, before, after, worker_dir)[:MAX_LISTED_PATHS]
                                writes = reverted
                            else:
                                writes = keep_read_only_evidence(root, before, after, worker_dir)[:MAX_LISTED_PATHS]
                        except (OSError, PlanError) as revert_error:
                            action = "revert read-only writes" if worker["isolate"] else "keep read-only evidence"
                            error = f"{error + '; ' if error else ''}could not {action}: {revert_error}"
                        outcome["revertedFiles"] = reverted
                        outcome["readOnlyWrites"] = writes
                        status, kind, reset_hint = "failed", "read_only_violation", None
                        violation_error = (
                            "wrote files while read-only: " + ", ".join(touched[:5]) if worker["isolate"] else
                            "changed files while read-only in a shared checkout; left as they are (they may be yours): "
                            + ", ".join(touched[:5]) + "; evidence in readonly-violation.patch"
                        )
                        error = f"{violation_error}; {error}" if error else violation_error
                else:
                    diff_paths = []
                    if diff_path is not None:
                        diff_paths = [
                            p
                            for p in run_git(cwd, ["diff", "--name-only", "-z", "HEAD"]).decode(
                                "utf-8", errors="surrogateescape"
                            ).split("\0")
                            if p and not is_attachment_path(p)
                        ]
                    dirty_before = sorted(set(before).intersection(diff_paths))[:MAX_LISTED_PATHS]
        finalize_info: Optional[Dict[str, Any]] = None
        fin_metrics: Dict[str, Any] = {}
        needs_finalize = (
            not is_delegate
            and worker["mode"] == "write"
            and status == "succeeded"
            and worker.get("finalize", True)
            and (not handoff.get("workerStatus") or not handoff.get("workerSummary"))
        )
        if needs_finalize:
            if not worker["isolate"]:
                finalize_info = {"status": "skipped", "reason": "finalize skipped: shared checkout"}
            elif not PROVIDER_CAPABILITIES.get(worker["provider"], {}).get("resume"):
                finalize_info = {"status": "skipped", "reason": "finalize skipped: no resume"}
            elif not session_id:
                finalize_info = {"status": "skipped", "reason": "finalize skipped: no sessionId"}
            elif stop_requested(run_dir, state):
                finalize_info = {"status": "skipped", "reason": "finalize skipped: stopped on request"}
            else:
                tracker.charge(worker_id, metrics)
                charged_first = True
                saved_state = (status, kind, reset_hint, error)
                first_result_path = worker_dir / "result-first.md"
                had_result_file = result_path.is_file()
                first_result_bytes = result_path.read_bytes() if had_result_file else None
                first_result_path.write_text(
                    result_text + ("\n" if result_text and not result_text.endswith("\n") else ""),
                    encoding="utf-8",
                )
                if had_result_file:
                    result_path.unlink()
                try:
                    fin_policy = load_policy(Path(state.value["policyPath"]))
                except (OSError, PlanError):
                    fin_policy = dict(DEFAULT_POLICY)
                fin_turn = resume_session_turn(
                    worker, session_id, FINALIZE_PROMPT, worker_dir, run_dir, cwd, "finalize",
                    tracker, fin_policy,
                    help_cache=help_cache, help_lock=help_lock, registry=registry, state=state,
                )
                if fin_turn["status"] == "skipped":
                    if first_result_bytes is not None:
                        result_path.write_bytes(first_result_bytes)
                    if first_result_path.is_file():
                        first_result_path.unlink()
                    finalize_info = {"status": "skipped", "reason": f"finalize skipped: {fin_turn['reason']}"}
                else:
                    fin_metrics = fin_turn["metrics"]
                    metrics = merge_worker_metrics(metrics, fin_metrics)
                    fin_changed = fin_turn["changed"]
                    if fin_turn["status"] == "ok" and fin_turn["text"]:
                        result_text = fin_turn["text"]
                        handoff = parse_handoff(result_text)
                        if fin_turn["sessionId"]:
                            session_id = fin_turn["sessionId"]
                        fin_outcome_status = "succeeded"
                    else:
                        status, kind, reset_hint, error = saved_state
                        result_path.write_text(
                            first_result_path.read_text(encoding="utf-8", errors="replace"),
                            encoding="utf-8",
                        )
                        fin_outcome_status = "error"
                    if fin_changed:
                        if guard and guard_root is not None and guard_before is not None:
                            guard_after = checkout_snapshot(guard_root, ignore=[run_dir])
                            if guard_after is None:
                                scope_violations = [{"path": "*", "reason": "cannot snapshot the worktree after the run"}]
                            else:
                                scope_violations = path_guard_violations(guard, guard_before, guard_after)
                            if scope_violations and status == "succeeded":
                                status, kind, reset_hint = "failed", "scope_violation", None
                                error = "changed paths outside its scope: " + ", ".join(
                                    f"{item['path']} ({item['reason']})" for item in scope_violations[:5])
                        with acceptance_lock(worker.get("acceptance") if status == "succeeded" else None):
                            if prepare and status == "succeeded" and worker["isolate"]:
                                early = checkout_snapshot(guard_root, ignore=[run_dir]) if guard_root else None
                                if not guard or (early is not None and not path_guard_violations(guard, guard_before, early)):
                                    outcome["prepare"] = run_prepare(worker["acceptance"], cwd, worker_dir)
                            if worker.get("acceptance") and status == "succeeded":
                                acceptance = run_acceptance(worker["acceptance"], cwd, worker_dir)
                                if not acceptance["passed"]:
                                    status, kind, reset_hint = "failed", "acceptance_failed", None
                                    reason = acceptance["error"] or (
                                        "timed out" if acceptance["timedOut"] else f"exited {acceptance['exitCode']}")
                                    error = f"acceptance check {reason}"
                                    if handoff.get("workerStatus") == "DONE":
                                        error += " although the worker reported STATUS: DONE"
                        diff_path, diff_error = capture_diff(cwd, worker_dir, worker["isolate"])
                    finalize_info = {
                        "status": fin_outcome_status,
                        "changedFiles": fin_changed[:MAX_LISTED_PATHS],
                        "resultFirstPath": str(first_result_path),
                        "error": fin_turn["reason"],
                    }
        if (worker["mode"] == "write" and diff_path is not None
                and kind in (None, "error", "acceptance_failed")
                and red_only_diff(cwd, result_text, acceptance)):
            status, kind, reset_hint = "failed", "red_only", None
            error = RED_ONLY_PROMPT
        issue = environment_issue(error, tail_text(stderr_path, 40), result_text)
        if issue:
            outcome["environmentIssue"] = issue
            if kind in (None, "error") and status != "succeeded":
                kind = "environment"
            needed = [tool for tool in worker.get("requires") or [] if tool.lower() in issue.lower()] or list(
                worker.get("requires") or [])
            if needed:
                try:
                    record_provider_limit(Path(state.value["policyPath"]), worker["provider"], needed, issue)
                except (OSError, PlanError, KeyError):
                    pass
        if worker.get("requireAcceptance") and status == "succeeded" and acceptance is None:
            status, error = "unverified", "acceptance did not run"
        tracker.finish(worker_id, {} if charged_first else metrics)
        if unit_tracker is not None:
            unit_tracker.finish(worker_id, {} if charged_first else metrics)
        handoff_fields = (
            {key: value for key, value in handoff.items() if key != "blockedParts"}
            if is_delegate
            else handoff
        )
        delegate_fields: Dict[str, Any] = {}
        if is_delegate:
            delegate_fields = {
                "children": delegate_children,
                "blockedParts": delegate_blocked,
                "delegate": {
                    "subMasterMetrics": metrics,
                    "childrenBudget": delegate_children_budget,
                    "auditReserve": delegate_audit_reserve,
                },
            }
        return settle(
            status=status,
            exitCode=exit_code,
            timedOut=ended is not None,
            resultPath=str(result_path),
            stdoutPath=str(stdout_path),
            stderrPath=str(stderr_path),
            diffPath=str(diff_path) if diff_path else None,
            diffError=diff_error,
            sessionId=session_id,
            metrics=metrics,
            error=error,
            failureKind=kind,
            resetHint=reset_hint,
            readOnlyViolation=violation,
            touchedFiles=touched,
            dirtyBefore=dirty_before,
            sharedCheckoutWith=sorted(overlapped),
            scopeViolations=scope_violations,
            acceptance=acceptance,
            finalize=finalize_info,
            **handoff_fields,
            **delegate_fields,
            **details,
        )
    except Exception as error:  # Every worker failure must settle the batch state.
        if process is not None:
            stop_process_tree(process)
            registry.remove(process)
        if root is not None:
            checkouts.leave(root, worker_id)
        if not metrics.get("usage") and stdout_path.is_file():
            try:
                metrics.update(extract_metrics(json_values(stdout_path.read_text(encoding="utf-8", errors="replace"),
                                                         worker.get("outputFormat", "jsonl"))))
            except (OSError, PlanError):
                pass
        tracker.finish(worker_id, {} if charged_first else metrics)
        if unit_tracker is not None:
            unit_tracker.finish(worker_id, {} if charged_first else metrics)
        if isinstance(error, WorktreeSeedError):
            outcome.update(worktree=str(error.worktree), cwd=str(error.worktree))
        message = str(error)
        return settle(
            status="failed",
            error=message,
            failureKind="not_installed" if message.startswith("executable not found") else "error",
            metrics=metrics,
            stdoutPath=str(stdout_path),
            stderrPath=str(stderr_path),
        )


def validate_orchestration_limits(raw: Any, label: str) -> Dict[str, Any]:
    limits = validate_budget(raw, label)
    extra = set(limits) - set(ORCHESTRATION_BUDGET_FIELDS)
    if extra:
        raise PlanError(
            f"{label} only takes {', '.join(ORCHESTRATION_BUDGET_FIELDS)}, not {', '.join(sorted(extra))}"
        )
    return limits


def load_orchestration_budget(folder: Path) -> Dict[str, Any]:
    path = folder / ORCHESTRATION_BUDGET_FILE
    if not path.is_file():
        return {}
    raw = read_json(path)
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise PlanError(f"{path} must be an object with version 1")
    return validate_orchestration_limits(raw.get("limits"), f"{path.name} limits")


def orchestration_usage(folder: Path, exclude: Optional[Path] = None) -> Dict[str, Any]:
    calls, runs = 0, 0
    cost: Optional[float] = None
    tokens: Optional[int] = None
    if not folder.is_dir():
        return {"runs": 0, "calls": 0, "reportedCostUsd": None, "reportedTokens": None}

    def add_usage(st: Dict[str, Any]) -> None:
        nonlocal calls, cost, tokens
        usage = st.get("budgetUsage") if isinstance(st.get("budgetUsage"), dict) else {}
        calls += int(number(usage.get("calls")) or 0)
        spent = number(usage.get("reportedCostUsd"))
        if spent is not None:
            cost = (cost or 0.0) + spent
        reported = number(usage.get("reportedTokens"))
        if reported is not None:
            tokens = (tokens or 0) + int(reported)

    for child in sorted(folder.iterdir()):
        if exclude is not None and child.resolve() == exclude.resolve():
            continue
        state = read_optional_json(child / "state.json")
        if not isinstance(state, dict):
            continue
        runs += 1
        add_usage(state)
    return {
        "runs": runs,
        "calls": calls,
        "reportedCostUsd": round(cost, 6) if cost is not None else None,
        "reportedTokens": tokens,
    }


def budget_payload(folder: Path, updates: Dict[str, Any], clear: bool) -> Dict[str, Any]:
    folder = folder.expanduser().resolve()
    path = folder / ORCHESTRATION_BUDGET_FILE
    if clear:
        if path.exists():
            path.unlink()
        limits: Dict[str, Any] = {}
    else:
        limits = load_orchestration_budget(folder)
        if updates:
            limits = validate_orchestration_limits({**limits, **updates}, "budget")
            folder.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, {"version": 1, "limits": limits, "updatedAt": now_iso()})
    used = orchestration_usage(folder)
    remaining: Dict[str, Any] = {}
    if "maxCalls" in limits:
        remaining["calls"] = max(0, limits["maxCalls"] - used["calls"])
    if "maxReportedCostUsd" in limits:
        remaining["reportedCostUsd"] = round(max(0.0, limits["maxReportedCostUsd"] - (used["reportedCostUsd"] or 0)), 6)
    if "maxReportedTokens" in limits:
        remaining["reportedTokens"] = max(0, limits["maxReportedTokens"] - (used["reportedTokens"] or 0))
    return {
        "path": str(path),
        "limits": limits,
        "used": used,
        "remaining": remaining,
        "note": "Reported cost covers only CLIs that report it; token and call limits cover the rest.",
    }


def run_with_worker(folder: Path, worker_id: str) -> Path:
    for run_dir in reversed(wave_dirs(folder)):
        state = read_optional_json(run_dir / "state.json")
        if isinstance(state, dict) and worker_id in state.get("workers", {}):
            return run_dir
    raise PlanError(f"{folder} has no worker {worker_id}")


def mark_payload(run_dir: Path, worker_id: str, mark: str, why: Optional[str]) -> Dict[str, Any]:
    run_dir = run_with_worker(run_dir.expanduser().resolve(), worker_id)
    entry = {
        "worker": worker_id,
        "mark": mark,
        "why": optional_note(why, "mark why", NOTE_LIMITS["workerWhy"]),
        "markedAt": now_iso(),
    }
    atomic_write_json(run_dir / "workers" / worker_id / "mark.json", entry)
    return entry


def orchestrations_home() -> Path:
    configured = os.environ.get("ALETHE_ORCHESTRATE_HOME")
    if configured:
        return Path(configured).expanduser()
    return default_policy_path().parent / "orchestrations"


def slugify(text: str, fallback: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")[:40].strip("-")
    return value or fallback


def current_pointer_path() -> Path:
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("ALETHE_SESSION")
    home = orchestrations_home()
    return home / "current" / session_state_filename(session) if session else home / CURRENT_FILE


def set_current(folder: Path) -> None:
    path = current_pointer_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, {"version": 1, "folder": str(folder), "updatedAt": now_iso()})


def current_folder() -> Optional[Path]:
    raw = read_optional_json(current_pointer_path())
    folder = raw.get("folder") if isinstance(raw, dict) else None
    if not isinstance(folder, str) or not Path(folder).is_dir():
        return None
    return Path(folder)


def current_orchestration() -> Optional[Path]:
    folder = current_folder()
    if folder is not None and (folder / ORCHESTRATION_FILE).is_file():
        return folder
    return None


def is_temp_run_dir(path: Path) -> bool:
    """Return True when path is an auto-generated temp run folder."""
    try:
        resolved = path.expanduser().resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
    except (OSError, ValueError):
        return False
    return resolved.parent == temp_root and resolved.name.startswith("alethe-orchestrate-")


def plan_cwds(raw: Any, plan_path: Path) -> List[Path]:
    if not isinstance(raw, dict) or not isinstance(raw.get("workers"), list):
        return []
    cwds: List[Path] = []
    base = plan_path.expanduser().resolve().parent
    for worker in raw["workers"]:
        if not isinstance(worker, dict):
            continue
        raw_cwd = worker.get("cwd")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            continue
        try:
            candidate = Path(raw_cwd).expanduser()
            if not candidate.is_absolute():
                candidate = base / candidate
            resolved = candidate.resolve()
        except (OSError, ValueError):
            continue
        if resolved not in cwds:
            cwds.append(resolved)
    return cwds


def matching_orchestration(raw: Any, plan_path: Path) -> Optional[Path]:
    """Return the most recent orchestration matching the plan's cwd, or failing that its title."""
    home = orchestrations_home()
    if not home.is_dir():
        return None
    candidates: List[Tuple[str, float, Path, Dict[str, Any]]] = []
    for child in home.iterdir():
        if not child.is_dir() or is_temp_run_dir(child) or not (child / ORCHESTRATION_FILE).is_file():
            continue
        meta = orchestration_meta(child)
        if not meta:
            continue
        created = meta.get("createdAt")
        stamp = created if isinstance(created, str) else ""
        try:
            mtime = child.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((stamp, mtime, child, meta))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    target_cwds = plan_cwds(raw, plan_path)
    target_roots: Optional[List[Optional[Path]]] = None
    recorded_roots: Dict[Path, Optional[Path]] = {}

    def parse_cwd(meta: Dict[str, Any]) -> Tuple[bool, Optional[Path]]:
        recorded = meta.get("cwd")
        if not isinstance(recorded, str) or not recorded.strip():
            return False, None
        try:
            return True, Path(recorded).expanduser().resolve()
        except (OSError, ValueError):
            return True, None

    def matches_cwd(recorded_path: Path) -> bool:
        nonlocal target_roots
        for target in target_cwds:
            if recorded_path == target or is_inside(target, recorded_path):
                return True
        if target_roots is None:
            target_roots = [checkout_root(target) for target in target_cwds]
        if recorded_path not in recorded_roots:
            recorded_roots[recorded_path] = checkout_root(recorded_path)
        recorded_root = recorded_roots[recorded_path]
        return recorded_root is not None and any(root == recorded_root for root in target_roots if root is not None)

    if target_cwds:
        for _, _, folder, meta in candidates:
            _, recorded_path = parse_cwd(meta)
            if recorded_path is not None and matches_cwd(recorded_path):
                return folder

    raw_title = raw.get("title") if isinstance(raw, dict) else None
    plan_title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else None
    if plan_title is not None:
        for _, _, folder, meta in candidates:
            if meta.get("title") != plan_title:
                continue
            has_cwd, recorded_path = parse_cwd(meta)
            if not has_cwd or (recorded_path is not None and matches_cwd(recorded_path)):
                return folder
    return None


def resolve_folder(raw: Optional[Path]) -> Path:
    if raw is not None:
        return raw.expanduser().resolve()
    current = current_folder()
    if current is None:
        raise PlanError("no current orchestration; pass its folder or start one with new")
    return current


def wave_dirs(folder: Path) -> List[Path]:
    if (folder / "state.json").is_file():
        return [folder]
    if not folder.is_dir():
        return []
    return sorted(child for child in folder.iterdir() if (child / "state.json").is_file())


def next_wave_dir(folder: Path, phase: Any) -> Path:
    if (folder / "state.json").is_file():
        raise PlanError(f"{folder} is a single run; start an orchestration with new to add waves")
    numbered = [child for child in folder.iterdir() if child.is_dir() and re.match(r"^\d{2,}-", child.name)] if folder.is_dir() else []
    return folder / f"{len(numbered) + 1:02d}-{slugify(phase if isinstance(phase, str) else '', 'wave')}"


def lead_identity(spec: Optional[str]) -> Optional[Dict[str, Any]]:
    if spec:
        provider, _, model = spec.partition(":")
        return {"provider": optional_name(provider.lower(), "--lead"), "model": optional_name(model or None, "--lead model"),
                "effort": None, "source": "flag"}
    if os.environ.get("CLAUDECODE") == "1":
        effort = os.environ.get("CLAUDE_EFFORT") or None
        return {"provider": "claude", "model": None,
                "effort": effort if effort and SAFE_NAME_PATTERN.fullmatch(effort) else None, "source": "environment"}
    return None


def lead_text(lead: Optional[Dict[str, Any]]) -> Optional[str]:
    if not lead:
        return None
    detail = ", ".join(str(part) for part in (lead.get("model"), lead.get("effort")) if part)
    return f"{lead.get('provider')} ({detail})" if detail else str(lead.get("provider"))


def new_orchestration(title: str, playbook: Optional[str], why: Optional[str], lead: Optional[str] = None) -> Dict[str, Any]:
    meta = {
        "version": 1,
        "title": optional_note(require_string(title, "title"), "title", NOTE_LIMITS["title"]),
        "playbook": optional_name(playbook, "playbook"),
        "why": optional_note(why, "why", NOTE_LIMITS["why"]),
        "lead": lead_identity(lead),
        "cwd": str(Path.cwd().resolve()),
        "createdAt": now_iso(),
    }
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = orchestrations_home() / f"{stamp}-{slugify(meta['title'], 'orchestration')}"
    folder.mkdir(parents=True)
    atomic_write_json(folder / ORCHESTRATION_FILE, meta)
    set_current(folder)
    return {"folder": str(folder), **meta}


def orchestration_meta(folder: Optional[Path]) -> Dict[str, Any]:
    raw = read_optional_json(folder / ORCHESTRATION_FILE) if folder is not None else None
    return raw if isinstance(raw, dict) else {}


def add_note(folder: Path, text: str, kind: str, metadata: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if not folder.is_dir():
        raise PlanError(f"not an orchestration folder: {folder}")
    note = optional_note(text, "note", NOTE_LIMITS["note"])
    if not note:
        raise PlanError("a note needs text")
    entry = {"at": now_iso(), "kind": kind, "text": note, **(metadata or {})}
    with (folder / JOURNAL_FILE).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_journal(folder: Optional[Path]) -> List[Dict[str, Any]]:
    if folder is None:
        return []
    try:
        lines = (folder / JOURNAL_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    entries = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("kind") in NOTE_KINDS and isinstance(entry.get("text"), str):
            entries.append(entry)
    return entries


def _child_wave_dirs(run_dir: Path) -> List[Path]:
    workers_dir = run_dir / "workers"
    if not workers_dir.is_dir():
        return []
    return sorted(
        worker_dir / "children"
        for worker_dir in workers_dir.iterdir()
        if worker_dir.is_dir() and (worker_dir / "children").is_dir()
    )


def stop_payload(folder: Path) -> Dict[str, Any]:
    running = []
    unverified = []
    targets: List[Path] = []
    for run_dir in wave_dirs(folder):
        targets.append(run_dir)
        targets.extend(child for child in _child_wave_dirs(run_dir) if (child / "state.json").is_file())
    for run_dir in targets:
        state = read_optional_json(run_dir / "state.json")
        if not isinstance(state, dict) or state.get("status") not in ("running", "interrupted"):
            continue
        if not isinstance(state.get("workers"), dict) or any(not isinstance(entry, dict) for entry in state["workers"].values()):
            raise PlanError(f"invalid worker state in {run_dir / 'state.json'}; repair it before stopping recorded PIDs")
        atomic_write_text(run_dir / STOP_FILE, now_iso() + "\n")
        for worker_id, entry in state.get("workers", {}).items():
            if entry.get("status") in (*RAN_STATUSES, "skipped"):
                continue
            outcome_path = run_dir / "workers" / worker_id / "outcome.json"
            outcome = read_optional_json(outcome_path)
            if outcome_path.exists() and not isinstance(outcome, dict):
                unverified.append(entry.get("pid"))
                continue
            if isinstance(outcome, dict) and outcome.get("status") in (*RAN_STATUSES, "skipped"):
                continue
            if not stop_recorded_pid(entry.get("pid"), entry.get("processStartTime")):
                unverified.append(entry.get("pid"))
        effective = effective_run_state(state)
        if effective["status"] == "interrupted":
            atomic_write_json(run_dir / "state.json", effective)
        running.append(str(run_dir))
    return {
        "folder": str(folder),
        "stopping": running,
        "unverifiedPids": unverified,
        "note": ("stop requested; unverified PIDs were not signalled" if unverified else
                 "running workers stop within seconds and queued ones are skipped" if running else "nothing is running"),
    }


def cleanup_refusal(folder: Path, cutoff: float, protected: Sequence[Path]) -> Optional[str]:
    if linked_path(folder):
        return "linked directory"
    if any(is_inside(folder, current) or is_inside(current, folder) for current in protected):
        return "current orchestration"
    if any(child.is_dir() and re.match(r"^\d{2,}-", child.name) and not (child / "state.json").is_file()
           for child in folder.iterdir()):
        return "unverified wave"
    final = (*RAN_STATUSES, "skipped", "done")

    def check_wave_cleanup(run: Path) -> Optional[str]:
        if linked_path(run):
            return "linked wave"
        state = read_optional_json(run / "state.json")
        if not isinstance(state, dict) or state.get("status") not in final:
            return "unfinished wave"
        workers = state.get("workers")
        if not isinstance(workers, dict):
            return "unverified workers"
        for worker_id, worker in workers.items():
            if not isinstance(worker, dict) or worker.get("status") not in final:
                return "unfinished worker"
            outcome_path = run / "workers" / worker_id / "outcome.json"
            outcome = read_optional_json(outcome_path)
            if outcome_path.exists() and not isinstance(outcome, dict):
                return "unverified worker outcome"
            outcome = outcome or {}
            worktree = outcome.get("worktree") or worker.get("worktree")
            if worktree:
                if not isinstance(worktree, str) or Path(worktree).exists():
                    return "open worktree"
                # A missing directory may still be registered in git. Legacy records
                # without the origin cannot prove that it has been removed.
                origin = outcome.get("originCwd") or worker.get("originCwd")
                if not isinstance(origin, str) or not Path(origin).is_dir():
                    return "unverified worktree"
                try:
                    registered = run_git(Path(origin), ["worktree", "list", "--porcelain"]).decode("utf-8", errors="replace")
                except PlanError:
                    return "unverified worktree"
                if any(line.startswith("worktree ") and Path(line[9:]).resolve() == Path(worktree).resolve()
                       for line in registered.splitlines()):
                    return "open worktree"
        return None

    for run in wave_dirs(folder):
        refusal = check_wave_cleanup(run)
        if refusal:
            return refusal
        for children_dir in _child_wave_dirs(run):
            if linked_path(children_dir):
                return "linked wave"
            if not (children_dir / "state.json").is_file():
                return "unverified wave"
            refusal = check_wave_cleanup(children_dir)
            if refusal:
                return refusal
    latest = folder.stat().st_mtime
    def unreadable(error: OSError) -> None:
        raise error

    for directory, directories, files in os.walk(folder, followlinks=False, onerror=unreadable):
        for name in [*directories, *files]:
            path = Path(directory) / name
            latest = max(latest, path.lstat().st_mtime)
            if linked_path(path) and path.is_dir():
                return "linked directory"
    return "newer than cutoff" if latest >= cutoff else None


def cleanup_current_folders(home: Path) -> List[Path]:
    protected = []
    for pointer in [home / CURRENT_FILE, *(home / "current").glob("*.json")]:
        if not pointer.exists():
            continue
        value = read_optional_json(pointer)
        if not isinstance(value, dict) or not isinstance(value.get("folder"), str) or not value["folder"]:
            raise PlanError(f"cannot verify current orchestration pointer {pointer}; repair or remove it before clean")
        protected.append(Path(value["folder"]).resolve())
    return protected


def clean_payload(older_than: float, yes: bool) -> Dict[str, Any]:
    if not math.isfinite(older_than) or older_than < 0:
        raise PlanError("--older-than must be a nonnegative number of days")
    home = orchestrations_home().resolve()
    protected = cleanup_current_folders(home)
    candidates = list(home.iterdir()) if home.is_dir() else []
    candidates += list(Path(tempfile.gettempdir()).glob("alethe-orchestrate-*"))
    cutoff = time.time() - older_than * 86400
    eligible, deleted, skipped = [], [], []
    for folder in sorted(set(candidates)):
        if not folder.is_dir() or not ((folder / ORCHESTRATION_FILE).is_file() or (folder / "state.json").is_file()):
            continue
        try:
            refusal = cleanup_refusal(folder, cutoff, protected)
            if refusal:
                skipped.append({"folder": str(folder), "reason": refusal})
                continue
            eligible.append(str(folder))
            if yes:
                # Check again immediately before deletion; active/current folders
                # remain protected even when their state changed during the scan.
                protected.extend(cleanup_current_folders(home))
                refusal = cleanup_refusal(folder, cutoff, protected)
                if refusal:
                    skipped.append({"folder": str(folder), "reason": refusal})
                    continue
                shutil.rmtree(folder)
                deleted.append(str(folder))
        except OSError as error:
            skipped.append({"folder": str(folder), "reason": str(error)})
    return {"olderThanDays": older_than, "candidates": eligible, "deleted": deleted, "skipped": skipped,
            "note": "deleted eligible folders" if yes else "preview only; pass --yes to delete"}


def report_target(paths: Sequence[Path]) -> Tuple[List[Path], Optional[Path]]:
    if paths:
        folder = paths[0].expanduser().resolve() if len(paths) == 1 else None
        return find_run_dirs(paths), folder
    current = current_folder()
    if current is None:
        return find_run_dirs([]), None
    runs = wave_dirs(current)
    if not runs:
        raise PlanError(f"{current} has no waves yet; run one with run --in current")
    return runs, current


def list_payload(limit: int) -> List[Dict[str, Any]]:
    home = orchestrations_home()
    folders = [child for child in home.iterdir() if child.is_dir()] if home.is_dir() else []
    current = current_folder()
    if current is not None and current.resolve() not in {folder.resolve() for folder in folders}:
        folders.append(current)
    entries = []
    for folder in folders:
        meta = orchestration_meta(folder)
        runs = wave_dirs(folder)
        entry = {
            "folder": str(folder),
            "current": current is not None and folder.resolve() == current.resolve(),
            "title": meta.get("title"),
            "playbooks": [meta["playbook"]] if meta.get("playbook") else [],
            "startedAt": meta.get("createdAt"),
            "waves": len(runs),
            "status": None,
            "calls": 0,
            "tokens": None,
            "costUsd": None,
            "planChanges": len(read_journal(folder)),
        }
        if runs:
            try:
                report = build_report(runs, folder)
            except (PlanError, OSError):
                report = None
            if report is not None:
                totals = report["totals"]
                entry.update(
                    title=report["title"],
                    playbooks=report["playbooks"],
                    startedAt=entry["startedAt"] or report["startedAt"],
                    status=report["runs"][-1]["status"],
                    calls=totals["calls"],
                    tokens=totals["tokens"],
                    costUsd=totals["costUsd"],
                )
        if runs or meta:
            entries.append(entry)
    entries.sort(key=lambda entry: entry["startedAt"] or "", reverse=True)
    return entries[:limit]


def render_list(entries: Sequence[Dict[str, Any]]) -> str:
    if not entries:
        return "No orchestrations yet.\n"
    lines = []
    for entry in entries:
        started = local_time(entry["startedAt"])
        parts = [entry["title"] or Path(entry["folder"]).name]
        if entry["playbooks"]:
            parts.append("playbook " + ", ".join(entry["playbooks"]))
        parts.append(counted(entry["waves"], "wave") + (f", {entry['status']}" if entry["status"] else ""))
        parts.append(f"{counted(entry['calls'], 'call')}, {spend_text(entry['tokens'], entry['costUsd'])}")
        if entry["planChanges"]:
            parts.append(counted(entry["planChanges"], "plan change"))
        when = started.strftime("%Y-%m-%d %H:%M") if started else "----------------"
        lines.append(f"{'*' if entry['current'] else ' '} {when}  " + " | ".join(parts))
        lines.append(f"    {entry['folder']}")
    return "\n".join(lines) + "\n"


def claude_project_folder(cwd: Path) -> Path:
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))).expanduser()
    slug = "".join(char if char.isalnum() else "-" for char in str(cwd.expanduser().resolve()))
    return config / "projects" / slug


def session_transcript(cwd: Path, session: Optional[str] = None) -> Optional[Path]:
    folder = claude_project_folder(cwd)
    if session:
        if Path(session).name != session or "/" in session or "\\" in session:
            raise PlanError("session must be a session id, not a path")
        path = folder / (session + ".jsonl")
        return path if path.is_file() else None
    return max(folder.glob("*.jsonl"), key=lambda path: path.stat().st_mtime, default=None)


def session_state_filename(session: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_-]", "-", session)[:80] or "session"
    digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:12]
    return f"{safe}-{digest}.json"


def passive_state_path(session: str) -> Path:
    return orchestrations_home() / "passive" / session_state_filename(session)


def token_totals() -> Dict[str, Any]:
    return {**dict.fromkeys(TOKEN_PARTS, 0), "responses": 0, "firstTimestamp": None, "lastTimestamp": None}


def add_token_totals(total: Dict[str, Any], entry: Dict[str, Any]) -> None:
    for field in (*TOKEN_PARTS, "responses"):
        total[field] += entry[field]
    for field, choose in (("firstTimestamp", min), ("lastTimestamp", max)):
        stamps = [value for value in (total[field], entry[field]) if value is not None]
        total[field] = choose(stamps) if stamps else None


def transcript_anchor(handle: Any, offset: int) -> str:
    handle.seek(max(0, offset - 256))
    return hashlib.sha256(handle.read(min(offset, 256))).hexdigest()


def update_session_spend(path: Path, state: Dict[str, Any]) -> bool:
    """Read only appended complete lines. Rebuild all totals if any member was replaced."""
    path = path.expanduser().resolve()
    paths = [path, *sorted((path.parent / path.stem / "subagents").glob("*.jsonl"))]
    statuses = {str(item): item.stat() for item in paths}
    cache = state.get("spend", {})
    reset = cache.get("transcript") != str(path) or cache.get("version") != 1
    files = cache.get("files", {})
    if set(files) - set(statuses):
        reset = True
    for name, status in statuses.items():
        previous = files.get(name)
        if not previous:
            continue
        identity = [status.st_dev, status.st_ino]
        if (previous["identity"] != identity or status.st_size < previous["size"] or
                (status.st_size == previous["size"] and status.st_mtime_ns != previous["mtime"])):
            reset = True
        elif status.st_size != previous["size"] or status.st_mtime_ns != previous["mtime"]:
            with Path(name).open("rb") as handle:
                if transcript_anchor(handle, previous["offset"]) != previous["anchor"]:
                    reset = True
    if reset:
        cache = {"version": 1, "transcript": str(path), "files": {}, "seen": [],
                 "lead": {}, "delegated": {}, "delegatedRuns": []}
    changed = reset
    seen = set(cache["seen"])
    runs = set(cache["delegatedRuns"])
    usage_fields = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    for name, status in statuses.items():
        previous = cache["files"].get(name, {})
        if previous.get("size") == status.st_size and previous.get("mtime") == status.st_mtime_ns:
            continue
        changed = True
        offset = previous.get("offset", 0)
        subagent = name != str(path)
        with Path(name).open("rb") as handle:
            handle.seek(offset)
            while handle.tell() < status.st_size:
                start = handle.tell()
                line = handle.readline(status.st_size - start)
                if not line.endswith(b"\n"):
                    break  # Retry an unfinished line on the next invocation.
                offset = handle.tell()
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict) or event.get("type") != "assistant":
                    continue
                message = event.get("message")
                if not isinstance(message, dict) or not isinstance(message.get("usage"), dict):
                    continue
                identity = message.get("id") or event.get("requestId") or f"{name}:{start}"
                if not isinstance(identity, str) or identity in seen:
                    continue
                seen.add(identity)
                delegated = subagent or event.get("isSidechain") is True
                if delegated:
                    run_id = Path(name).stem if subagent else str(event.get("agentId") or event.get("sessionId") or "sidechain")
                    runs.add(run_id.removeprefix("agent-"))
                model = message.get("model")
                model = model if isinstance(model, str) and model else "unknown"
                models = cache["delegated" if delegated else "lead"]
                total = models.setdefault(model, token_totals())
                entry = token_totals()
                for field, raw_field in zip(TOKEN_PARTS, usage_fields):
                    value = number(message["usage"].get(raw_field))
                    entry[field] = int(value) if value is not None and math.isfinite(value) and value > 0 else 0
                entry["responses"] = 1
                stamp = timestamp(event.get("timestamp"))
                entry["firstTimestamp"] = entry["lastTimestamp"] = stamp.astimezone(dt.timezone.utc).isoformat() if stamp else None
                add_token_totals(total, entry)
            cache["files"][name] = {"offset": offset, "size": status.st_size, "mtime": status.st_mtime_ns,
                                    "identity": [status.st_dev, status.st_ino], "anchor": transcript_anchor(handle, offset)}
    cache["seen"] = sorted(seen)
    cache["delegatedRuns"] = sorted(runs)
    state["spend"] = cache
    return changed


def transcript_price(model: str, prices: Dict[str, Any]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    models = prices["models"]
    exact = "claude/" + model.removeprefix("claude/")
    if exact in models:
        return exact, models[exact]
    family = re.fullmatch(r"(?:claude-)?(opus|sonnet|haiku)(?:-\d[\d-]*)?", model)
    alias = "claude/" + family[1] if family else None
    return (alias, models[alias]) if alias in models else (None, None)


def priced_token_totals(total: Dict[str, Any], price: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    input_total = sum(total[field] for field in TOKEN_PARTS if field != "outputTokens")
    cost = 0.0 if price is not None else None
    for field, rate in zip(TOKEN_PARTS, ("input", "cacheRead", "cacheWrite", "output")):
        if cost is None:
            break
        if total[field] and (price is None or rate not in price):
            cost = None
            break
        cost += total[field] * (price or {}).get(rate, 0) / TOKENS_PER_MILLION
    return {**total, "cacheReadShare": total["cacheReadTokens"] / input_total if input_total else 0,
            "listPriceEstimateUsd": round(cost, 8) if cost is not None else None}


def session_spend_payload(state: Dict[str, Any], policy_path: Path) -> Dict[str, Any]:
    prices = load_prices(policy_path)
    cache = state.get("spend", {})
    result: Dict[str, Any] = {"transcript": cache.get("transcript"), "currency": "USD",
        "costLabel": "List-price estimate; a subscription yardstick, not a per-token bill",
        "delegatedRuns": len(cache.get("delegatedRuns", []))}
    combined: Dict[str, Any] = {}
    for category in ("lead", "delegated", "total"):
        raw = cache.get(category, {}) if category != "total" else combined
        models = {}
        total = token_totals()
        costs = []
        for model, tokens in raw.items():
            price_key, price = transcript_price(model, prices)
            entry = {**priced_token_totals(tokens, price), "priceKey": price_key}
            models[model] = entry
            add_token_totals(total, tokens)
            costs.append(entry["listPriceEstimateUsd"])
            if category != "total":
                add_token_totals(combined.setdefault(model, token_totals()), tokens)
        summary = priced_token_totals(total, None)
        summary["listPriceEstimateUsd"] = round(sum(costs), 8) if all(cost is not None for cost in costs) else None
        result[category] = {"models": models, "total": summary}
        if not cache:
            summary["listPriceEstimateUsd"] = None
    return result


def spend_payload(
    transcript: Optional[Path] = None, session: Optional[str] = None, cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    here = cwd or Path.cwd()
    path = transcript
    if path is None and session is None and os.environ.get("CLAUDE_CODE_SESSION_ID"):
        path = session_transcript(here, os.environ["CLAUDE_CODE_SESSION_ID"])
    path = path or session_transcript(here, session)
    if path is None or not path.expanduser().is_file():
        raise PlanError("no Claude transcript found; pass --transcript PATH or --session ID")
    cache_path = passive_state_path(session or path.stem)
    state = read_optional_json(cache_path) or {}
    if update_session_spend(path, state):
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(cache_path, state)
    return session_spend_payload(state, default_policy_path())


def session_spend_text(payload: Dict[str, Any]) -> str:
    lines = ["Claude session spend — list-price estimate (subscription yardstick, not a per-token bill)"]
    for category in ("lead", "delegated"):
        total = payload[category]["total"]
        cost = total["listPriceEstimateUsd"]
        amount = f"~${cost:.2f}" if cost is not None else "cost unknown"
        lines.append(f"{category.capitalize()}: {amount}, {total['responses']} responses, "
                     f"{total['cacheReadShare']:.0%} cache reads; " + ", ".join(f"{field}={total[field]:,}" for field in TOKEN_PARTS))
        for model, entry in payload[category]["models"].items():
            cost = entry["listPriceEstimateUsd"]
            lines.append(f"  {model}: " + (f"~${cost:.2f}" if cost is not None else "cost unknown") +
                         f", {entry['responses']} responses")
    total = payload["total"]["total"]
    cost = total["listPriceEstimateUsd"]
    lines.append("Total: " + (f"~${cost:.2f}" if cost is not None else "cost unknown") +
                 f"; {payload['delegatedRuns']} delegated runs; {total['firstTimestamp'] or 'unknown'} to {total['lastTimestamp'] or 'unknown'}")
    return "\n".join(lines) + "\n"


def mode_scope(cwd: Path) -> Path:
    cwd = cwd.expanduser().resolve()
    return checkout_root(cwd) or cwd


def mode_rule(value: Any) -> Optional[str]:
    if not isinstance(value, str) or len(value) > NOTE_LIMITS["note"]:
        return None
    text = "".join(char for char in value if ord(char) >= 32 and not 127 <= ord(char) <= 159).strip()
    return text if text and len(text) <= NOTE_LIMITS["note"] else None


def mode_date(value: Any) -> Optional[dt.datetime]:
    if isinstance(value, str):
        try:
            stamp = timestamp(value)
            return stamp.astimezone(dt.timezone.utc) if stamp is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def sanitized_mode(raw: Dict[str, Any], now: float) -> Dict[str, Any]:
    goal, care = raw.get("goal"), raw.get("care")
    since = mode_date(raw.get("since"))
    mode = {
        "goal": goal if isinstance(goal, str) and goal in MODE_GOALS else "balanced",
        "care": care if isinstance(care, str) and care in ("normal", "careful") else "normal",
        "since": (since or timestamp(now)).astimezone(dt.timezone.utc).isoformat(),
        "rules": [],
    }
    rules = raw.get("rules")
    for value in rules if isinstance(rules, list) else []:
        rule = mode_rule(value)
        if rule and rule not in mode["rules"]:
            mode["rules"].append(rule)
            if len(mode["rules"]) == MAX_MODE_RULES:
                break
    seen = number(raw.get("seenAt"))
    if seen is not None and seen >= 0 and timestamp(seen) is not None:
        mode["seenAt"] = seen
    return mode


def read_mode_state(now: float) -> Dict[str, Any]:
    raw = read_optional_json(orchestrations_home() / MODES_FILE)
    raw = raw if isinstance(raw, dict) else {}
    modes = raw.get("modes") if isinstance(raw.get("modes"), dict) else {}
    everywhere = raw.get("everywhere")
    clean = {scope: sanitized_mode(mode, now) for scope, mode in modes.items() if isinstance(mode, dict)}
    off_in = raw.get("offIn")
    state = {
        "modes": {
            scope: mode
            for scope, mode in clean.items()
            if "seenAt" in mode and now - mode["seenAt"] < MODE_IDLE_SECONDS
        },
        "everywhere": sanitized_mode(everywhere, now) if isinstance(everywhere, dict) else None,
        "offIn": [scope for scope in off_in if isinstance(scope, str)] if isinstance(off_in, list) else [],
        "passive": raw.get("passive") is not False,
    }
    if state["everywhere"] is not None:
        expires = mode_date(everywhere.get("expiresAt"))
        migrate = expires is None
        if migrate:
            since = timestamp(state["everywhere"]["since"])
            expires = timestamp(since.timestamp() + MODE_EVERYWHERE_DAYS * 86400) or timestamp(now + MODE_EVERYWHERE_DAYS * 86400)
        state["everywhere"]["expiresAt"] = expires.astimezone(dt.timezone.utc).isoformat()
        if migrate:
            # Anchor legacy modes once; a missing date must not renew on every read.
            save_mode_state(state)
        if expires <= timestamp(now):
            state["everywhere"] = None
    return state


def save_mode_state(state: Dict[str, Any]) -> None:
    home = orchestrations_home()
    home.mkdir(parents=True, exist_ok=True)
    atomic_write_json(home / MODES_FILE, {"version": 1, **state})


def covers(scope: str, here: Path) -> bool:
    return here == Path(scope) or is_inside(here, Path(scope))


def effective_mode(state: Dict[str, Any], here: Path) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    matches = [scope for scope in state["modes"] if covers(scope, here)]
    if matches:
        scope = max(matches, key=len)
        return scope, state["modes"][scope]
    if any(covers(scope, here) for scope in state["offIn"]):
        return None, None
    if state["everywhere"]:
        return None, state["everywhere"]
    if state.get("passive", True) and os.environ.get("ALETHE_PASSIVE") != "0":
        return "default", {"goal": "passive", "care": "normal", "rules": []}
    return None, None


def updated_mode(
    mode: Optional[Dict[str, Any]], goal: Optional[str], care: Optional[str], rules: Sequence[str], clear_rules: bool
) -> Dict[str, Any]:
    mode = dict(mode or {"goal": "balanced", "care": "normal", "rules": [], "since": now_iso()})
    if goal:
        mode["goal"] = goal
    if care:
        mode["care"] = care
    kept = [] if clear_rules else list(mode.get("rules") or [])
    for rule in rules:
        text = mode_rule(optional_note(rule, "rule", NOTE_LIMITS["note"]))
        if text and text not in kept:
            kept.append(text)
    if len(kept) > MAX_MODE_RULES:
        raise PlanError(f"keep at most {MAX_MODE_RULES} rules; pass --clear-rules to start over")
    mode["rules"] = kept
    return mode


def mode_payload(
    action: str,
    cwd: Path,
    goal: Optional[str],
    care: Optional[str],
    rules: Sequence[str],
    clear_rules: bool,
    everywhere: bool = False,
) -> Dict[str, Any]:
    now = time.time()
    state = read_mode_state(now)
    if everywhere:
        if action == "off":
            state.update(everywhere=None, offIn=[], passive=False)
            save_mode_state(state)
        elif action == "on":
            state["passive"] = True
            state["everywhere"] = updated_mode(state["everywhere"], goal, care, rules, clear_rules)
            state["everywhere"]["since"] = timestamp(now).isoformat()
            state["everywhere"]["expiresAt"] = timestamp(now + MODE_EVERYWHERE_DAYS * 86400).isoformat()
            save_mode_state(state)
        return {"everywhere": state["everywhere"], "passive": state["passive"],
                "expiresAt": state["everywhere"].get("expiresAt") if state["everywhere"] is not None else None}
    scope = str(mode_scope(cwd))
    if action == "show":
        found, mode = effective_mode(state, Path(scope))
        source = "off" if mode is None else "default" if found == "default" else "project" if found else "everywhere"
        reason = source
        if mode is None:
            reason = ("project off" if any(covers(entry, Path(scope)) for entry in state["offIn"]) else
                      "ALETHE_PASSIVE=0" if os.environ.get("ALETHE_PASSIVE") == "0" else "everywhere off")
        return {"scope": scope, "on": mode is not None, "source": source, "reason": reason,
                "passive": mode is not None and mode.get("goal") == "passive", **(mode or {})}
    if action == "off":
        state["modes"].pop(scope, None)
        if scope not in state["offIn"]:
            state["offIn"].append(scope)
        save_mode_state(state)
        return {"scope": scope, "on": False}
    state["offIn"] = [entry for entry in state["offIn"] if entry != scope]
    mode = updated_mode(state["modes"].get(scope), goal, care, rules, clear_rules)
    mode["seenAt"] = now
    state["modes"][scope] = mode
    save_mode_state(state)
    return {"scope": scope, "on": True, "source": "project", **mode}


def mode_reminder(mode: Dict[str, Any], everywhere: bool) -> str:
    goal = mode.get("goal") if mode.get("goal") in MODE_GOALS else "balanced"
    where = "in every project" if everywhere else "for this project"
    parts = [
        f"Alethe orchestration is on {where}, so the user does not need to call it.",
        f"Goal: {goal}, {MODE_GOALS[goal]}.",
    ]
    if mode.get("care") == "careful":
        parts.append(f"Careful: {MODE_CAREFUL}.")
    rules = [rule for rule in mode.get("rules") or [] if isinstance(rule, str)]
    if rules:
        parts.append("User rules: " + "; ".join(rules) + ".")
    if goal == "freestyle":
        parts.append(MODE_FREESTYLE + " '/alethe off' turns this off here.")
        return " ".join(parts)
    parts.append(
        "Follow the alethe skill for each request: do it yourself when that is cheaper, "
        "delegate bounded units when it pays, and leave any other skill or spec workflow in charge of "
        "its own steps. Before the first dispatch, show the user one line per unit: provider, model and why. "
        "'/alethe off' turns this off here."
    )
    return " ".join(parts)


def session_quota(event: Dict[str, Any], cwd: Path, now: float) -> Tuple[Dict[str, Any], Dict[str, Any], Path]:
    """Quota readings for a hook, reusing the session's passive cache so a prompt stays cheap."""
    session = event.get("session_id")
    transcript = Path(event["transcript_path"]).expanduser() if event.get("transcript_path") else None
    session = str(session or (transcript.stem if transcript else "cwd:" + str(cwd.resolve())))
    cache_path = passive_state_path(session)
    state = read_optional_json(cache_path) or {}
    check = state.setdefault("check", {})
    scan = now - float(number(check.get("lastQuotaScan")) or 0) >= QUOTA_SCAN_SECONDS
    usage, _ = passive_usage(state, default_policy_path(), now, scan=scan)
    if scan:
        check["lastQuotaScan"] = now
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(cache_path, state)
    return usage, state, cache_path


def quota_lines(usage: Dict[str, Any]) -> str:
    settings = playbook_settings()["passive"]
    return passive_quota_text(usage, load_prices(default_policy_path()), settings)


def agent_guard_output(event: Dict[str, Any], cwd: Path, mode: Dict[str, Any], now: float) -> str:
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    usage, state, cache_path = session_quota(event, cwd, now)
    policy = load_policy(default_policy_path())
    notes = []
    check = state.setdefault("check", {})
    if not check.get("planReminded"):
        notes.append("Alethe: before this dispatch, show the user one line per unit: provider, model and why.")
        check["planReminded"] = True
        atomic_write_json(cache_path, state)
    label = " ".join(str(tool_input.get(key) or "") for key in ("subagent_type", "description"))
    installed = available_builtin_providers()
    guidance = lead_quota_guidance(usage, policy, installed)
    if not guidance and policy.get("spareLead"):
        guidance = spare_lead_agent_guidance(usage, installed)
    decision = None
    if guidance and IMPLEMENTATION_AGENT.search(label or "general-purpose") and policy["agentGuard"] != "off":
        notes.append(guidance)
        decision = {"ask": "ask", "deny": "deny"}.get(policy["agentGuard"])
    if not notes:
        return ""
    output: Dict[str, Any] = {"hookEventName": "PreToolUse", "additionalContext": " ".join(notes)}
    if decision:
        output["permissionDecision"] = decision
        output["permissionDecisionReason"] = guidance
    return json.dumps({"hookSpecificOutput": output}, ensure_ascii=False) + "\n"


def last_assistant_context_tokens(transcript_path: Path) -> Optional[int]:
    size = transcript_path.stat().st_size
    offset = max(0, size - LEAD_CONTEXT_SCAN_BYTES)
    with transcript_path.open("rb") as handle:
        if offset:
            handle.seek(offset)
            handle.readline()
        chunk = handle.read()
    for raw_line in reversed(chunk.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "assistant":
            continue
        message = entry.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        if not isinstance(usage, dict):
            continue
        total = 0
        for field in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
            val = number(usage.get(field))
            if val is not None and math.isfinite(val) and val > 0:
                total += int(val)
        return total
    return None


def lead_context_warning(event: Dict[str, Any], policy: Dict[str, Any]) -> Optional[str]:
    threshold = policy.get("leadContextWarnTokens", DEFAULT_LEAD_CONTEXT_WARN_TOKENS)
    if not isinstance(threshold, int) or threshold <= 0:
        return None
    raw_path = event.get("transcript_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            return None
        context = last_assistant_context_tokens(path)
    except OSError:
        return None
    if context is None or context < threshold:
        return None
    thousands = round(context / 1000)
    return (
        f"Lead context ~{thousands}k tokens: every tool call re-reads it. "
        "Keep this turn short and delegate; at the next milestone ask the user to /compact "
        "or start a fresh session with a handoff note."
    )


def _path_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _find_git_root(path: Path) -> Optional[Path]:
    current = path if path.is_dir() else path.parent
    for folder in (current, *current.parents):
        if (folder / ".git").exists():
            return folder
    return None


def lead_edit_guard_output(event: Dict[str, Any], cwd: Path) -> str:
    policy_path = default_policy_path()
    policy = load_policy(policy_path)
    guard = policy.get("leadEditGuard", "off")
    if guard == "off":
        return ""
    tool_input = event.get("tool_input") if isinstance(event.get("tool_input"), dict) else {}
    raw_path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return ""
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        target = cwd.expanduser() / target
    target = target.resolve()
    git_root = _find_git_root(target)
    if git_root is None:
        return ""
    if target.suffix.lower() in NON_CODE_EXTENSIONS:
        return ""
    if any(part in NON_CODE_SEGMENTS for part in target.parts):
        return ""
    config_dir = policy_path.expanduser().resolve().parent
    if _path_within(target, config_dir):
        return ""
    temp_dir = Path(tempfile.gettempdir()).resolve()
    if _path_within(target, temp_dir) and not _path_within(git_root, temp_dir):
        return ""
    if event.get("tool_name") == "Edit":
        old_str = tool_input.get("old_string")
        new_str = tool_input.get("new_string")
        if (isinstance(old_str, str) and isinstance(new_str, str)
                and len(old_str.splitlines()) <= LEAD_EDIT_TRIVIAL_MAX_LINES
                and len(new_str.splitlines()) <= LEAD_EDIT_TRIVIAL_MAX_LINES):
            return ""
    message = (
        'alethe leadEditGuard: the lead does not write code; send this fix to a worker with '
        'orchestrate.py fix <worker-id> --notes "..." (or a one-worker plan). One-line fixes pass.'
    )
    output: Dict[str, Any] = {"hookEventName": "PreToolUse", "additionalContext": message}
    decision = {"ask": "ask", "deny": "deny"}.get(guard)
    if decision:
        output["permissionDecision"] = decision
        output["permissionDecisionReason"] = message
    return json.dumps({"hookSpecificOutput": output}, ensure_ascii=False) + "\n"


def hook_stdin() -> str:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is None:
        return sys.stdin.read()
    return stream.read().decode("utf-8", errors="replace")


def hook_output(stdin_text: str) -> str:
    if os.environ.get(WORKER_ENV_FLAG) == "1":
        return ""
    try:
        event = json.loads(stdin_text) if stdin_text.strip() else {}
        cwd = Path(event.get("cwd") or os.getcwd()) if isinstance(event, dict) else Path(os.getcwd())
        event_name = event.get("hook_event_name", "UserPromptSubmit")
        if event_name not in ("UserPromptSubmit", "PostToolUse", "PreToolUse"):
            return ""
        now = time.time()
        state = read_mode_state(now)
        scope, mode = effective_mode(state, cwd.expanduser().resolve())
        if mode is None:
            return ""
        if scope not in (None, "default") and now - float(number(mode.get("seenAt")) or 0) > MODE_REFRESH_SECONDS:
            mode["seenAt"] = now
            save_mode_state(state)
        if event_name == "PreToolUse":
            tool_name = event.get("tool_name")
            if tool_name in EDIT_TOOLS:
                return lead_edit_guard_output(event, cwd)
            if tool_name not in AGENT_TOOLS or mode.get("goal") == "freestyle":
                return ""
            return agent_guard_output(event, cwd, mode, now)
        policy = load_policy(default_policy_path())
        if mode.get("goal") == "passive":
            output = passive_hook(event, cwd, mode, now)
            if event_name == "UserPromptSubmit":
                usage, installed = session_quota(event, cwd, now)[0], available_builtin_providers()
                for guidance in (lead_quota_guidance(usage, policy, installed),
                                 exhausted_provider_guidance(usage, playbook_settings()["passive"]["prefer"], installed),
                                 lead_context_warning(event, policy)):
                    if guidance and guidance not in output:
                        output = (output.rstrip("\n") + "\n" if output else "") + guidance + "\n"
            return output
        if event_name != "UserPromptSubmit":
            return ""
        text = mode_reminder(mode, scope is None)
        if mode.get("goal") != "freestyle":
            usage = session_quota(event, cwd, now)[0]
            text += " Quota: " + quota_lines(usage)
            installed = available_builtin_providers()
            for guidance in (lead_quota_guidance(usage, policy, installed),
                             exhausted_provider_guidance(usage, playbook_settings()["passive"]["prefer"], installed)):
                if guidance:
                    text += " " + guidance
        context_warning = lead_context_warning(event, policy)
        if context_warning:
            text += "\n" + context_warning
        return text + "\n"
    except Exception:  # A hook must never block the user's prompt.
        return ""


def file_signature(path: Path) -> Optional[List[int]]:
    try:
        status = path.stat()
        return [status.st_mtime_ns, status.st_size, status.st_dev, status.st_ino]
    except OSError:
        return None


def passive_usage(
    state: Dict[str, Any], policy_path: Path, now: float, scan: bool,
) -> Tuple[Dict[str, Any], bool]:
    """Scan Codex sessions only for a due check; otherwise inspect its last known file."""
    check = state.setdefault("check", {})
    reading = check.get("codexReading")
    source = Path(reading["source"]) if reading and reading.get("source") else None
    signature = file_signature(source) if source else None
    usage_signature = file_signature(policy_path.with_name(USAGE_FILE))
    changed = scan or signature != check.get("codexSignature") or usage_signature != check.get("usageSignature")
    if scan or (source and signature != check.get("codexSignature")):
        reading = codex_quota(path=None if scan else source)
        check["codexReading"] = reading
        source = Path(reading["source"]) if reading and reading.get("source") else None
        check["codexSignature"] = file_signature(source) if source else None
    if changed or "readings" not in check:
        readings = saved_usage(policy_path)
        if reading:
            readings["codex"] = reading
        check["readings"] = readings
        check["usageSignature"] = usage_signature
    usage = usage_payload(policy_path, refresh=False, now=dt.datetime.fromtimestamp(now, dt.timezone.utc),
                          readings=check["readings"])
    previous = check.get("quotaState", {})
    current = {}
    transition = False
    for provider in passive_quota_providers(usage):
        for name, window in usage["providers"][provider]["windows"].items():
            key = provider + "/" + name
            flags = {"low": window["low"] and not window["stale"],
                     "blocked": window["blocked"] and not window["stale"], "reset": window["reset"],
                     "resetsAt": window["resetsAt"], "usedPercent": window["usedPercent"]}
            old = previous.get(key, {})
            if old:
                transition |= any(flags[field] and not old.get(field) for field in ("low", "blocked", "reset"))
                transition |= (flags["resetsAt"] != old.get("resetsAt") and
                               flags["usedPercent"] < old.get("usedPercent", 0))
            elif "quotaState" in check:
                transition |= flags["low"] or flags["blocked"]
            current[key] = flags
    check["quotaState"] = current
    return usage, bool(transition)


PASSIVE_PROVIDER_LABELS = {"codex": "Codex", "claude": "Claude", "agy": "Antigravity"}
QUOTA_SCAN_SECONDS = 300


def passive_quota_providers(usage: Dict[str, Any]) -> List[str]:
    """Codex and Claude always; Antigravity only once it has a reading, so it adds no noise without it."""
    providers = ["codex", "claude"]
    agy = usage["providers"].get("agy")
    if agy and not agy["missing"]:
        providers.append("agy")
    return providers


def passive_quota_text(usage: Dict[str, Any], prices: Dict[str, Any], settings: Dict[str, Any]) -> str:
    parts = []
    for provider in passive_quota_providers(usage):
        windows = usage["providers"][provider]["windows"]
        labels = []
        available = []
        names: Tuple[str, ...] = MAIN_QUOTA_WINDOWS
        if provider == "agy":
            names = (*MAIN_QUOTA_WINDOWS, *(key for key in ("3p-5h", "3p-week") if key in windows))
        for name in names:
            window = windows.get(name)
            known = window is not None and not window["stale"] and not window["reset"]
            label = f"{name} {window['usedPercent']:g}%" if known else f"{name} unknown"
            stamp = timestamp(window["resetsAt"]) if known else None
            if stamp:
                # A short window resets within hours; a longer one needs the date, not only the weekday.
                label += stamp.astimezone().strftime(" (resets %H:%M)" if name.endswith("5h") else " (resets %a %b %d %H:%M)")
            labels.append(label)
            if name in MAIN_QUOTA_WINDOWS:
                available.append(known and not window["low"] and not window["blocked"])
        text = PASSIVE_PROVIDER_LABELS.get(provider, provider) + " " + ", ".join(labels)
        # Spare room is worth spending only on a subscription worker the user prefers; the lead's own
        # Claude is never "spare", and an API-billed provider costs money per token.
        if (provider != "claude" and provider in settings["prefer"] and all(available)
                and prices["billing"].get(provider, "subscription") == "subscription"):
            text += ": room to spare, hand it bounded units"
        if usage["providers"][provider]["blocked"] and not usage["providers"][provider]["stale"]:
            text += ": blocked, ask before using"
        elif usage["providers"][provider]["low"] and not usage["providers"][provider]["stale"]:
            text += ": low, ask before using"
        parts.append(text + ".")
    return " ".join(parts)


def providers_with_room(usage: Dict[str, Any], installed: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Non-Claude providers with fresh room, and installed ones whose quota is unknown."""
    room, unknown = [], []
    for provider in installed:
        if provider == "claude":
            continue
        reading = usage["providers"].get(provider)
        if not reading or reading["missing"] or reading["stale"]:
            unknown.append(provider)
        elif not reading["low"] and not reading["blocked"]:
            room.append(provider)
    return room, unknown


def exhausted_provider_guidance(usage: Dict[str, Any], prefer: Sequence[str], installed: Sequence[str]) -> str:
    """When a preferred worker provider is out of room, name the next one instead of waiting for its reset."""
    room, _ = providers_with_room(usage, installed)
    lines = []
    for provider in prefer:
        reading = usage["providers"].get(provider)
        if provider == "claude" or provider not in installed or not reading or reading["missing"] or reading["stale"]:
            continue
        if not (reading["low"] or reading["blocked"]):
            continue
        windows = reading["windows"]
        worst = max((name for name in MAIN_QUOTA_WINDOWS if name in windows), key=lambda name: windows[name]["usedPercent"])
        stamp = timestamp(windows[worst]["resetsAt"])
        when = stamp.astimezone().strftime(" (resets %H:%M)") if stamp else ""
        others = [other for other in room if other != provider]
        label = PASSIVE_PROVIDER_LABELS.get(provider, provider)
        if others:
            names = ", ".join(PASSIVE_PROVIDER_LABELS.get(other, other) for other in others)
            lines.append(f"Alethe: {label} {worst} is at {windows[worst]['usedPercent']:g}%{when}; send its pending "
                         f"units to {names} now instead of waiting for the reset.")
    return " ".join(lines)


def spare_lead_agent_guidance(usage: Dict[str, Any], installed: Sequence[str]) -> str:
    """Plain instruction for the lead when spareLead is on and an implementation Agent subagent is called."""
    room, unknown = providers_with_room(usage, installed)
    targets = room or unknown
    names = ", ".join(PASSIVE_PROVIDER_LABELS.get(provider, provider) for provider in targets)
    target_text = f" ({names})" if names else ""
    return (
        f"Alethe: spareLead is on, and every Agent subagent draws on Claude's quota. "
        f"Send this implementation unit to an alethe worker{target_text} (new, run --detach, wait) instead."
    )


def lead_quota_guidance(usage: Dict[str, Any], policy: Dict[str, Any], installed: Sequence[str]) -> str:
    """Plain instruction for the lead when its own Claude quota is critical."""
    claude = usage["providers"].get("claude")
    if not claude or claude["missing"] or not (claude["low"] or claude["blocked"]):
        return ""
    windows = claude["windows"]
    worst = max((name for name in MAIN_QUOTA_WINDOWS if name in windows), key=lambda name: windows[name]["usedPercent"])
    percent = windows[worst]["usedPercent"]
    age = " (last reading)" if claude["stale"] else ""
    room, unknown = providers_with_room(usage, installed)
    names = lambda providers: ", ".join(PASSIVE_PROVIDER_LABELS.get(provider, provider) for provider in providers)
    text = (f"Alethe: Claude {worst} is at {percent:g}%{age}, past the {usage['criticalThreshold']:g}% critical "
            "threshold. This session and every Agent subagent, haiku and sonnet included, draw on that quota.")
    targets = room or unknown
    if targets:
        text += (f" Send implementation, test and review units to {names(targets)} as alethe workers "
                 f"(new, run --detach, wait), not to Agent subagents")
        text += "; check their quota with `usage` first." if not room else "."
    else:
        text += " No other provider is installed with room."
    if policy["providerSwitch"] == "ask" or not targets:
        text += (" Before the next dispatch, tell the user Claude is critical and ask whether to move the work"
                 + (f" to {names(targets)}" if targets else "") + ", wait, or continue on Claude.")
    return text


def passive_spend_line(payload: Dict[str, Any], quota_text: str) -> str:
    lead = payload["lead"]["total"]
    if not lead["responses"]:
        # A new session's transcript has no responses yet: nothing to estimate, so say so plainly.
        return f"Alethe passive: this session has no lead responses yet, {payload['delegatedRuns']} delegated runs. {quota_text}"
    cost = lead["listPriceEstimateUsd"]
    amount = f"~${cost:.2f} list" if cost is not None else "list-price estimate unknown"
    models = ", ".join(model.removeprefix("claude-") for model in payload["lead"]["models"]) or "model unknown"
    return (f"Alethe passive: this session {amount} on {models} ({lead['cacheReadShare']:.0%} cache reads), "
            f"{payload['delegatedRuns']} delegated runs. {quota_text}")


def python_command() -> str:
    """The interpreter running this hook; on Windows `python3` is often the Microsoft Store stub."""
    executable = sys.executable
    if not executable or not Path(executable).is_file():
        return "python3"
    return f'"{executable}"' if re.search(r"\s", executable) else executable


def passive_brief(settings: Dict[str, Any]) -> str:
    return (
        f"Use the alethe skill; commands: {python_command()} \"{Path(__file__).resolve()}\" <command>. "
        "Alethe passive: work normally, without a playbook/plan/waves unless asked. Autonomously delegate cheaper "
        "bounded scouting, checked edits, tests or finished-diff reviews; keep small/ambiguous/design/coupled "
        "work and integration. Honor billing/passive.prefer: Codex first with fresh 5h/week below "
        "quota.criticalThreshold; unused subscription quota expires. Use one-worker economy via "
        "new/run --detach/wait; pin model/effort. Agent subagents bill Claude too: never when Claude is low. "
        "Announce delegation in one line. Auto-delegate only to fresh-room subscription workers (default billing); "
        "API/unknown/stale needs approval. "
        f"Ask above {settings['askAboveWorkers']} parallel workers, on low providers, higher cost or past quota.stopAt. "
        "Suggest /model sonnet once as routine spend climbs; user chooses. "
        "/alethe off: project; /alethe off everywhere: all."
    )


def passive_hook(event: Dict[str, Any], cwd: Path, mode: Dict[str, Any], now: float) -> str:
    session = event.get("session_id")
    transcript = Path(event["transcript_path"]).expanduser() if event.get("transcript_path") else None
    session = str(session or (transcript.stem if transcript else "cwd:" + str(cwd.resolve())))
    cache_path = passive_state_path(session)
    state = read_optional_json(cache_path) or {}
    before = copy.deepcopy(state)
    settings = playbook_settings()["passive"]
    check = state.setdefault("check", {})
    check["checkEveryMinutes"] = settings["checkEveryMinutes"]
    prompt = event.get("hook_event_name", "UserPromptSubmit") == "UserPromptSubmit"
    first = prompt and not check.get("briefPrinted")
    check.setdefault("lastPrinted", now)
    timed = now - check["lastPrinted"] >= settings["checkEveryMinutes"] * 60
    if transcript is None:
        transcript = session_transcript(cwd, event.get("session_id"))
    if transcript is not None and transcript.is_file():
        update_session_spend(transcript, state)
    payload = session_spend_payload(state, default_policy_path())
    cost = payload["lead"]["total"]["listPriceEstimateUsd"]
    step = int(cost / settings["spendStepUsd"]) if cost is not None else 0
    spent = step > check.get("spendStep", step)
    usage, transition = passive_usage(state, default_policy_path(), now, scan=first or timed or spent)
    due = first or timed or spent or transition
    output = ""
    if due:
        quota_text = passive_quota_text(usage, load_prices(default_policy_path()), settings)
        output = passive_spend_line(payload, quota_text)
        if first:
            output = passive_brief(settings) + "\n" + output
            check["briefPrinted"] = True
        if mode.get("care") == "careful":
            output += " Careful: " + MODE_CAREFUL + "."
        rules = [rule for rule in mode.get("rules", []) if isinstance(rule, str)]
        if rules:
            output += " User rules: " + "; ".join(rules) + "."
        check.update(lastPrinted=now, spendStep=step)
    else:
        check.setdefault("spendStep", step)
    if state != before:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(cache_path, state)
    if not output:
        return ""
    if not prompt:
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": output}}) + "\n"
    return output + "\n"


def write_utf8(text: str) -> None:
    """Claude Code reads hook output as UTF-8; a Windows console code page would mangle or drop it."""
    stream = getattr(sys.stdout, "buffer", None)
    if stream is None:
        sys.stdout.write(text)
        return
    sys.stdout.flush()
    stream.write(text.encode("utf-8"))
    stream.flush()


def task_text(worker: Dict[str, Any]) -> str:
    return worker["task"].split("\n\nRuntime contract:", 1)[0]


def dirty_checkout(cwd: str) -> bool:
    try:
        return bool(run_git(Path(cwd), ["status", "--porcelain"], timeout=60).strip())
    except PlanError:
        return False


def pinned_provider_hint(worker: Dict[str, Any], policy: Dict[str, Any], usage: Dict[str, Any]) -> Optional[str]:
    """Say when quota routing would have placed a pinned unit elsewhere. Advice only; never raises."""
    try:
        pinned = worker["requestedProvider"]
        # A unit already moved off its pin carries its own routing note; claudeSkills cannot run on auto.
        if (pinned in ("auto", "freellmapi", "custom") or worker["provider"] != pinned or worker.get("resume")
                or worker.get("continued") or worker.get("claudeSkills")):
            return None
        threshold = usage["criticalThreshold"]
        pinned_room = quota.headroom(usage["providers"].get(pinned), threshold)
        if pinned_room is None:
            return None
        lead = routing.lead_family(os.environ, policy, available_builtin_providers())
        first_choice, last_resort = routing.spare_lead_choices(policy, lead, worker.get("roleProviders") or ())
        other, reason, room = routing.pick_provider(
            routing_candidates(worker, policy, usage), usage, first_choice, policy["providerOrder"],
            last_resort=last_resort,
        )
        if other is None or other == pinned or room is None:
            return None
        if not (room - pinned_room >= PINNED_HINT_POINTS or (pinned_room <= 0 and room > 0)):
            return None
        hint = (f"{worker['id']}: provider {pinned} is pinned; the router would pick {other} ({reason}); "
                "use provider auto to let quota decide")
        if worker.get("pinnedModel"):
            hint += " (and drop model and effort, which auto does not accept)"
        return hint
    except Exception:
        return None


WINDOWS_ABS_PATH_RE = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s"\'`<>|*?()\[\]{},;]+')
POSIX_ABS_PATH_RE = re.compile(r'(?<![A-Za-z0-9_.:/])/[A-Za-z0-9._-]+/[A-Za-z0-9._/@-]+')
QUOTED_ABS_PATH_RE = re.compile(r'''(["'])([A-Za-z]:[\\/][^"'\r\n]+|/[A-Za-z0-9._-]+/[^"'\r\n]+)\1''')


def cited_outside_paths(worker: Dict[str, Any]) -> List[str]:
    if not worker.get("cwd"):
        return []
    text = task_text(worker)
    cwd_path = Path(worker["cwd"]).resolve()
    attached = set()
    for raw_att in [*(worker.get("attachments") or []), *(worker.get("attach") or [])]:
        try:
            attached.add(Path(raw_att).resolve())
        except (OSError, ValueError):
            pass
    candidates: List[str] = []
    masked = text
    for match in QUOTED_ABS_PATH_RE.finditer(text):
        candidates.append(match.group(2))
    masked = QUOTED_ABS_PATH_RE.sub(" ", masked)
    for pattern in (WINDOWS_ABS_PATH_RE, POSIX_ABS_PATH_RE):
        for match in pattern.finditer(masked):
            candidates.append(match.group(0).rstrip(".:,;)]"))
    outside: List[str] = []
    seen = set()
    for raw_path in candidates:
        if raw_path in seen:
            continue
        seen.add(raw_path)
        try:
            resolved = Path(raw_path).expanduser().resolve()
        except (OSError, ValueError):
            continue
        if raw_path.startswith("/") and not resolved.exists():
            continue
        if is_inside(resolved, cwd_path):
            continue
        if resolved in attached:
            continue
        outside.append(raw_path)
    return outside


def plan_warnings(plan: Dict[str, Any], usage: Optional[Dict[str, Any]] = None) -> List[str]:
    workers = plan["workers"]
    warnings: List[str] = []
    seen_recipes = set()
    for worker in workers:
        summary = worker.get("worktreeRecipeSummary")
        recipe_path = worker.get("worktreeRecipePath")
        if summary and recipe_path not in seen_recipes:
            seen_recipes.add(recipe_path)
            warnings.append(summary)
    blind = []
    for worker in workers:
        label = Path(worker["command"]).stem if worker["provider"] == "custom" else worker["provider"]
        if worker["provider"] not in COST_REPORTING_PROVIDERS and label not in blind:
            blind.append(label)
    if "maxReportedCostUsd" in plan["budget"] and blind:
        warnings.append(
            f"maxReportedCostUsd only sees cost that Claude reports; {listed(blind)} "
            f"{'report' if len(blind) > 1 else 'reports'} none, so cap {'them' if len(blind) > 1 else 'it'} "
            "with maxReportedTokens or maxCalls"
        )
    writers = [worker for worker in workers if worker["mode"] == "write"]
    small = [worker for worker in writers if len(task_text(worker).split()) <= 50]
    if len(writers) >= 2 and len(small) == len(writers):
        warnings.append(
            f"{len(writers)} writers with short briefs: each worker first loads its own CLI context, "
            "so these may cost less done directly or as one worker"
        )
    for worker in workers:
        name = worker["id"]
        hint = pinned_provider_hint(worker, plan["policy"], usage) if usage is not None else None
        if hint:
            warnings.append(hint)
        if (worker["provider"] == "agy" and worker["mode"] == "write" and worker.get("requires")
                and not merged_allow_commands(worker, Path(worker["cwd"]))):
            warnings.append(f"{name}: agy runs headless with every shell command denied; list the exact commands it "
                            "needs in allowCommands (or set acceptance) so it can run "
                            + ", ".join(worker["requires"]))
        requested = task_text(worker)
        if worker.get("reviewDiff"):
            requested = REVIEW_DIFF_REQUEST.sub(" ", requested)
        if worker["provider"] == "agy" and worker["mode"] == "read-only" and AGY_COMMAND_REQUEST.search(requested):
            warnings.append(f"{name}: a read-only agy worker cannot run shell commands; give it the output as a file "
                            "or use Codex or Claude, or set reviewDiff so the runner attaches the diff")
        if worker["provider"] == "agy" and worker["idleTimeoutSeconds"] is not None:
            warnings.append(f"{name}: agy only emits JSON at completion; idleTimeoutSeconds is ignored")
        custom_args = worker.get("args", []) if worker["provider"] == "custom" else []
        if not (worker["model"] or flag_value(custom_args, "--model")):
            warnings.append(
                f"{name} runs on {worker['provider']}'s default model, which may be its most expensive; set a tier or a model"
            )
        if worker["provider"] == "kimi" and worker["mode"] == "write" and not worker["isolate"]:
            warnings.append(f"{name}: Kimi writes without asking; give it isolate: true")
        if (
            worker["provider"] in ("codex", "claude")
            and not worker["mcp"]
            and re.search(r"\bmcp\b", task_text(worker), re.IGNORECASE)
        ):
            warnings.append(f"{name} mentions MCP, but workers start without MCP servers; set mcp: true if it needs one")
        if worker["mode"] == "write" and not worker["isolate"] and dirty_checkout(worker["cwd"]):
            warnings.append(
                f"{name} writes in a checkout with uncommitted changes, so its diff will include them; "
                "use isolate: true or commit first"
            )
        for cited in cited_outside_paths(worker):
            warnings.append(
                f"worker {name} cites {cited}, outside its checkout; an isolated worker cannot read it: add it to attachments (or attach for explicitly named external files)"
            )
    return warnings


def default_run_dir() -> Path:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    return Path(tempfile.gettempdir()) / f"alethe-orchestrate-{stamp}-{suffix}"


def wait_for_workers(futures: Sequence[concurrent.futures.Future]) -> List[Dict[str, Any]]:
    pending = set(futures)
    outcomes = []
    while pending:
        done, pending = concurrent.futures.wait(
            pending, timeout=POLL_SECONDS, return_when=concurrent.futures.FIRST_COMPLETED
        )
        outcomes.extend(future.result() for future in done)
    return outcomes


def install_interruption_handlers() -> Dict[int, Any]:
    if threading.current_thread() is not threading.main_thread():
        return {}
    interrupted = False

    def interrupt(signum: int, frame: Any) -> None:
        nonlocal interrupted
        if interrupted:
            return
        interrupted = True
        raise KeyboardInterrupt

    names = ("SIGINT", "SIGBREAK") if os.name == "nt" else ("SIGINT", "SIGTERM", "SIGHUP")
    previous = {}
    for name in names:
        signum = getattr(signal, name)
        previous[signum] = signal.signal(signum, interrupt)
    return previous


def quota_state(worker: Dict[str, Any], usage: Dict[str, Any]) -> Tuple[bool, bool]:
    """(low, blocked) for the quota windows this worker draws on."""
    reading = usage["providers"].get(worker["provider"], {}).get("windows", {})
    windows = [reading[name] for name in worker_windows(worker) if name in reading]
    return any(window["low"] for window in windows), any(window["blocked"] for window in windows)


def failover_target(
    worker: Dict[str, Any], usage: Dict[str, Any], policy: Dict[str, Any], tried: Sequence[str],
    blocked: bool, limits: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[str]:
    """The next eligible provider, ordered by role or lead family, then headroom.

    A provider with fresh room wins. When the current one is out of quota, a provider whose quota is
    unknown (no reading or a stale one) is still better than stopping the work.
    """
    if (policy["providerSwitch"] != "automatic" or worker["provider"] == "custom" or worker.get("resume")
            or worker.get("claudeSkills")):
        return None
    available = available_builtin_providers()
    conserved = set(policy["conserveProviders"])
    monthly = set(usage.get("monthlyBlocked", []))
    order = [*(worker.get("roleProviders") or []), *policy["providerOrder"]]
    candidates = []
    for provider in dict.fromkeys(order):
        if (provider in tried or provider == worker["provider"] or provider not in available or provider in conserved
                or provider in monthly
                or (worker["mode"] == "read-only" and not PROVIDER_CAPABILITIES[provider]["readOnly"])
                or any(tool in (limits or {}).get(provider, {}) for tool in worker.get("requires") or [])):
            continue
        candidates.append(provider)
    lead = routing.lead_family(os.environ, policy, available)
    first_choice, last_resort = routing.spare_lead_choices(policy, lead, worker.get("roleProviders") or ())
    provider, _, headroom = routing.pick_provider(
        candidates, usage, first_choice, policy["providerOrder"], last_resort=last_resort
    )
    return provider if blocked or (headroom is not None and headroom > 0) else None


def moved_worker(
    worker: Dict[str, Any], target: str, reason: str, policy: Dict[str, Any], settings: Dict[str, Any],
) -> Dict[str, Any]:
    """The same unit on another provider, on the same tier; a provider-specific model pin cannot follow it."""
    moved = resolve_model_tier({**worker, "provider": target, "model": None, "effort": None}, policy, settings)
    note = f"moved from {worker['provider']} to {target}: {reason}"
    if worker.get("pinnedModel"):
        note += f"; its {worker['provider']} model pin was replaced by tier {worker['tier']}"
    moved["routingNote"] = note
    moved["failover"] = [*(worker.get("failover") or []), {"from": worker["provider"], "to": target, "reason": reason,
                                                          "at": now_iso()}]
    return moved


def apply_quota_failover(
    workers: Sequence[Dict[str, Any]], policy: Dict[str, Any], policy_path: Path, usage: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """With providerSwitch automatic, move units off a provider at quota.criticalThreshold before they start."""
    if policy["providerSwitch"] != "automatic":
        return list(workers)
    try:
        usage = usage or usage_payload(policy_path)
        settings = playbook_settings(policy_path)
    except (OSError, PlanError):
        return list(workers)
    limits = recent_provider_limits(policy_path)
    result = []
    for worker in workers:
        low, blocked = quota_state(worker, usage) if worker["provider"] in QUOTA_PROVIDERS else (False, False)
        monthly = worker["provider"] in usage.get("monthlyBlocked", [])
        blocked = blocked or monthly
        target = failover_target(worker, usage, policy, [], blocked, limits) if low or blocked else None
        if target:
            line = usage["stopAt"] if blocked else usage["criticalThreshold"]
            reason = (f"{worker['provider']} reached its monthly cap of ${usage['monthlyCaps'][worker['provider']]:g}"
                      if monthly else f"{worker['provider']} quota at or past {line:g}%")
            worker = moved_worker(worker, target, reason, policy, settings)
        result.append(worker)
    return result


def refuse_low_quota(workers: Sequence[Dict[str, Any]], policy_path: Path) -> None:
    refusal = quota_refusal(workers, policy_path)
    if refusal is not None:
        raise QuotaRefusal(refusal)


def detach_run(
    plan_path: Path, run_dir: Optional[Path], policy_path: Path, strategy: Optional[str], allow_low_quota: bool = False,
    allow_strong: bool = False, raw_plan: Optional[Dict[str, Any]] = None,
    reuse_worktrees: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if os.environ.get(WORKER_ENV_FLAG):
        raise PlanError("this process is an orchestration worker, and workers cannot start orchestrations")
    orchestration = run_dir.parent if run_dir and (run_dir.parent / ORCHESTRATION_FILE).is_file() else None
    refresh_usage(policy_path)
    plan = validate_plan(read_json(plan_path) if raw_plan is None else raw_plan, plan_path.resolve(),
                         load_policy(policy_path), strategy, policy_path, orchestration, allow_strong=allow_strong)
    refresh_wave_codex(plan, policy_path)
    plan["workers"] = apply_quota_failover(plan["workers"], plan["policy"], policy_path)
    if not allow_low_quota:
        refuse_low_quota(plan["workers"], policy_path)
    target = (run_dir or default_run_dir()).expanduser().resolve()
    if target.exists() and any(target.iterdir()):
        raise PlanError(f"run directory is not empty: {target}")
    target.mkdir(parents=True, exist_ok=True)
    args = [
        sys.executable, str(Path(__file__).resolve()), "run", str(plan_path.resolve()),
        "--run-dir", str(target), "--policy", str(policy_path), "--_background",
    ]
    if strategy is not None:
        args += ["--strategy", strategy]
    if allow_low_quota:
        args.append("--allow-low-quota")
    if allow_strong:
        args.append("--allow-strong")
    if raw_plan is not None:
        request = target / FIX_REQUEST_FILE
        atomic_write_json(request, {"plan": raw_plan, "reuseWorktrees": dict(reuse_worktrees or {})})
        args += ["--_fix-request", str(request)]
    options: Dict[str, Any] = {"shell": False}
    if os.name == "nt":
        options["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        )
    else:
        options["start_new_session"] = True
    with (target / RUNNER_STDOUT_FILE).open("wb") as stdout, (target / RUNNER_STDERR_FILE).open("wb") as stderr:
        process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, **options)
    try:
        atomic_write_json(target / "plan.json", plan_payload(plan, plan_path.resolve(), policy_path, dry_run=False))
        atomic_write_json(target / "state.json", {
            "version": STATE_VERSION, "status": "running", "runnerPid": process.pid,
            "runDir": str(target), "startedAt": now_iso(),
            "workers": {worker["id"]: {
                "id": worker["id"], "provider": worker["provider"], "status": "queued",
            } for worker in plan["workers"]},
        })
        if not is_temp_run_dir(target):
            set_current(target.parent if (target.parent / ORCHESTRATION_FILE).is_file() else target)
        process.stdin.write(b"1")
        process.stdin.close()
    except BaseException:
        process.kill()
        process.wait()
        raise
    return {"status": "started", "runDir": str(target), "pid": process.pid}


def wait_payload(folder: Optional[Path], timeout: int) -> Dict[str, Any]:
    if timeout < 0:
        raise PlanError("--timeout must be at least 0 seconds")
    paths = [folder] if folder is not None else []
    deadline = time.monotonic() + timeout
    window_deadline = min(deadline, time.monotonic() + MAX_WAIT_SECONDS)
    while True:
        report = build_report(*report_target(paths))
        done = all(run["status"] != "running" for run in report["runs"])
        current = time.monotonic()
        remaining = deadline - current
        if done or remaining <= 0:
            return {**report, "done": done}
        if current >= window_deadline:
            window_deadline = min(deadline, current + MAX_WAIT_SECONDS)
        time.sleep(min(POLL_SECONDS, window_deadline - current))


def run_batch(
    plan_path: Path,
    requested_run_dir: Optional[Path],
    policy_path: Path,
    strategy_override: Optional[str],
    background: bool = False,
    allow_low_quota: bool = False,
    allow_strong: bool = False,
    brief: bool = False,
    raw_plan: Optional[Dict[str, Any]] = None,
    reuse_worktrees: Optional[Mapping[str, Any]] = None,
    nested: Optional[NestedRun] = None,
) -> int:
    if os.environ.get(WORKER_ENV_FLAG):
        raise PlanError("this process is an orchestration worker, and workers cannot start orchestrations")
    orchestration = (
        None if nested is not None else
        requested_run_dir.parent if requested_run_dir and (requested_run_dir.parent / ORCHESTRATION_FILE).is_file() else None
    )
    refresh_usage(policy_path)
    if nested is not None and raw_plan is not None and "requestedStrategy" in raw_plan and "policy" in raw_plan:
        plan = copy.deepcopy(raw_plan)
    else:
        plan_data = raw_plan if raw_plan is not None else read_json(plan_path)
        plan = validate_plan(plan_data, plan_path.resolve(), load_policy(policy_path),
                             strategy_override, policy_path, orchestration, allow_strong=allow_strong)
    refresh_wave_codex(plan, policy_path)
    plan["workers"] = apply_quota_failover(plan["workers"], plan["policy"], policy_path)
    if reuse_worktrees:
        plan["workers"] = [
            {**worker, **(reuse_worktrees[worker["id"]] if isinstance(reuse_worktrees[worker["id"]], dict)
                         else {"reuseWorktree": reuse_worktrees[worker["id"]]})}
            if worker["id"] in reuse_worktrees
            else worker
            for worker in plan["workers"]
        ]
    if plan.get("phase") == "fix":
        plan["workers"] = [
            {**worker, "requireAcceptance": True} if worker["mode"] == "write" else worker
            for worker in plan["workers"]
        ]
    if not (allow_low_quota or background):
        refuse_low_quota(plan["workers"], policy_path)
    started = dt.datetime.now(dt.timezone.utc)
    try:
        save_usage(policy_path, codex_quota())
        quota_before = saved_usage(policy_path)
    except (OSError, PlanError):
        quota_before = {}
    if nested is not None:
        expected_dir = (nested.parent_run_dir / "workers" / nested.parent_worker_id / "children").expanduser().resolve()
        run_dir = (requested_run_dir or expected_dir).expanduser().resolve()
        if run_dir != expected_dir:
            raise PlanError(f"nested run_dir must be {expected_dir}, got {run_dir}")
    else:
        run_dir = (requested_run_dir or default_run_dir()).expanduser().resolve()
    allowed = ({RUNNER_STDOUT_FILE, RUNNER_STDERR_FILE, FIX_REQUEST_FILE, "state.json", "plan.json"}
               if background else set())
    if run_dir.exists() and any(path.name not in allowed for path in run_dir.iterdir()):
        raise PlanError(f"run directory is not empty: {run_dir}")
    outer = None
    if nested is None and requested_run_dir is not None:
        limits = load_orchestration_budget(run_dir.parent)
        if limits:
            used = orchestration_usage(run_dir.parent, exclude=run_dir)
            refusal = orchestration_refusal(limits, used)
            if refusal:
                raise PlanError(f"{refusal}; raise it with budget {run_dir.parent}")
            outer = {
                "path": str(run_dir.parent / ORCHESTRATION_BUDGET_FILE),
                "limits": limits,
                "used": used,
            }
    run_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        run_dir / "plan.json", plan_payload(plan, plan_path.resolve(), policy_path, dry_run=False)
    )
    if plan.get("allowConserved"):
        folder = orchestration or run_dir
        add_note(folder, "Wave allows conserved providers: " + ", ".join(plan["allowConserved"]), "change",
                 {"allowConserved": plan["allowConserved"]})
    if nested is None and requested_run_dir is not None and not is_temp_run_dir(run_dir):
        try:
            set_current(run_dir.parent if (run_dir.parent / ORCHESTRATION_FILE).is_file() else run_dir)
        except OSError:
            pass
    suffix = run_dir.name[-8:]
    run_id = suffix if re.fullmatch(r"[0-9a-f]{8}", suffix) else uuid.uuid4().hex[:8]
    initial_workers = {
        worker["id"]: {
            "id": worker["id"],
            "provider": worker["provider"],
            "status": "queued",
            "cwd": worker["cwd"],
            "originCwd": worker["cwd"],
            "worktree": None,
        }
        for worker in plan["workers"]
    }
    state = BatchState(
        run_dir / "state.json",
        {
            "version": STATE_VERSION,
            "runId": run_id,
            "runnerPid": os.getpid(),
            "status": "running",
            "strategy": plan["strategy"],
            "requestedStrategy": plan["requestedStrategy"],
            "maxConcurrent": plan["maxConcurrent"],
            "policyPath": str(policy_path),
            "allowLowQuota": allow_low_quota,
            "planPath": str(plan_path.resolve()),
            "runDir": str(run_dir),
            "startedAt": now_iso(),
            "finishedAt": None,
            "budget": plan["budget"],
            "orchestrationBudget": outer,
            "parentStopFile": str(nested.stop_file) if nested is not None else None,
            "workers": initial_workers,
        },
    )
    help_cache: Dict[str, str] = {}
    help_lock = threading.Lock()
    registry = ProcessRegistry()
    checkouts = CheckoutRegistry()
    parents: List[BudgetTracker] = []
    parent_prefix = ""
    if nested is not None:
        parents.append(nested.parent_tracker)
        if nested.unit_tracker is not None:
            parents.append(nested.unit_tracker)
        parent_prefix = f"{nested.parent_worker_id}/"
    tracker = BudgetTracker(
        plan["budget"], outer, plan["maxConcurrent"], len(plan["workers"]), state,
        parents=parents, parent_prefix=parent_prefix,
    )
    state.update_budget(tracker.usage())
    # Signal handlers can only be installed from the main thread; a nested sub-wave runs inside a worker thread.
    previous_signals = install_interruption_handlers() if nested is None else {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=plan["maxConcurrent"])
    futures: List[concurrent.futures.Future] = []
    try:
        futures = [
            executor.submit(
                run_worker_with_failover,
                worker,
                run_id,
                run_dir,
                state,
                help_cache,
                help_lock,
                registry,
                tracker,
                checkouts,
            )
            for worker in plan["workers"]
        ]
        outcomes = wait_for_workers(futures)
    except KeyboardInterrupt:
        try:
            atomic_write_text(run_dir / STOP_FILE, now_iso() + "\n")
        finally:
            registry.stop_all()
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        state.finish("interrupted", {"budgetUsage": tracker.usage()})
        if nested is None:
            print(json.dumps({"status": "interrupted", "runDir": str(run_dir)}))
        return 130
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
        for signum, previous in previous_signals.items():
            signal.signal(signum, previous)

    succeeded = sum(outcome["status"] == "succeeded" for outcome in outcomes)
    partial_ok = sum(outcome["status"] in ("succeeded", "unverified", "partial") for outcome in outcomes)
    status = "done" if succeeded == len(outcomes) else "partial" if partial_ok else "failed"
    if any(outcome["failureKind"] == "stopped" for outcome in outcomes):
        status = "stopped"
    try:
        save_quota_samples(policy_path, quota_samples(plan["workers"], outcomes, quota_before, saved_usage(policy_path), started))
    except (OSError, PlanError):
        pass
    budget_usage = tracker.usage()
    state.finish(status, {"budgetUsage": budget_usage})
    if nested is not None:
        pass  # the sub-wave payload stays in <children>/state.json; the parent runner's output stays clean
    elif brief:
        print(render_brief(build_report([run_dir], orchestration)), end="")
    else:
        print(
            json.dumps(
                {
                    "status": status,
                    "runDir": str(run_dir),
                    "budget": plan["budget"],
                    "budgetUsage": budget_usage,
                    "workers": outcomes,
                },
                ensure_ascii=False,
            )
        )
    if all(outcome["status"] == "skipped" for outcome in outcomes) and any(
        outcome["failureKind"] == "quota_low" for outcome in outcomes
    ):
        return QUOTA_REFUSAL_EXIT
    return 0 if status == "done" else 1


def read_fix_notes(raw: str) -> str:
    value = require_string(raw, "--notes")
    if value.startswith("@"):
        target = Path(require_string(value[1:], "--notes file")).expanduser()
        try:
            text = target.read_text(encoding="utf-8")
        except OSError as error:
            raise PlanError(f"cannot read notes file {target}: {error}") from error
        return require_string(text, f"--notes file {target}")
    return value


def next_fix_id(worker_id: str, runs: Sequence[Path], folder: Optional[Path]) -> str:
    existing = set()
    scan_runs = list(runs)
    if folder is not None and (folder / ORCHESTRATION_FILE).is_file():
        scan_runs.extend(wave_dirs(folder))
    for run_dir in scan_runs:
        state = read_optional_json(run_dir / "state.json")
        if isinstance(state, dict) and isinstance(state.get("workers"), dict):
            existing.update(state["workers"].keys())
    index = 1
    while f"{worker_id}-fix{index}" in existing:
        index += 1
    fix_id = f"{worker_id}-fix{index}"
    if not ID_PATTERN.fullmatch(fix_id):
        raise PlanError(f"generated fix worker id {fix_id!r} is too long or invalid")
    return fix_id


def newest_run_with(worker_id: str, runs: Sequence[Path]) -> Optional[Tuple[Path, Dict[str, Any]]]:
    found = []
    for run_dir in runs:
        state = read_optional_json(run_dir / "state.json")
        if isinstance(state, dict) and worker_id in (state.get("workers") or {}):
            found.append((str(state.get("startedAt") or ""), str(run_dir), run_dir, state))
    if not found:
        return None
    newest = max(found, key=lambda item: item[:2])
    return newest[2], newest[3]


def find_fix_run(worker_id: str, requested: Optional[Path]) -> Tuple[Path, Dict[str, Any]]:
    """The run holding a worker: --run, else the current orchestration, then every orchestration."""
    looked: List[str] = []

    def places() -> Any:
        if requested is not None:
            looked.append(str(requested.expanduser().resolve()))
            yield find_run_dirs([requested])
            return
        current = current_folder()
        if current is not None:
            looked.append(str(current))
            yield wave_dirs(current)
        home = orchestrations_home()
        looked.append(str(home))
        folders = [child for child in home.iterdir() if child.is_dir()] if home.is_dir() else []
        yield [run_dir for child in folders for run_dir in wave_dirs(child)]
        if current is None:
            looked.append(f"the latest temporary run in {tempfile.gettempdir()}")
            try:
                latest = find_run_dirs([])
            except PlanError:
                latest = []
            yield latest

    for runs in places():
        match = newest_run_with(worker_id, runs)
        if match:
            return match
    raise PlanError(f"worker {worker_id!r} not found; looked in: {', '.join(looked)}")


def integration_tree(worktree: Path) -> str:
    """Record the pre-fix tree, including untracked files, without changing its index."""
    with tempfile.TemporaryDirectory(prefix="alethe-fix-tree-") as scratch:
        index = Path(scratch) / "index"
        for options in (["read-tree", "HEAD"], ["add", "-A", "--", "."], ["write-tree"]):
            result = internal_git(worktree, options, None, GIT_TIMEOUT_SECONDS, index_file=index)
            if result.returncode:
                raise PlanError(result.stderr.decode("utf-8", errors="replace").strip())
        return result.stdout.decode().strip()


def integrate_worker_command(args: argparse.Namespace) -> int:
    run_dir, state = find_fix_run(args.worker_id, args.run)
    worker_dir = run_dir / "workers" / args.worker_id
    outcome = read_optional_json(worker_dir / "outcome.json") or {}
    recorded = state["workers"][args.worker_id]
    worktree_raw = outcome.get("worktree") or recorded.get("worktree")
    if not isinstance(worktree_raw, str) or not Path(worktree_raw).is_dir():
        raise PlanError(f"worktree for worker {args.worker_id} does not exist: {worktree_raw or 'none'}")
    worktree = Path(worktree_raw).resolve()
    target = Path(run_git(Path.cwd(), ["rev-parse", "--show-toplevel"]).decode().strip()).resolve()
    if target == worktree:
        raise PlanError("integrate must be invoked from a different checkout than the worker's worktree")
    source_common = run_git(worktree, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    target_common = run_git(target, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).strip()
    if source_common != target_common:
        raise PlanError("worker worktree and invoking checkout must belong to the same repository")
    base = outcome.get("baseCommit") or recorded.get("baseCommit") or "HEAD"
    parent = outcome.get("integrationParent") or recorded.get("integrationParent")
    if isinstance(parent, dict) and outcome.get("integrationBase"):
        mark = read_optional_json(Path(parent["runDir"]) / "workers" / parent["workerId"] / "mark.json") or {}
        if mark.get("mark") == "used":
            base = outcome["integrationBase"]
    plan = read_optional_json(run_dir / "plan.json") or {}
    planned = next((entry for entry in plan.get("workers", []) if entry.get("id") == args.worker_id), {})
    guard = outcome.get("pathGuard") or planned.get("pathGuard") or recorded.get("pathGuard")
    scope = {key: value for key, value in {**recorded, **planned}.items() if value is not None}
    if guard is None and "allowedPaths" not in scope and "forbiddenPaths" not in scope and isinstance(state.get("planPath"), str):
        original = read_optional_json(Path(state["planPath"])) or {}
        entry = next((entry for entry in original.get("workers", []) if entry.get("id") == args.worker_id), {})
        scope = entry
    if guard is None:
        guard = validate_path_guard(scope, args.worker_id, "write", True)
    allowed = guard.get("allowed") if guard else None
    frozen_paths = set()
    if guard and guard.get("frozen"):
        frozen_base = outcome.get("baseCommit") or recorded.get("baseCommit") or base
        frozen_paths = {path.decode("utf-8", errors="surrogateescape") for path in
                        run_git(worktree, ["ls-tree", "-r", "--name-only", "-z", frozen_base]).split(b"\0") if path}
    tracked = run_git(worktree, ["diff", "--name-only", "--no-renames", "-z", base, "--"])
    untracked = run_git(worktree, ["ls-files", "--others", "--exclude-standard", "-z"])
    paths = sorted({path.decode("utf-8", errors="surrogateescape") for path in (tracked + untracked).split(b"\0") if path})
    paths = [path for path in paths if not is_attachment_path(path)
             and not JUNK_NAME.search(path)
             and not (guard and matches_any(path, guard.get("forbidden", [])))
             and not (guard and path in frozen_paths and matches_any(path, guard.get("frozen", [])))
             and (allowed is None or matches_any(path, allowed))]
    # A private index captures untracked files without staging anything in the worker checkout.
    with tempfile.TemporaryDirectory(prefix="alethe-integrate-") as scratch:
        index = Path(scratch) / "index"

        def index_git(options: Sequence[str]) -> bytes:
            result = internal_git(worktree, options, None, GIT_TIMEOUT_SECONDS, index_file=index)
            if result.returncode:
                raise PlanError(result.stderr.decode("utf-8", errors="replace").strip())
            return result.stdout

        index_git(["read-tree", base])
        if paths:
            index_git(["add", "-A", "--", *paths])
        patch = index_git(["diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base, "--"])
    (worker_dir / "diff.patch").write_bytes(patch)
    if patch.strip():
        options = ["apply", "--3way"]
        if args.check:
            options.append("--check")
        result = internal_git(target, options, patch, GIT_TIMEOUT_SECONDS)
        if args.check and result.returncode == 0:
            # --check alone can accept a three-way merge with conflicts. Merge into a
            # copy of the invoking index too, without writing its index or working files.
            with tempfile.TemporaryDirectory(prefix="alethe-integrate-check-") as scratch:
                real_index = Path(run_git(target, ["rev-parse", "--git-path", "index"]).decode().strip())
                if not real_index.is_absolute():
                    real_index = target / real_index
                check_index = Path(scratch) / "index"
                shutil.copy2(real_index, check_index)
                result = internal_git(target, ["apply", "--cached", "--3way"], patch,
                                      GIT_TIMEOUT_SECONDS, index_file=check_index)
        if result.returncode:
            conflicts = run_git(target, ["diff", "--name-only", "--diff-filter=U", "-z"])
            for path in conflicts.split(b"\0"):
                if path:
                    print("Conflict: " + path.decode("utf-8", errors="replace"), file=sys.stderr)
            print(result.stderr.decode("utf-8", errors="replace").strip(), file=sys.stderr)
            return 1
    if not args.check and not args.no_mark:
        mark_payload(run_dir, args.worker_id, "used", "integrate applied the worker patch")
    print(f"{args.worker_id}: " + ("patch applies" if args.check else "integrated"))
    return 0


def inherited_acceptance(record: Mapping[str, Any], worktree: str) -> Optional[Dict[str, Any]]:
    """A plan's acceptance block, rebuilt from a recorded acceptance result when that is all there is."""
    value = record.get("acceptance")
    if not isinstance(value, dict):
        return None
    command = value.get("command")
    if not isinstance(command, list):
        return copy.deepcopy(value)
    if not command:
        return None
    rebuilt: Dict[str, Any] = {"command": command[0], "args": command[1:]}
    if value.get("lock"):
        rebuilt["lock"] = value["lock"]
    if isinstance(value.get("cwd"), str):
        try:
            relative = Path(value["cwd"]).resolve().relative_to(Path(worktree).resolve()).as_posix()
        except ValueError:
            relative = "."
        if relative != ".":
            rebuilt["cwd"] = relative
    return rebuilt


def fix_worker_command(args: argparse.Namespace, policy_path: Path) -> int:
    notes = read_fix_notes(args.notes)
    target_run_dir, state = find_fix_run(args.worker_id, args.run)
    orch = target_run_dir.parent if (target_run_dir.parent / ORCHESTRATION_FILE).is_file() else None

    worker_dir = target_run_dir / "workers" / args.worker_id
    outcome = read_optional_json(worker_dir / "outcome.json")
    outcome = outcome if isinstance(outcome, dict) else {}
    plan_report = read_optional_json(target_run_dir / "plan.json")
    plan_report = plan_report if isinstance(plan_report, dict) else {}
    planned_worker = next(
        (entry for entry in plan_report.get("workers", [])
         if isinstance(entry, dict) and entry.get("id") == args.worker_id),
        {},
    )
    orig_plan_path = Path(state["planPath"]) if isinstance(state.get("planPath"), str) else None
    orig_plan = read_optional_json(orig_plan_path) if orig_plan_path and orig_plan_path.is_file() else None
    orig_worker = next(
        (entry for entry in (orig_plan.get("workers", []) if isinstance(orig_plan, dict) else [])
         if isinstance(entry, dict) and entry.get("id") == args.worker_id),
        {},
    )
    state_worker = state["workers"][args.worker_id]
    mode = orig_worker.get("mode") or planned_worker.get("mode")
    # Only isolated writers get a worktree, which settles it when no plan records the unit any more.
    unplanned_writer = mode is None and bool(outcome.get("worktree") or state_worker.get("worktree"))
    if unplanned_writer:
        mode = "write"
    if mode != "write":
        raise PlanError(f"worker {args.worker_id} is mode {mode or 'unknown'}; fix requires mode: write and isolate: true")
    isolate = planned_worker.get("isolate") if "isolate" in planned_worker else orig_worker.get("isolate", False)
    if not (isolate or unplanned_writer):
        raise PlanError(f"worker {args.worker_id} is not isolated; fix requires isolate: true")
    worktree_str = outcome.get("worktree") or state_worker.get("worktree")
    if not isinstance(worktree_str, str) or not worktree_str or not Path(worktree_str).is_dir():
        raise PlanError(f"worktree for worker {args.worker_id} does not exist: {worktree_str or 'none'}")

    orig_provider = (
        outcome.get("provider")
        or state_worker.get("provider")
        or planned_worker.get("provider")
        or orig_worker.get("provider")
    )
    if args.provider:
        provider = normalized_provider(args.provider)
    else:
        provider = normalized_provider(orig_provider)
        policy = load_policy(policy_path)
        lead = routing.lead_family(os.environ, policy, available_builtin_providers())
        if policy.get("spareLead") and lead and provider == lead:
            provider = "auto"

    prompt_path = worker_dir / "prompt.txt"
    if prompt_path.is_file():
        raw_task = prompt_path.read_text(encoding="utf-8", errors="replace").split("\n\nRuntime contract:", 1)[0].strip()
    elif orig_worker.get("task"):
        raw_task = str(orig_worker["task"]).strip()
    elif orig_worker.get("taskFile") and orig_plan_path:
        task_path = Path(orig_worker["taskFile"])
        if not task_path.is_absolute():
            task_path = orig_plan_path.parent / task_path
        raw_task = task_path.read_text(encoding="utf-8").strip()
    else:
        raise PlanError(f"cannot find original task for worker {args.worker_id}")
    fix_task = handoff.review_fix_brief(raw_task, notes)

    cwd = outcome.get("originCwd") or state_worker.get("originCwd")
    if not cwd and orig_worker.get("cwd"):
        raw_cwd = Path(orig_worker["cwd"]).expanduser()
        if not raw_cwd.is_absolute() and orig_plan_path:
            raw_cwd = (orig_plan_path.parent / raw_cwd).resolve()
        cwd = str(raw_cwd)
    if not cwd:
        raise PlanError(f"cannot find original cwd for worker {args.worker_id}")

    fix_id = next_fix_id(args.worker_id, [target_run_dir], orch)
    worker_entry: Dict[str, Any] = {
        "id": fix_id,
        "provider": provider,
        "mode": "write",
        "isolate": True,
        "cwd": cwd,
        "task": fix_task,
    }
    for field in (
        "allowedPaths",
        "forbiddenPaths",
        "attachments",
        "attach",
        "acceptance",
        "tier",
        "requires",
        "allowCommands",
        "timeoutSeconds",
        "idleTimeoutSeconds",
        "acceptanceRetries",
        "mcp",
        "role",
    ):
        value = orig_worker.get(field) if field in orig_worker else planned_worker.get(field)
        if value is not None:
            worker_entry[field] = copy.deepcopy(value)
    records = (orig_worker, planned_worker, state_worker, outcome)
    for field in ("acceptance", "acceptanceRetries", "allowedPaths", "forbiddenPaths"):
        for record in records:
            value = inherited_acceptance(record, worktree_str) if field == "acceptance" else record.get(field)
            if value is not None:
                worker_entry[field] = copy.deepcopy(value)
                break
    if args.allow_path:
        if "allowedPaths" in worker_entry:
            worker_entry["allowedPaths"] = list(dict.fromkeys([*worker_entry["allowedPaths"], *args.allow_path]))
        else:
            print("note: this unit has no allowedPaths, so --allow-path has nothing to widen", file=sys.stderr)
    if provider == orig_provider and provider != "auto":
        if worker_entry.get("tier") in (None, "standard"):
            for field in ("model", "effort"):
                value = orig_worker.get(field) if field in orig_worker else planned_worker.get(field)
                if value is not None:
                    worker_entry[field] = value
        if provider == "custom":
            for field in ("command", "args", "promptTransport", "outputFormat", "allowUnsafe"):
                if field in orig_worker:
                    worker_entry[field] = copy.deepcopy(orig_worker[field])

    fix_plan = {
        "version": PLAN_VERSION,
        "strategy": "quality",
        "phase": "fix",
        "workers": [worker_entry],
    }
    requested_run_dir = next_wave_dir(orch, "fix") if orch is not None else default_run_dir().resolve()
    plan_ref = orig_plan_path if orig_plan_path and orig_plan_path.is_file() else (target_run_dir / "plan.json")
    reuse = {"reuseWorktree": worktree_str,
             "baseCommit": outcome.get("baseCommit") or state_worker.get("baseCommit")
                           or run_git(Path(worktree_str), ["rev-parse", "HEAD"]).decode().strip(),
             "integrationBase": integration_tree(Path(worktree_str)),
             "integrationParent": {"runDir": str(target_run_dir), "workerId": args.worker_id}}
    guard = next((record["pathGuard"] for record in (outcome, state_worker, planned_worker)
                  if isinstance(record.get("pathGuard"), dict)), None)
    if guard is not None:
        reuse["pathGuard"] = copy.deepcopy(guard)
        if "allowedPaths" in worker_entry:
            reuse["pathGuard"]["allowed"] = copy.deepcopy(worker_entry["allowedPaths"])
    if args.detach:
        started = detach_run(plan_ref, requested_run_dir, policy_path, None,
                             raw_plan=fix_plan, reuse_worktrees={fix_id: reuse})
        started["wait"] = command_line(
            [sys.executable, str(Path(__file__).resolve()), "wait", started["runDir"], "--brief"])
        print(json.dumps(started))
        return 0
    code = run_batch(
        plan_ref,
        requested_run_dir,
        policy_path,
        None,
        brief=True,
        raw_plan=fix_plan,
        reuse_worktrees={fix_id: reuse},
    )
    result = read_optional_json(requested_run_dir / "workers" / fix_id / "outcome.json")
    if isinstance(result, dict) and result.get("status") == "unverified":
        print(f"unverified: acceptance did not run for {fix_id}")
        return 2
    return code


def flag_value(args: Sequence[str], flag: str) -> Optional[str]:
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1 :]
    return None


def plan_payload(
    plan: Dict[str, Any], plan_path: Path, policy_path: Path, dry_run: bool = True
) -> Dict[str, Any]:
    if plan["requestedStrategy"] == "auto":
        strategy_reason = f"auto inferred: {infer_strategy(plan['workers'])[1]}"
    else:
        strategy_reason = "requested explicitly"
    wall_limit = plan["budget"].get("maxWallSeconds")
    workers = []
    for worker in plan["workers"]:
        effective_timeout = worker["timeoutSeconds"]
        if wall_limit is not None:
            effective_timeout = min(effective_timeout, wall_limit)
        custom_args = worker.get("args", []) if worker["provider"] == "custom" else []
        workers.append(
            {
                "id": worker["id"],
                "why": worker["why"],
                "requestedProvider": worker["requestedProvider"],
                "provider": worker["provider"],
                "command": Path(worker["command"]).stem if worker["provider"] == "custom" else None,
                "switched": worker["provider"] != worker["requestedProvider"],
                "routingNote": worker["routingNote"],
                "tierNote": worker.get("tierNote"),
                "tier": worker["tier"],
                "model": worker["model"] or flag_value(custom_args, "--model"),
                "effort": worker["effort"] or flag_value(custom_args, "--effort"),
                "modelNote": worker["modelNote"],
                "mode": worker["mode"],
                "isolate": worker["isolate"],
                "acceptance": worker.get("acceptance"),
                "acceptanceRetries": worker.get("acceptanceRetries"),
                "allowedPaths": (worker.get("pathGuard") or {}).get("allowed"),
                "forbiddenPaths": (worker.get("pathGuard") or {}).get("forbidden"),
                "pathGuard": worker.get("pathGuard"),
                "seedPaths": worker["seedPaths"],
                "worktreeSetup": [
                    {
                        "command": step["command"],
                        "args": step["args"],
                        "timeoutSeconds": step["timeoutSeconds"],
                        "trusted": worker.get("worktreeSetupTrusted", False),
                    }
                    for step in worker.get("worktreeRecipeSetup", [])
                ],
                "attachments": worker.get("attachments", []),
                "attach": worker.get("attach", []),
                "timeoutSeconds": worker["timeoutSeconds"],
                "effectiveTimeoutSeconds": effective_timeout,
                "promptChars": len(worker["task"]),
                "estimatedPromptTokens": worker["estimatedPromptTokens"],
                "subagents": "blocked by the CLI"
                if worker["provider"] in ("codex", "claude")
                else "refused by the worker contract",
                "mcp": worker["mcp"] if worker["provider"] in ("codex", "claude") else None,
                "claudeSkills": worker["claudeSkills"] if worker["provider"] == "claude" else None,
                "idleTimeoutSeconds": worker["idleTimeoutSeconds"],
                "requires": worker.get("requires") or [],
                "auditOf": worker.get("auditOf"),
                "telemetry": {
                    "tokenUsage": PROVIDER_CAPABILITIES.get(worker["provider"], {}).get(
                        "tokenUsage", False
                    )
                },
            }
        )
    advisory = preview_usage_cost(workers, policy_path)
    known_models = models_payload(policy_path)["providers"]
    model_warnings = []
    for worker in workers:
        provider = worker["provider"]
        if worker.get("model") and provider in known_models and worker["model"] not in {
                entry["model"] for entry in known_models[provider]["models"]}:
            model_warnings.append(f"{worker['id']}: {provider} model {worker['model']} is not in the known `models` list")
    workers = [{**worker, **estimate} for worker, estimate in zip(workers, advisory["workers"])]
    try:
        refusal = quota_refusal(plan["workers"], policy_path)
    except (OSError, PlanError):
        refusal = None
    return {
        "dryRun": dry_run,
        "allowConserved": plan.get("allowConserved", []),
        "skillVersion": skill_version(),
        "planPath": str(plan_path),
        "policyPath": str(policy_path),
        "title": plan["title"],
        "why": plan["why"],
        "playbook": plan["playbook"],
        "phase": plan["phase"],
        "strategy": plan["strategy"],
        "requestedStrategy": plan["requestedStrategy"],
        "strategyReason": strategy_reason,
        "maxConcurrent": plan["maxConcurrent"],
        "budget": plan["budget"],
        "workers": workers,
        "totals": {
            "workers": len(workers),
            "estimatedPromptTokens": sum(worker["estimatedPromptTokens"] for worker in workers),
            "listPriceEstimateUsd": advisory["total"],
        },
        "estimates": (
            "prompt-only chars/4 heuristic; provider-side context such as repository reads "
            "and tool calls is additional and cannot be estimated"
        ),
        "listPriceEstimate": {"label": advisory["label"], "asOf": advisory["asOf"]},
        "quotaForecast": advisory["quotaForecast"],
        "quotaRefusal": refusal,
        "warnings": plan_warnings(plan, advisory_usage(policy_path)) + advisory["warnings"] + model_warnings,
    }


def render_plan_view(preview: Dict[str, Any], usage: Dict[str, Any], master: Optional[str]) -> str:
    """Render a resolved dry-run preview and provider quota as Markdown."""
    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")

    lines = [
        f"**Playbook:** {cell(preview.get('playbook') or 'none')} · **Strategy:** {cell(preview['strategy'])}",
        "",
        "| Unit | AI | Model | Effort | Why |",
        "| --- | --- | --- | --- | --- |",
    ]
    for worker in preview["workers"]:
        why = " — ".join(worker[key] for key in ("why", "routingNote", "tierNote") if worker.get(key))
        provider = worker["provider"]
        values = (worker["id"], PASSIVE_PROVIDER_LABELS.get(provider, provider),
                  worker.get("model") or "default", worker.get("effort") or "default", why)
        lines.append("| " + " | ".join(cell(value) for value in values) + " |")
    lines += ["", "**Quota:**"]
    for provider, reading in usage["providers"].items():
        parts = []
        known = []
        for name, window in reading.get("windows", {}).items():
            used = window.get("usedPercent")
            parts.append(f"{name} {used:g}%" if used is not None else f"{name} unknown")
            if used is not None:
                known.append(window)
        detail = " · ".join(parts) if parts else "unknown"
        if known:
            fullest = max(known, key=lambda window: window["usedPercent"])
            reset = timestamp(fullest.get("resetsAt"))
            if reset is not None:
                detail += " (resets " + reset.astimezone().strftime("%a %H:%M") + ")"
        lines.append(PASSIVE_PROVIDER_LABELS.get(provider, provider) + " " + detail)
    if preview.get("quotaRefusal"):
        lines += ["", f"**Run would be refused:** {cell(preview['quotaRefusal'])}"]
    for warning in preview.get("warnings", []):
        lines.append(f"Warning: {cell(warning)}")
    if master is not None:
        lines += ["", f"**Master keeps:** {master}"]
    return "\n".join(lines) + "\n"


def find_run_dirs(paths: Sequence[Path]) -> List[Path]:
    if not paths:
        runs = [
            candidate
            for candidate in Path(tempfile.gettempdir()).glob("alethe-orchestrate-*")
            if (candidate / "state.json").is_file()
        ]
        if not runs:
            raise PlanError("no runs found; pass the run directory that run printed")
        return [max(runs, key=lambda candidate: (candidate / "state.json").stat().st_mtime)]
    found: List[Path] = []
    for raw in paths:
        path = raw.expanduser().resolve()
        if (path / "state.json").is_file():
            candidates = [path]
        elif path.is_dir():
            candidates = sorted(child for child in path.iterdir() if (child / "state.json").is_file())
        else:
            raise PlanError(f"not a run directory: {path}")
        if not candidates:
            raise PlanError(f"no runs found in {path}")
        for candidate in candidates:
            if candidate not in found:
                found.append(candidate)
    return found


def number(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    return None


def cached_tokens(usage: Any) -> Optional[int]:
    if not isinstance(usage, dict):
        return None
    for key in ("cacheReadTokens", "cache_read_input_tokens", "cached_input_tokens"):
        value = number(usage.get(key))
        if value is not None:
            return int(value)
    return None


def file_bytes(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def diff_stats(path: Path) -> Optional[Dict[str, int]]:
    if not path.is_file():
        return None
    files = insertions = deletions = 0
    in_hunk = False
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if line.startswith("diff --git "):
                files += 1
                in_hunk = False
            elif line.startswith("@@"):
                in_hunk = True
            elif in_hunk and line.startswith("+"):
                insertions += 1
            elif in_hunk and line.startswith("-"):
                deletions += 1
    return {"files": files, "insertions": insertions, "deletions": deletions}


def result_summary(path: Path, limit: int = 200) -> Optional[str]:
    if not path.is_file():
        return None
    first = None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = re.sub(r"^(?:[-*+>]|\d+[.)])\s+", "", raw.strip()).replace("**", "").strip()
        if not line or line.startswith(("#", "|", "```")) or set(line) <= set("-*_=| ") or HANDOFF_LINE.match(line):
            continue
        first = first or line
        if len(line.split()) >= 3 or re.search(r"[.!?]$", line):
            first = line
            break
    if first is None:
        return None
    return first if len(first) <= limit else first[: limit - 3].rstrip() + "..."


def last_line(path: Path, limit: int = 200) -> Optional[str]:
    size = file_bytes(path)
    if not size:
        return None
    with path.open("rb") as handle:
        handle.seek(max(0, size - 4096))
        tail = handle.read().decode("utf-8", errors="replace")
    lines = [line.strip() for line in tail.splitlines() if line.strip()]
    if not lines:
        return None
    errors = [line for line in lines[-20:] if ERROR_LINE.search(line)]
    line = errors[-1] if errors else lines[-1]
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


def seconds_between(started: Any, finished: Any) -> Optional[float]:
    try:
        return (dt.datetime.fromisoformat(finished) - dt.datetime.fromisoformat(started)).total_seconds()
    except (TypeError, ValueError):
        return None


def collect_run(run_dir: Path, include_children: bool = True) -> Dict[str, Any]:
    state = read_json(run_dir / "state.json")
    if not isinstance(state, dict) or not isinstance(state.get("workers"), dict):
        raise PlanError(f"{run_dir} has no valid state.json")
    state = effective_run_state(state)
    plan = read_optional_json(run_dir / "plan.json")
    plan = plan if isinstance(plan, dict) else {}
    planned = {
        entry["id"]: entry
        for entry in plan.get("workers", [])
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    workers = []
    for worker_id, entry in state["workers"].items():
        worker_dir = run_dir / "workers" / worker_id
        outcome = read_optional_json(worker_dir / "outcome.json")
        outcome = outcome if isinstance(outcome, dict) else entry
        intent = planned.get(worker_id, {})
        metrics = outcome.get("metrics") if isinstance(outcome.get("metrics"), dict) else {}
        result_path = worker_dir / "result.md"
        stderr_path = worker_dir / "stderr.log"
        diff_path = worker_dir / "diff.patch"
        provider = outcome.get("provider") or entry.get("provider")
        status = outcome.get("status", "unknown")
        handoff = {key: outcome.get(key) for key in ("workerStatus", "workerSummary", "verdict")}
        if not any(handoff.values()) and result_path.is_file():
            handoff = parse_handoff(result_path.read_text(encoding="utf-8", errors="replace"))
        mark = read_optional_json(worker_dir / "mark.json")
        mark = mark if isinstance(mark, dict) and mark.get("mark") in MARKS else {}
        delegate_info = outcome.get("delegate") if isinstance(outcome.get("delegate"), dict) else None
        worker_tokens = reported_total_tokens(metrics.get("usage"))
        if worker_tokens is None and delegate_info and isinstance(delegate_info.get("subMasterMetrics"), dict):
            worker_tokens = reported_total_tokens(delegate_info["subMasterMetrics"].get("usage"))
        children: List[Dict[str, Any]] = []
        if include_children:
            children_dir = worker_dir / "children"
            if (children_dir / "state.json").is_file():
                child_run = collect_run(children_dir, include_children=False)
                outcome_children = (
                    {c["id"]: c for c in outcome["children"] if isinstance(c, dict) and isinstance(c.get("id"), str)}
                    if isinstance(outcome.get("children"), list)
                    else {}
                )
                for child in child_run["workers"]:
                    extra = outcome_children.get(child["id"], {})
                    if child.get("acceptance") is None and extra.get("acceptance") is not None:
                        child["acceptance"] = extra["acceptance"]
                    if extra.get("conflict") is not None:
                        child["conflict"] = extra["conflict"]
                    if extra.get("files") is not None:
                        child["files"] = extra["files"]
                children = child_run["workers"]
            elif isinstance(outcome.get("children"), list):
                children = [dict(c) for c in outcome["children"] if isinstance(c, dict)]
        workers.append(
            {
                "id": worker_id,
                "why": intent.get("why"),
                "provider": provider,
                "label": intent.get("command") or provider,
                "requestedProvider": intent.get("requestedProvider"),
                "routingNote": intent.get("routingNote"),
                "tierNote": intent.get("tierNote"),
                "tier": intent.get("tier"),
                "model": intent.get("model"),
                "effort": intent.get("effort"),
                "modelNote": intent.get("modelNote"),
                "mode": intent.get("mode"),
                "isolate": intent.get("isolate"),
                "status": status,
                "error": outcome.get("error"),
                "stderrTail": last_line(stderr_path) if status != "succeeded" else None,
                "durationSeconds": number(outcome.get("durationSeconds")),
                "tokens": worker_tokens,
                "cachedTokens": cached_tokens(metrics.get("usage")),
                "cacheReadTokens": cached_tokens(metrics.get("usage")),
                "costByModel": metrics.get("costByModel", {}),
                "quotaError": outcome.get("quotaError"),
                "costUsd": number(metrics.get("totalCostUsd")),
                "sessionId": outcome.get("sessionId"),
                "worktree": outcome.get("worktree"),
                "summary": handoff["workerSummary"] or result_summary(result_path),
                "workerStatus": handoff["workerStatus"],
                "verdict": handoff["verdict"],
                "failureKind": outcome.get("failureKind"),
                "redOnlyResumed": outcome.get("redOnlyResumed", False),
                "resetHint": outcome.get("resetHint"),
                "permissionDenials": list(outcome.get("permissionDenials") or []),
                "billedModels": list(outcome.get("billedModels") or []),
                "readOnlyViolation": outcome.get("readOnlyViolation"),
                "touchedFiles": outcome.get("touchedFiles"),
                "environmentIssue": outcome.get("environmentIssue"),
                "revertedFiles": outcome.get("revertedFiles"),
                "readOnlyWrites": outcome.get("readOnlyWrites"),
                "dirtyBefore": outcome.get("dirtyBefore"),
                "finalize": outcome.get("finalize"),
                "costCapUsd": number(outcome.get("costCapUsd")),
                "diffError": outcome.get("diffError"),
                "acceptance": outcome.get("acceptance"),
                "auditOf": intent.get("auditOf") or outcome.get("auditOf") or entry.get("auditOf"),
                "children": children,
                "blockedParts": list(outcome.get("blockedParts") or []),
                "delegate": delegate_info,
                "mark": mark.get("mark"),
                "markWhy": mark.get("why"),
                "resultPath": str(result_path) if result_path.is_file() else None,
                "resultBytes": file_bytes(result_path),
                "transcriptBytes": file_bytes(worker_dir / "stdout.log") + file_bytes(stderr_path),
                "stderrPath": str(stderr_path) if file_bytes(stderr_path) else None,
                "diff": diff_stats(diff_path),
                "diffPath": str(diff_path) if diff_path.is_file() else None,
            }
        )
    usage = state.get("budgetUsage") if isinstance(state.get("budgetUsage"), dict) else {}
    wall = number(usage.get("wallSeconds"))
    if wall is None:
        wall = seconds_between(state.get("startedAt"), state.get("finishedAt"))
    return {
        "runDir": str(run_dir),
        "runId": state.get("runId"),
        "status": state.get("status"),
        "title": plan.get("title"),
        "why": plan.get("why"),
        "playbook": plan.get("playbook"),
        "phase": plan.get("phase"),
        "strategy": state.get("strategy"),
        "requestedStrategy": state.get("requestedStrategy"),
        "strategyReason": plan.get("strategyReason"),
        "maxConcurrent": state.get("maxConcurrent"),
        "startedAt": state.get("startedAt"),
        "finishedAt": state.get("finishedAt"),
        "wallSeconds": wall,
        "budget": state.get("budget") if isinstance(state.get("budget"), dict) else {},
        "budgetUsage": usage,
        "workers": workers,
    }


def submaster_tokens(worker: Dict[str, Any]) -> Optional[int]:
    delegate_info = worker.get("delegate")
    if isinstance(delegate_info, dict):
        sub_metrics = delegate_info.get("subMasterMetrics")
        if isinstance(sub_metrics, dict):
            tok = reported_total_tokens(sub_metrics.get("usage"))
            if tok is not None:
                return tok
    return worker.get("tokens")


def _with_children_sum(worker: Dict[str, Any], key: str) -> Optional[float]:
    children = worker.get("children") or []
    if not children:
        return worker.get(key)
    return summed([worker.get(key), *(child.get(key) for child in children)])


def concerns(worker: Dict[str, Any]) -> List[str]:
    reasons = []
    said = worker["workerStatus"]
    if said in ("BLOCKED", "NEEDS_CONTEXT"):
        reasons.append(
            f"it said {said.replace('_', ' ').lower()}; change its context, tier or scope before sending it again"
        )
    elif said == "DONE_WITH_CONCERNS":
        reasons.append("it finished with concerns to review")
    if worker["verdict"] in ("FAIL", "NOT_PROVEN"):
        reasons.append(f"its verdict is {worker['verdict'].replace('_', ' ').lower()}")
    if worker["readOnlyViolation"]:
        touched = list(worker["touchedFiles"] or [])[:5]
        reasons.append(f"it changed the checkout while read-only ({listed(touched)})")
    if worker.get("environmentIssue"):
        reasons.append(f"its environment blocked it ({worker['environmentIssue'][:120]}); fix that or move only this unit")
    if worker.get("quotaError"):
        reasons.append(f"quota cache failed: {worker['quotaError']}")
    fin = worker.get("finalize")
    if isinstance(fin, dict) and fin.get("changedFiles"):
        reasons.append(f"finalize turn changed files ({listed(fin['changedFiles'][:5])})")
    denials = worker["permissionDenials"]
    if denials:
        reasons.append(
            f"{counted(len(denials), 'tool call')} denied ({listed(sorted(set(denials)))}), so its checks may not have run"
        )
    children = worker.get("children") or []
    if children:
        sub_tok = submaster_tokens(worker)
        child_toks = [c.get("tokens") for c in children if number(c.get("tokens")) is not None]
        if sub_tok is not None and child_toks and sub_tok > sum(child_toks):
            reasons.append("sub-master spent more than its children")
    elif worker.get("delegate") and worker.get("status") == "succeeded":
        reasons.append("delegate unit completed without delegating any children")
    return reasons


def value_totals(workers: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not any(worker["mark"] for worker in workers):
        return None
    groups: Dict[str, Any] = {}
    for key in (*MARKS, "unmarked"):
        members = [
            worker
            for worker in workers
            if (worker["mark"] or "unmarked") == key and (key != "unmarked" or worker["status"] in RAN_STATUSES)
        ]
        groups[key] = {
            "workers": [worker["id"] for worker in members],
            "tokens": summed([_with_children_sum(worker, "tokens") for worker in members]),
            "costUsd": summed([_with_children_sum(worker, "costUsd") for worker in members]),
        }
    return groups


def report_budget(runs: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    folders = {Path(run["runDir"]).parent for run in runs}
    if len(folders) != 1:
        return None
    folder = folders.pop()
    try:
        limits = load_orchestration_budget(folder)
    except PlanError:
        return None
    if not limits:
        return None
    return {"path": str(folder / ORCHESTRATION_BUDGET_FILE), "limits": limits, "used": orchestration_usage(folder)}


def summed(values: Sequence[Any]) -> Optional[float]:
    known = [value for value in values if value is not None]
    return sum(known) if known else None


def build_report(run_dirs: Sequence[Path], folder: Optional[Path] = None) -> Dict[str, Any]:
    meta = orchestration_meta(folder)
    runs = sorted((collect_run(path) for path in run_dirs), key=lambda run: run["startedAt"] or "")
    by_worker_id: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for run in runs:
        run_name = Path(run["runDir"]).name
        for worker in run["workers"]:
            by_worker_id.setdefault(worker["id"], []).append((run_name, worker))
    for run in runs:
        auditor_run = Path(run["runDir"]).name
        for worker in run["workers"]:
            target_id = worker.get("auditOf")
            if not isinstance(target_id, str) or not target_id:
                continue
            candidates = [
                (rname, cand)
                for rname, cand in by_worker_id.get(target_id, [])
                if cand is not worker
            ]
            if candidates:
                target_run, target_worker = candidates[-1]
                target_worker["auditedBy"] = f"{auditor_run}/{worker['id']}"
                worker["executedBy"] = f"{target_run}/{target_worker['id']}"
    workers = [worker for run in runs for worker in run["workers"]]
    all_executors = []
    for worker in workers:
        all_executors.append(worker)
        for child in worker.get("children") or []:
            all_executors.append(child)
    ran = [
        worker
        for worker in all_executors
        if worker.get("status") == "succeeded"
        or (worker.get("status") in RAN_STATUSES and worker.get("transcriptBytes"))
    ]
    labels: List[str] = []
    for worker in all_executors:
        label = worker.get("label") or worker.get("provider")
        if label and label not in labels:
            labels.append(label)
    statuses: Dict[str, int] = {}
    for worker in workers:
        statuses[worker["status"]] = statuses.get(worker["status"], 0) + 1
    by_provider = {
        label: {
            "workers": sum((worker.get("label") or worker.get("provider")) == label for worker in all_executors),
            "seconds": summed([w.get("durationSeconds") for w in all_executors if (w.get("label") or w.get("provider")) == label]),
            "tokens": summed([w.get("tokens") for w in all_executors if (w.get("label") or w.get("provider")) == label]),
            "costUsd": summed([w.get("costUsd") for w in all_executors if (w.get("label") or w.get("provider")) == label]),
        }
        for label in labels
    }

    def silent(key: str) -> List[str]:
        reporting = {w.get("label") or w.get("provider") for w in all_executors if w.get(key) is not None}
        return sorted({
            w.get("label") or w.get("provider")
            for w in ran
            if (w.get("label") or w.get("provider")) and (w.get("label") or w.get("provider")) not in reporting
        })

    changed = [worker for worker in workers if worker["diff"]]
    attention = [worker for worker in workers if worker["status"] != "succeeded" or concerns(worker)]
    said: Dict[str, int] = {}
    for worker in workers:
        if worker["status"] in RAN_STATUSES:
            key = worker["workerStatus"] or "unreported"
            said[key] = said.get(key, 0) + 1
    titles = [run["title"] for run in runs if run["title"]]
    if meta.get("title"):
        titles.insert(0, meta["title"])
    playbooks: List[str] = [meta["playbook"]] if meta.get("playbook") else []
    for run in runs:
        if run["playbook"] and run["playbook"] not in playbooks:
            playbooks.append(run["playbook"])
    return {
        "version": 1,
        "generatedAt": now_iso(),
        "skillVersion": skill_version(),
        "title": titles[0] if titles else None,
        "playbooks": playbooks,
        "why": meta.get("why"),
        "lead": meta.get("lead") if isinstance(meta.get("lead"), dict) else None,
        "journal": read_journal(folder),
        "startedAt": runs[0]["startedAt"] if runs else None,
        "finishedAt": max((run["finishedAt"] or "" for run in runs), default="") or None,
        "totals": {
            "runs": len(runs),
            "workers": len(workers),
            "statuses": statuses,
            "wallSeconds": summed([run["wallSeconds"] for run in runs]),
            "workerSeconds": summed([worker.get("durationSeconds") for worker in all_executors]),
            "calls": int(sum(number(run["budgetUsage"].get("calls")) or 0 for run in runs)),
            "workerStatuses": said,
            "tokens": summed([worker.get("tokens") for worker in all_executors]),
            "cachedTokens": summed([worker.get("cachedTokens") for worker in all_executors]),
            "cacheReadTokens": summed([worker.get("cachedTokens") for worker in all_executors]),
            "tokensNotReportedBy": silent("tokens"),
            "costUsd": summed([worker.get("costUsd") for worker in all_executors]),
            "costReportedBy": sorted({
                w.get("label") or w.get("provider")
                for w in all_executors
                if w.get("costUsd") is not None and (w.get("label") or w.get("provider"))
            }),
            "costNotReportedBy": silent("costUsd"),
            "transcriptBytes": sum(worker.get("transcriptBytes", 0) for worker in all_executors),
            "resultBytes": sum(worker.get("resultBytes", 0) for worker in all_executors),
            "changes": {
                "writers": len(changed),
                "files": sum(worker["diff"]["files"] for worker in changed),
                "insertions": sum(worker["diff"]["insertions"] for worker in changed),
                "deletions": sum(worker["diff"]["deletions"] for worker in changed),
            },
            "budgetStops": [
                worker["error"]
                for worker in workers
                if worker["status"] == "skipped"
                and str(worker["error"] or "").startswith(("budget", "orchestration budget"))
            ],
            "value": value_totals(workers),
        },
        "orchestrationBudget": report_budget(runs),
        "byProvider": by_provider,
        "runs": runs,
        "followUps": {
            "worktrees": [
                {"worker": w["id"], "path": w["worktree"], "diff": w["diff"]}
                for w in workers
                if w["worktree"]
            ],
            "mainCheckoutChanges": [
                {"worker": w["id"], "diffPath": w["diffPath"], "diff": w["diff"]}
                for w in changed
                if not w["worktree"]
            ],
            "attention": [
                {
                    "worker": w["id"],
                    "status": w["status"],
                    "error": w["error"],
                    "reasons": concerns(w),
                    "failureKind": w["failureKind"],
                    "hint": FAILURE_HINTS.get(w["failureKind"] or ""),
                    "resetHint": w["resetHint"],
                    "stderrTail": w["stderrTail"],
                    "stderrPath": w["stderrPath"],
                    "provider": w["provider"],
                    "resume": w["sessionId"]
                    if w["status"] in ("failed", "timed_out", "stopped")
                    and PROVIDER_CAPABILITIES.get(w["provider"], {}).get("resume")
                    else None,
                }
                for w in attention
            ],
        },
    }


def human_seconds(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    total = int(round(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def human_bytes(size: float) -> str:
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def human_cost(value: Optional[float]) -> str:
    if value is None:
        return "-"
    return f"${value:.4f}" if 0 < value < 0.01 else f"${value:.2f}"


def human_count(value: Optional[float]) -> str:
    return "-" if value is None else f"{int(value):,}"


def compact_tokens(value: Optional[float]) -> str:
    if value is None:
        return "-"
    num = float(value)
    if num >= 1_000_000:
        return f"{num / 1_000_000:.1f}M"
    if num >= 1_000:
        return f"{num / 1_000:.0f}k" if num >= 10_000 else f"{num / 1_000:.1f}k"
    return str(int(round(num)))


def local_time(stamp: Any) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(stamp).astimezone()
    except (TypeError, ValueError):
        return None


def cell(value: Any) -> str:
    if value in (None, ""):
        return "-"
    return " ".join(str(value).split()).replace("|", "\\|")


def listed(names: Sequence[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def counted(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def change_text(diff: Dict[str, int]) -> str:
    return f"{counted(diff['files'], 'file')} (+{diff['insertions']} -{diff['deletions']})"


def ran_on(worker: Dict[str, Any]) -> str:
    provider = worker.get("provider") or "?"
    requested = worker.get("requestedProvider")
    head = worker.get("label") or provider
    if requested and requested not in ("auto", provider):
        head = f"{requested} -> {head}"
    parts = [head]
    if worker.get("model"):
        parts.append(worker["model"])
    elif worker.get("billedModels"):
        parts.append(", ".join(worker["billedModels"]))
    elif provider != "custom":
        parts.append("default model")
    if worker.get("effort"):
        parts.append(worker["effort"])
    return ", ".join(parts)


def status_text(worker: Dict[str, Any]) -> str:
    parts = [str(worker.get("status") or "unknown").replace("_", " ")]
    if worker.get("workerStatus") and worker["workerStatus"] != "DONE":
        parts.append(worker["workerStatus"].replace("_", " ").lower())
    if worker.get("verdict"):
        parts.append(worker["verdict"].replace("_", " ").lower())
    if worker.get("readOnlyViolation"):
        parts.append("wrote while read-only")
    if worker.get("blockedParts"):
        parts.append(f"{len(worker['blockedParts'])} blocked")
    return ", ".join(parts)


def spend_text(tokens: Optional[float], cost: Optional[float]) -> str:
    parts = [human_cost(cost) if cost is not None else "no cost reported"]
    parts.append(f"{human_count(tokens)} tokens" if tokens is not None else "no tokens reported")
    return ", ".join(parts)


def value_text(value: Dict[str, Any]) -> str:
    labels = {"used": "used", "partial": "partly used", "discarded": "discarded"}
    parts = []
    for key, label in labels.items():
        group = value[key]
        if group["workers"]:
            parts.append(f"{counted(len(group['workers']), 'result')} {label} ({spend_text(group['tokens'], group['costUsd'])})")
    text = "; ".join(parts) or "nothing marked yet"
    unmarked = value["unmarked"]["workers"]
    if unmarked:
        text += f"; {counted(len(unmarked), 'result')} not marked"
    return text


def limits_text(limits: Dict[str, Any], calls: Any, cost: Any, tokens: Any) -> str:
    parts = []
    if "maxCalls" in limits:
        parts.append(f"{int(number(calls) or 0)} of {limits['maxCalls']} calls")
    if "maxReportedCostUsd" in limits:
        spent = number(cost)
        limit = human_cost(limits["maxReportedCostUsd"])
        parts.append(f"{human_cost(spent)} of {limit}" if spent is not None else f"no cost reported against {limit}")
    if "maxReportedTokens" in limits:
        counted_tokens = number(tokens)
        limit = human_count(limits["maxReportedTokens"])
        parts.append(
            f"{human_count(counted_tokens)} of {limit} reported tokens"
            if counted_tokens is not None
            else f"no tokens reported against {limit}"
        )
    return ", ".join(parts)


def verb_for(names: Sequence[str], singular: str, plural: str) -> str:
    return f"{listed(names)} {singular if len(names) == 1 else plural}"


def mode_text(worker: Dict[str, Any]) -> str:
    mode = worker.get("mode")
    if mode == "write":
        return "write, worktree" if worker.get("isolate") else "write"
    return "read" if mode == "read-only" else "-"


def budget_text(run: Dict[str, Any]) -> Optional[str]:
    budget, usage = run["budget"], run["budgetUsage"]
    parts = []
    text = limits_text(budget, usage.get("calls"), usage.get("reportedCostUsd"), usage.get("reportedTokens"))
    if text:
        parts.append(text)
    if "maxWallSeconds" in budget:
        parts.append(f"{human_seconds(run['wallSeconds'])} of {human_seconds(budget['maxWallSeconds'])}")
    if "maxEstimatedPromptTokens" in budget:
        parts.append(f"prompts within {human_count(budget['maxEstimatedPromptTokens'])} estimated tokens")
    return ", ".join(parts) or None


def fix_chains(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Keep each recorded attempt once, in execution order, across waves."""
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for run in report.get("runs", []):
        for worker in run.get("workers", []):
            worker_id = worker["id"]
            root = re.sub(r"(?:-fix\d*)+$", "", worker_id)
            links = groups.setdefault(root, [])
            attempt_root = Path(run["runDir"]) / "workers" if run.get("runDir") else None
            attempts = []
            if attempt_root and attempt_root.is_dir():
                for path in attempt_root.iterdir():
                    match = re.fullmatch(re.escape(worker_id) + r"\.attempt-(\d+)-.+", path.name)
                    if match and path.is_dir():
                        attempts.append((int(match[1]), path))
            for _, path in sorted(attempts):
                outcome = read_optional_json(path / "outcome.json")
                if not isinstance(outcome, dict):
                    continue
                metrics = outcome.get("metrics") or {}
                links.append({"id": path.name, "status": outcome.get("status"),
                              "acceptance": outcome.get("acceptance"),
                              "tokens": reported_total_tokens(metrics.get("usage"))})
            links.append({key: worker.get(key) for key in ("id", "status", "acceptance", "tokens")})
    return [{"id": root, "links": links, "tokens": summed([link.get("tokens") for link in links])}
            for root, links in groups.items() if len(links) > 1]


def fix_chain_lines(report: Dict[str, Any]) -> List[str]:
    lines = []
    for chain in fix_chains(report):
        lines.append(" → ".join(link["id"] for link in chain["links"]))
        for link in chain["links"]:
            acc = link.get("acceptance")
            acceptance = ("pass" if acc["passed"] else "fail") if isinstance(acc, dict) and "passed" in acc else (acc or "none")
            lines.append(f"  {link['id']}: {link.get('status') or 'unknown'}, acceptance {acceptance}, {link['tokens'] if link.get('tokens') is not None else 'unknown'} tokens")
        total = chain["tokens"]
        partial = any(link.get("tokens") is None for link in chain["links"])
        lines.append(f"  Chain total: {total if total is not None else 'unknown'} tokens" + (" (partial; unreported links)" if partial else ""))
    return lines


def render_markdown(report: Dict[str, Any]) -> str:
    totals = report["totals"]
    runs = report["runs"]
    lines = ["# Orchestration report", ""]
    lines += fix_chain_lines(report)
    heading = []
    if report["title"]:
        heading.append(f"**{cell(report['title'])}**")
    if report["playbooks"]:
        heading.append("playbook " + ", ".join(f"`{name}`" for name in report["playbooks"]))
    heading.append(counted(totals["runs"], "wave"))
    started, finished = local_time(report["startedAt"]), local_time(report["finishedAt"])
    if started:
        span = started.strftime("%Y-%m-%d %H:%M")
        if finished:
            span += finished.strftime(" to %H:%M" if finished.date() == started.date() else " to %Y-%m-%d %H:%M")
        heading.append(span)
    lines += [", ".join(heading), ""]
    if lead_text(report["lead"]):
        lines += [f"Lead: {cell(lead_text(report['lead']))} planned the waves and wrote the prompts", ""]
    if report["why"]:
        lines += [f"Why: {cell(report['why'])}", ""]
    elif len(runs) == 1 and runs[0]["why"]:
        lines += [f"Why: {cell(runs[0]['why'])}", ""]

    statuses = totals["statuses"]
    others = [
        f"{count} {status.replace('_', ' ')}"
        for status, count in sorted(statuses.items())
        if status != "succeeded"
    ]
    result = f"{statuses.get('succeeded', 0)} of {counted(totals['workers'], 'worker')} succeeded"
    lines.append(f"- **Result:** {result}" + (f", {', '.join(others)}" if others else ""))
    lines.append(
        f"- **Time:** {human_seconds(totals['wallSeconds'])} running, "
        f"{human_seconds(totals['workerSeconds'])} of worker time"
    )
    if totals["tokens"] is not None:
        tokens = f"{human_count(totals['tokens'])} reported"
        if totals["cachedTokens"]:
            tokens += f"; {human_count(totals['cachedTokens'])} cache reads separately (excluded from budgets and Value)"
    else:
        tokens = "none reported"
    if totals["tokensNotReportedBy"]:
        tokens += f"; {verb_for(totals['tokensNotReportedBy'], 'reports', 'report')} no tokens"
    lines.append(f"- **Tokens:** {tokens}")
    if totals["costUsd"] is not None:
        cost = f"{human_cost(totals['costUsd'])} reported by {listed(totals['costReportedBy'])}"
    else:
        cost = "none reported"
    if totals["costNotReportedBy"]:
        cost += f"; {verb_for(totals['costNotReportedBy'], 'reports', 'report')} no cost"
    lines.append(f"- **Cost:** {cost}")
    lines.append(
        f"- **Lead context:** {human_bytes(totals['transcriptBytes'])} of worker transcripts stayed on disk, "
        f"{human_bytes(totals['resultBytes'])} of results to read"
    )
    changes = totals["changes"]
    if changes["writers"]:
        lines.append(
            f"- **Changes:** {change_text(changes)} from {counted(changes['writers'], 'writer')}"
        )
    if totals["budgetStops"]:
        stops = sorted(set(totals["budgetStops"]))
        lines.append(f"- **Budget:** stopped {counted(len(totals['budgetStops']), 'worker')} ({'; '.join(stops)})")
    outer = report["orchestrationBudget"]
    if outer:
        used = outer["used"]
        spent = limits_text(outer["limits"], used["calls"], used["reportedCostUsd"], used["reportedTokens"])
        lines.append(f"- **Orchestration budget:** {spent}")
    if totals["value"]:
        lines.append(f"- **Value:** {value_text(totals['value'])}")

    for index, run in enumerate(runs, 1):
        name = run["phase"] or f"Wave {index}"
        lines += ["", f"## {index}. {name}" if len(runs) > 1 else f"## {name}", ""]
        if len(runs) > 1 and run["why"]:
            lines += [f"Why: {cell(run['why'])}", ""]
        strategy = str(run["strategy"] or "?")
        reason = run["strategyReason"] or ""
        if reason.startswith("auto inferred: "):
            strategy += f" (auto: {reason[len('auto inferred: '):]})"
        elif run["requestedStrategy"] and run["requestedStrategy"] == run["strategy"]:
            strategy += " (requested)"
        meta = [
            f"Strategy {strategy}",
            f"up to {run['maxConcurrent']} at a time",
            f"{run['status']} in {human_seconds(run['wallSeconds'])}",
        ]
        started = local_time(run["startedAt"])
        if started:
            meta.append(f"started {started.strftime('%H:%M')}")
        lines.append(", ".join(meta) + ".")
        budget = budget_text(run)
        if budget:
            lines.append(f"Budget: {budget}.")
        lines.append("")
        with_role = any(worker["why"] for worker in run["workers"])
        header = ["Worker"] + (["Role"] if with_role else []) + ["Ran on", "Mode", "Status", "Time", "Tokens", "Cache reads", "Cost"]
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "|".join(" --- " for _ in header) + "|")
        for worker in run["workers"]:
            row = [f"`{worker['id']}`"] + ([cell(worker["why"])] if with_role else [])
            row += [
                cell(ran_on(worker)),
                mode_text(worker),
                status_text(worker),
                human_seconds(worker["durationSeconds"]),
                human_count(worker["tokens"]),
                human_count(worker["cachedTokens"]),
                human_cost(worker["costUsd"]),
            ]
            lines.append("| " + " | ".join(row) + " |")
            for child in worker.get("children") or []:
                c_row = [f"↳ `{child['id']}`"] + ([""] if with_role else [])
                c_row += [
                    cell(ran_on(child)),
                    mode_text(child),
                    status_text(child),
                    human_seconds(child.get("durationSeconds")),
                    human_count(child.get("tokens")),
                    human_count(child.get("cachedTokens")),
                    human_cost(child.get("costUsd")),
                ]
                lines.append("| " + " | ".join(c_row) + " |")
        lines.append("")
        for worker in run["workers"]:
            detail = []
            if worker["summary"]:
                detail.append(cell(worker["summary"]))
            if worker["error"]:
                reason = cell(worker["error"])
                if worker["stderrTail"]:
                    reason += f" ({cell(worker['stderrTail'])})"
                detail.append(f"{worker['status'].replace('_', ' ').capitalize()}: {reason}.")
            if worker["diff"]:
                detail.append(f"Changed {change_text(worker['diff'])}.")
            if worker["dirtyBefore"]:
                detail.append(
                    f"{counted(len(worker['dirtyBefore']), 'file')} in its diff already had uncommitted changes."
                )
            if worker["diffError"]:
                detail.append(f"No diff: {cell(worker['diffError'])}.")
            if worker["readOnlyViolation"]:
                detail.append(f"Changed while read-only: {cell(listed(list(worker['touchedFiles'] or [])[:5]))}.")
            if worker["permissionDenials"]:
                denied = listed(sorted(set(worker["permissionDenials"])))
                detail.append(f"Denied {counted(len(worker['permissionDenials']), 'tool call')} ({cell(denied)}).")
            if worker["mark"]:
                marked = f"Marked {worker['mark']}"
                detail.append(marked + (f": {cell(worker['markWhy'])}." if worker["markWhy"] else "."))
            if worker.get("auditedBy"):
                detail.append(f"Audited by `{worker['auditedBy']}`.")
            if worker.get("executedBy"):
                detail.append(f"Executed by `{worker['executedBy']}`.")
            if worker.get("blockedParts"):
                blocked_ids = ", ".join(str(part.get("id") or "?") for part in worker["blockedParts"])
                detail.append(f"Blocked parts: {cell(blocked_ids)}.")
            if worker.get("children"):
                detail.append(f"Children: {len(worker['children'])}.")
            fin = worker.get("finalize")
            if isinstance(fin, dict) and fin.get("changedFiles"):
                detail.append(
                    f"Finalize turn changed {counted(len(fin['changedFiles']), 'file')}: "
                    f"{cell(listed(fin['changedFiles'][:5]))}."
                )
            notes = [note for note in (worker["modelNote"], worker["routingNote"], worker.get("tierNote")) if note]
            if isinstance(fin, dict):
                if fin.get("status") == "skipped" and fin.get("reason"):
                    notes.append(fin["reason"])
                elif fin.get("status") not in (None, "succeeded") and fin.get("error"):
                    notes.append(f"finalize {fin['status']}: {fin['error']}")
            text = " ".join(detail) or "No result."
            if notes:
                text += f" _({cell('; '.join(notes))})_"
            lines.append(f"- `{worker['id']}`: {text}")

    if report["journal"]:
        lines += ["", "## Changes to the plan", ""]
        for entry in report["journal"]:
            stamp = local_time(entry.get("at"))
            when = stamp.strftime("%H:%M ") if stamp else ""
            lines.append(f"- {when}{NOTE_KINDS[entry['kind']]}: {cell(entry['text'])}")

    if len(report["byProvider"]) > 1:
        lines += ["", "## By provider", "", "| Provider | Workers | Time | Tokens | Cost |", "| --- | --- | --- | --- | --- |"]
        for provider, entry in report["byProvider"].items():
            lines.append(
                f"| {provider} | {entry['workers']} | {human_seconds(entry['seconds'])} | "
                f"{human_count(entry['tokens'])} | {human_cost(entry['costUsd'])} |"
            )

    follow = report["followUps"]
    todo = []
    for item in follow["attention"]:
        text = f"- `{item['worker']}` {item['status'].replace('_', ' ')}"
        if item["error"]:
            text += f": {cell(item['error'])}"
        if item["reasons"]:
            text += ("; " if item["error"] else ": ") + "; ".join(item["reasons"])
        if item["hint"]:
            text += f". {item['hint'][0].upper()}{item['hint'][1:]}"
        if item["resetHint"]:
            text += f" ({cell(item['resetHint'])})"
        if item["stderrPath"] and item["status"] != "succeeded":
            text += f". Logs: `{item['stderrPath']}`"
        if item["resume"]:
            text += f". Resume {item['provider']} session `{item['resume']}` with the rescue strategy"
        todo.append(text + ".")
    for item in follow["worktrees"]:
        changed = f": {change_text(item['diff'])}" if item["diff"] else ", no changes"
        todo.append(f"- Review worktree `{item['path']}` from `{item['worker']}`{changed}. Remove it once handled.")
    for item in follow["mainCheckoutChanges"]:
        todo.append(
            f"- `{item['worker']}` changed the main checkout: {change_text(item['diff'])}, see `{item['diffPath']}`."
        )
    value = totals["value"]
    if value and value["unmarked"]["workers"]:
        names = ", ".join(f"`{name}`" for name in value["unmarked"]["workers"])
        todo.append(f"- Mark {names} as used, partial or discarded.")
    if todo:
        lines += ["", "## Left to do", ""] + todo

    lines += ["", "---", ""]
    note = "Tokens and cost are only what each CLI reported; nothing is estimated."
    if "claude" in totals["costReportedBy"]:
        note += " Claude Code reports cost at API prices, so on a subscription that work used plan limits instead of money."
    lines.append(note)
    version = report["skillVersion"]
    lines.append(
        f"Generated by alethe-orchestrate{' v' + version if version else ''} from {counted(totals['runs'], 'run')}."
    )
    return "\n".join(lines) + "\n"


def worker_acceptance(run_dir: Optional[str], worker_id: str) -> Optional[Dict[str, Any]]:
    if not run_dir:
        return None
    outcome = read_optional_json(Path(run_dir) / "workers" / worker_id / "outcome.json")
    if isinstance(outcome, dict) and isinstance(outcome.get("acceptance"), dict):
        return outcome["acceptance"]
    state = read_optional_json(Path(run_dir) / "state.json")
    if isinstance(state, dict):
        entry = (state.get("workers") or {}).get(worker_id)
        if isinstance(entry, dict) and isinstance(entry.get("acceptance"), dict):
            return entry["acceptance"]
    return None


def render_brief(report: Dict[str, Any]) -> str:
    """Render a compact plain-text wave summary for the lead."""
    totals = report["totals"]
    runs = report["runs"]
    status = runs[-1]["status"] if runs else "unknown"
    if len(runs) > 1:
        status = f"{status} ({len(runs)} waves)"
    head = [f"status: {status}", f"wall {human_seconds(totals['wallSeconds'])}", counted(totals["calls"], "call")]
    if totals["costUsd"] is not None:
        head.append(human_cost(totals["costUsd"]))
    if totals["tokens"] is not None:
        head.append(f"{human_count(totals['tokens'])} tokens")
    succeeded = totals["statuses"].get("succeeded", 0)
    sub = f"{succeeded}/{totals['workers']} workers succeeded"
    if report.get("title"):
        sub = f"{report['title']} — {sub}"
    lines = ["  ".join(head), sub]
    lines += fix_chain_lines(report)
    for run in runs:
        for worker in run["workers"]:
            acceptance = (
                worker["acceptance"]
                if isinstance(worker.get("acceptance"), dict)
                else worker_acceptance(run.get("runDir"), worker["id"])
            )
            acc_label = (
                ("pass" if acceptance.get("passed") else "fail")
                if isinstance(acceptance, dict) and "passed" in acceptance
                else "none"
            )
            provider = worker.get("provider") or "?"
            model = (
                worker.get("model")
                or (", ".join(worker["billedModels"]) if worker.get("billedModels") else None)
                or "default"
            )
            w_status = worker.get("status") or "unknown"
            if worker.get("failureKind"):
                w_status += f" {worker['failureKind']}"
            diff = worker.get("diff") or {}
            diff_str = f"{diff.get('files', 0)} files +{diff.get('insertions', 0)} -{diff.get('deletions', 0)}"
            dur = worker.get("durationSeconds")
            dur_str = f"{int(round(dur))}s" if dur is not None else "-s"
            cost_str = f"  {human_cost(worker['costUsd'])}" if worker.get("costUsd") is not None else ""
            children = worker.get("children") or []
            delegate_str = ""
            if children:
                sub_tok = submaster_tokens(worker)
                child_tok_sum = summed([c.get("tokens") for c in children])
                total_tok = summed([sub_tok, child_tok_sum])
                delegate_str = f"  {compact_tokens(total_tok)} tok  (sub-mestre {compact_tokens(sub_tok)})"
            audit_str = ""
            if worker.get("auditedBy"):
                audit_id = str(worker["auditedBy"]).rsplit("/", 1)[-1]
                audit_str = f"  auditado por {audit_id}"
            note_raw = worker.get("summary") or (str(worker["error"]).splitlines()[0] if worker.get("error") else "")
            note = " ".join(str(note_raw).split())
            if len(note) > 140:
                note = note[:137].rstrip() + "..."
            tail_note = f"  — {note}" if note else ""
            lines.append(
                f"{worker['id']}  {provider}/{model}  {w_status}  acceptance {acc_label}  "
                f"{diff_str}  {dur_str}{cost_str}{delegate_str}{audit_str}{tail_note}"
            )
            if worker.get("status") != "succeeded" and isinstance(acceptance, dict):
                acc_tail = str(acceptance.get("tail") or "")
                non_empty = [ln.strip() for ln in acc_tail.splitlines() if ln.strip()]
                if non_empty:
                    tail_line = non_empty[-1]
                    if len(tail_line) > 200:
                        tail_line = tail_line[:197].rstrip() + "..."
                    lines.append(f"  {tail_line}")
            for idx, child in enumerate(children):
                prefix = "  \u2514 " if idx == len(children) - 1 else "  \u251c "
                c_prov = child.get("provider") or "?"
                c_model = (
                    child.get("model")
                    or (", ".join(child["billedModels"]) if child.get("billedModels") else None)
                    or "default"
                )
                c_status = child.get("status") or "unknown"
                if child.get("failureKind"):
                    c_status += f" {child['failureKind']}"
                c_acc_val = child.get("acceptance")
                if isinstance(c_acc_val, dict) and "passed" in c_acc_val:
                    c_acc = "pass" if c_acc_val.get("passed") else "fail"
                elif c_acc_val in ("passed", "failed"):
                    c_acc = "pass" if c_acc_val == "passed" else "fail"
                else:
                    c_acc = "none"
                c_tok = compact_tokens(child.get("tokens"))
                lines.append(
                    f"{prefix}{child['id']}  {c_prov}/{c_model}  {c_status}  acceptance {c_acc}  {c_tok} tok"
                )
    if runs:
        lines.append(runs[-1]["runDir"])
    return "\n".join(lines) + "\n"


def render_status(report: Dict[str, Any]) -> str:
    totals = report["totals"]
    head = [report["title"] or "Orchestration"]
    if report["playbooks"]:
        head.append("playbook " + ", ".join(report["playbooks"]))
    head.append(counted(totals["runs"], "wave"))
    if lead_text(report["lead"]):
        head.append("lead " + lead_text(report["lead"]))
    lines = [" | ".join(head)]
    waves = []
    for index, run in enumerate(report["runs"], 1):
        done = sum(worker["status"] == "succeeded" for worker in run["workers"])
        waves.append(f"{index}. {run['phase'] or 'wave'} {run['status']} ({done}/{len(run['workers'])})")
    lines.append("Waves: " + "; ".join(waves))
    lines.append(f"Spent: {counted(totals['calls'], 'worker call')}, {spend_text(totals['tokens'], totals['costUsd'])}")
    if report["journal"]:
        last = report["journal"][-1]
        lines.append(f"Plan changes: {len(report['journal'])}, last: {NOTE_KINDS[last['kind']].lower()} {last['text'][:90]}")
    outer = report["orchestrationBudget"]
    if outer:
        used = outer["used"]
        lines.append("Budget: " + limits_text(outer["limits"], used["calls"], used["reportedCostUsd"], used["reportedTokens"]))
    follow = report["followUps"]
    if follow["attention"]:
        items = []
        for item in follow["attention"]:
            why = item["error"] or "; ".join(item["reasons"]) or item["status"]
            if item["status"] == "unverified":
                why = f"unverified: {why}"
            items.append(f"{item['worker']} ({why[:90]})")
        lines.append("Needs attention: " + "; ".join(items))
    if follow["worktrees"]:
        lines.append("Open worktrees: " + ", ".join(item["worker"] for item in follow["worktrees"]))
    value = totals["value"]
    if value and value["unmarked"]["workers"]:
        lines.append("Not marked: " + ", ".join(value["unmarked"]["workers"]))
    return "\n".join(lines) + "\n"


def probe_provider(provider: str) -> Dict[str, Any]:
    command = "agy" if provider == "agy" else provider
    executable = find_executable(command)
    launch = launch_command(executable) if executable else None
    version = None
    if launch:
        try:
            result = subprocess.run(
                [*launch, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=5,
                check=False,
            )
            version = result.stdout.strip().splitlines()[0] if result.stdout.strip() else None
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {
        "provider": provider,
        "installed": executable is not None,
        "executable": executable,
        "launch": launch,
        "version": version,
        "capabilities": PROVIDER_CAPABILITIES[provider],
    }


AUTH_COMMANDS = {"claude": ("auth", "status"), "codex": ("login", "status"), "kimi": ("provider", "list")}


def provider_logged_in(provider: str, launch: Optional[List[str]]) -> Optional[bool]:
    command = AUTH_COMMANDS.get(provider)
    if not launch or not command:
        return None
    try:
        result = subprocess.run(
            [*launch, *command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = result.stdout or ""
    if provider == "claude":
        try:
            return bool(json.loads(output).get("loggedIn"))
        except (json.JSONDecodeError, AttributeError):
            return None
    if provider == "codex":
        if re.search(r"not logged in", output, re.IGNORECASE):
            return False
        return True if result.returncode == 0 and re.search(r"logged in", output, re.IGNORECASE) else None
    return bool(re.search(r"source=(oauth|api)", output))


KNOWN_KEY_ENV = {
    "ANTHROPIC_API_KEY": "claude",
    "OPENAI_API_KEY": "codex",
    "GEMINI_API_KEY": "agy",
    "GOOGLE_API_KEY": "agy",
    "OPENROUTER_API_KEY": None,
    "FREELLMAPI_API_KEY": "freellmapi",
}


def api_key_inventory(env: Mapping[str, str], available: Iterable[str]) -> Dict[str, Any]:
    available = set(available)
    present: List[str] = []
    notes: List[str] = []
    for name, family in KNOWN_KEY_ENV.items():
        if not env.get(name, "").strip():
            continue
        present.append(name)
        if family != "freellmapi" and (family is None or family not in available):
            notes.append(f"{name} found; no worker uses it yet")
    return {"present": present, "notes": notes}


def doctor_payload(policy_path: Path, cwd: Optional[Path] = None) -> Dict[str, Any]:
    cwd = mode_scope(Path.cwd()) if cwd is None else cwd.expanduser().resolve()
    python_ok = sys.version_info >= (3, 9)
    exists = policy_path.exists()
    policy: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    try:
        policy = load_policy(policy_path)
    except PlanError as plan_error:
        error = str(plan_error)
    playbooks = playbook_doctor(policy_path)
    providers = [probe_provider(provider) for provider in BUILTIN_PROVIDERS]
    for entry in providers:
        entry["loggedIn"] = provider_logged_in(entry["provider"], entry["launch"]) if entry["installed"] else None
    installed = [entry["provider"] for entry in providers if entry["installed"]]
    hints: List[str] = []
    free_status = freellmapi.detect(os.environ)
    if free_status["installed"] and not free_status["hasKey"]:
        hints.append("FreeLLMAPI requires a key; " + FREELLM_KEY_HINT)
    for entry in providers:
        if entry["loggedIn"] is False:
            hints.append(f"{entry['provider']} is installed but not logged in")
    if not python_ok:
        hints.append("python 3.9 or newer is required")
    if not installed:
        hints.append("no built-in provider is installed; install one or use provider custom")
    if not policy or not policy["onboarded"]:
        hints.append("orchestration onboarding is incomplete; offer the setup choices")
    if not playbooks["valid"]:
        hints.append(playbooks["error"])
    if policy and policy["modelTiers"]:
        hints.append(f"policy.modelTiers is deprecated; move it into {user_playbooks_path(policy_path)} tiers")
    if error:
        hints.append(f"saved policy is invalid: {error}")
    elif policy and not policy["budget"]:
        hints.append("no default budget; policy set can add hard limits such as --max-calls")
    usage = usage_payload(policy_path, refresh=False)
    unused = unused_agy_models(policy_path)
    if unused:
        hints.append(unused_agy_line(unused))
    return {
        "unusedAgyModels": unused,
        "usage": usage,
        "usageSummary": usage_summary(usage),
        "mode": mode_payload("show", cwd, None, None, [], False),
        "skill": {"version": skill_version(), "path": str(Path(__file__).resolve().parent.parent)},
        "python": {"version": sys.version.split()[0], "ok": python_ok},
        "policyPath": str(policy_path),
        "policy": {
            "exists": exists,
            "valid": error is None,
            "error": error,
            "configured": exists and error is None and bool(policy and policy["onboarded"]),
            "budget": policy["budget"] if policy else None,
        },
        "providers": providers,
        "apiKeys": api_key_inventory(os.environ, installed),
        "freellmapi": free_status,
        "playbooks": playbooks,
        "installedProviders": installed,
        "projectCommands": project_commands(cwd),
        "hints": hints,
    }


def scaffold_plan(strategy: str, workers: int, cwd: str, provider: str) -> Dict[str, Any]:
    strategy = normalized_strategy(strategy, "scaffold strategy")
    provider = normalized_provider(provider)
    if strategy == "auto":
        strategy = "economy"
        workers = 1
    rules = STRATEGIES[strategy]
    if not 1 <= workers <= rules["maxWorkers"]:
        raise PlanError(f"strategy {strategy} allows between 1 and {rules['maxWorkers']} workers")
    if strategy == "rescue" and provider == "auto":
        raise PlanError("a rescue scaffold needs --provider naming the session owner")
    write_mode = strategy in ("parallel", "quality")
    entries: List[Dict[str, Any]] = []
    for index in range(workers):
        entry: Dict[str, Any] = {
            "id": f"worker-{index + 1}",
            "provider": provider,
            "mode": "write" if write_mode else "read-only",
            "cwd": cwd,
            "task": "TODO: one bounded unit — goal, definition of done, owned paths, checks.",
        }
        if strategy == "parallel":
            entry["isolate"] = True
        if strategy == "rescue":
            entry["resume"] = "TODO-session-id"
        if provider == "custom":
            entry["command"] = "TODO-executable"
        entries.append(entry)
    return {"version": PLAN_VERSION, "strategy": strategy, "workers": entries}


def strategies_payload() -> List[Dict[str, Any]]:
    return [
        {
            "strategy": name,
            "maxWorkers": rules["maxWorkers"],
            "maxConcurrent": rules["maxConcurrent"],
            "description": rules["description"],
        }
        for name, rules in STRATEGIES.items()
    ]


def update_policy(args: argparse.Namespace, policy_path: Path) -> Dict[str, Any]:
    policy = load_policy(policy_path)
    if args.policy_action == "reset":
        policy = dict(DEFAULT_POLICY)
        save_policy(policy_path, policy)
        return policy
    if args.policy_action == "show":
        return policy
    if args.strategy:
        policy["defaultStrategy"] = normalized_strategy(args.strategy, "policy strategy")
    if getattr(args, "trust_cwd_root", None):
        if os.environ.get(WORKER_ENV_FLAG):
            raise PlanError("this process is an orchestration worker, and workers cannot change trust")
        roots = [Path(value).expanduser().resolve() for value in args.trust_cwd_root]
        for root in roots:
            if not root.is_dir():
                raise PlanError(f"--trust-cwd-root is not a directory: {root}")
        trust = dict(policy["trust"])
        trust["cwdRoots"] = list(dict.fromkeys([*trust["cwdRoots"], *(str(root) for root in roots)]))
        policy["trust"] = trust
    if args.backend:
        policy["backend"] = args.backend
    if args.provider_switch:
        policy["providerSwitch"] = args.provider_switch
    if getattr(args, "agent_guard", None):
        policy["agentGuard"] = args.agent_guard
    if getattr(args, "spare_lead", None):
        policy["spareLead"] = args.spare_lead == "on"
    if getattr(args, "lead_context_warn", None) is not None:
        policy["leadContextWarnTokens"] = args.lead_context_warn
    if getattr(args, "lead_edit_guard", None):
        policy["leadEditGuard"] = args.lead_edit_guard
    if args.provider_order:
        policy["providerOrder"] = validate_provider_list(
            args.provider_order, "provider order", allow_empty=False
        )
    if args.conserve_providers is not None:
        policy["conserveProviders"] = validate_provider_list(
            [p for p in args.conserve_providers if p != ""], "conserve providers", allow_empty=True
        )
    if args.max_workers is not None:
        policy["maxWorkers"] = args.max_workers
    if args.max_concurrent is not None:
        policy["maxConcurrent"] = args.max_concurrent
    budget = dict(policy.get("budget", {}))
    for key, value in (
        ("maxCalls", args.max_calls),
        ("maxWallSeconds", args.max_wall_seconds),
        ("maxEstimatedPromptTokens", args.max_estimated_prompt_tokens),
        ("maxReportedCostUsd", args.max_reported_cost_usd),
        ("maxReportedTokens", args.max_reported_tokens),
    ):
        if value is not None:
            budget[key] = value
    policy["budget"] = validate_budget(budget, "policy.budget")
    tiers = {
        tier: {provider: dict(spec) for provider, spec in mapping.items()}
        for tier, mapping in policy.get("modelTiers", {}).items()
    }
    for tier, key, values in (
        ("cheap", "model", args.cheap_model),
        ("cheap", "effort", args.cheap_effort),
        ("strong", "model", args.strong_model),
    ):
        if values:
            for pair in values:
                provider, separator, value = pair.partition("=")
                if not separator or not provider.strip() or not value.strip():
                    raise PlanError(f"expected PROVIDER={key.upper()}, got {pair!r}")
                tiers.setdefault(tier, {}).setdefault(provider.strip(), {})[key] = value.strip()
    policy["modelTiers"] = validate_model_tiers(tiers, "policy.modelTiers")
    policy["onboarded"] = True
    policy = validate_policy(policy)
    save_policy(policy_path, policy)
    return policy


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"alethe-orchestrate {skill_version() or 'unknown'}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("strategies", help="list orchestration strategies and limits")
    playbook_parser = subparsers.add_parser(
        "playbook", help="print the strategy playbooks the planner follows"
    )
    playbook_parser.add_argument("id", nargs="?", help="print one playbook and its active settings")
    playbook_parser.add_argument("--pick", action="store_true", help="print a compact playbook selection index")
    playbook_parser.add_argument("--json", action="store_true", help="print structured playbook data")
    playbook_parser.add_argument("--policy", type=Path)
    playbook_parser.add_argument("--path", action="store_true", help="print only the effective file path")
    playbook_parser.add_argument("--init", action="store_true", help="copy the bundled playbooks for editing")
    playbook_parser.add_argument("--force", action="store_true", help="with --init, replace an existing copy")
    profile_parser = subparsers.add_parser(
        "profile", help="show the profiles, or switch the active one (savings, base, aggressive or your own)"
    )
    profile_parser.add_argument("name", nargs="?", help="profile to make active in your playbooks copy")
    profile_parser.add_argument("--policy", type=Path)
    roles_parser = subparsers.add_parser("roles", help="preview or save auto roles and subscription renewal dates")
    roles_parser.add_argument("--write", action="store_true", help="update your playbooks copy")
    roles_parser.add_argument("--plan-ends", nargs="+", default=[], metavar="PROVIDER=YYYY-MM-DD")
    roles_parser.add_argument("--policy", type=Path)
    commands_parser = subparsers.add_parser(
        "commands", help="list the exact check commands detected for a project (agy allowCommands)"
    )
    commands_parser.add_argument("--cwd", type=Path, default=Path.cwd())
    editor_parser = subparsers.add_parser(
        "editor", help="write the playbooks as an interactive HTML flow editor and open it"
    )
    editor_parser.add_argument("--policy", type=Path)
    editor_parser.add_argument("--out", type=Path, help=f"where to write the page; default {EDITOR_FILE} next to the policy")
    editor_parser.add_argument("--no-open", action="store_true", help="write the page without opening a browser")
    probe_parser = subparsers.add_parser("probe", help="report available built-in providers")
    probe_parser.add_argument("providers", nargs="*", choices=["codex", "claude", "agy", "kimi"])
    doctor_parser = subparsers.add_parser("doctor", help="check the environment and saved policy")
    doctor_parser.add_argument("--policy", type=Path)
    doctor_parser.add_argument("--cwd", type=Path, help="project directory; defaults to the current Git root or directory")
    doctor_parser.add_argument("--no-refresh", action="store_true", help="skip refreshing stale quota readings")
    for command in ("usage", "models"):
        information_parser = subparsers.add_parser(command, help=f"show provider {command} as JSON")
        information_parser.add_argument("--policy", type=Path)
        information_parser.add_argument("--json", action="store_true", help="JSON output (the default)")
        if command == "models":
            information_parser.add_argument(
                "--refresh-agy", action="store_true", help="list Antigravity's models now with agy models (zero tokens)"
            )
        if command == "usage":
            information_parser.add_argument("--refresh-codex", action="store_true", help="read Codex quota with a minimal exec call")
            information_parser.add_argument(
                "--refresh-claude", action="store_true", help="read Claude's quota now with a one-line Haiku call"
            )
            information_parser.add_argument(
                "--refresh-agy", action="store_true", help="read Antigravity's quota now with agy -p /usage (zero tokens)"
            )
    scaffold_parser = subparsers.add_parser(
        "scaffold", help="print a starter plan for a strategy"
    )
    scaffold_parser.add_argument("strategy", choices=list(STRATEGIES))
    scaffold_parser.add_argument("--workers", type=int, default=1)
    scaffold_parser.add_argument("--cwd", default=".")
    scaffold_parser.add_argument("--provider", default="auto")
    scaffold_parser.add_argument("--write", type=Path)
    validate_parser = subparsers.add_parser("validate", help="validate a batch plan without running it")
    validate_parser.add_argument("plan", type=Path)
    validate_parser.add_argument("--policy", type=Path)
    validate_parser.add_argument("--strategy", choices=list(STRATEGIES))
    validate_parser.add_argument("--allow-strong", action="store_true", help="allow strong-tier execution at the user's request")
    dry_run_parser = subparsers.add_parser(
        "dry-run", help="explain the strategy, providers, and budget a plan would use"
    )
    dry_run_parser.add_argument("plan", type=Path)
    dry_run_parser.add_argument("--policy", type=Path)
    dry_run_parser.add_argument("--strategy", choices=list(STRATEGIES))
    dry_run_parser.add_argument("--allow-strong", action="store_true", help="allow strong-tier execution at the user's request")
    dry_run_parser.add_argument("--write", type=Path, help="save the resolved preview as JSON")
    plan_view_parser = subparsers.add_parser("plan-view", help="show the resolved plan and quota as Markdown")
    plan_view_parser.add_argument("plan", type=Path)
    plan_view_parser.add_argument("--policy", type=Path)
    plan_view_parser.add_argument("--strategy", choices=list(STRATEGIES))
    plan_view_parser.add_argument("--allow-strong", action="store_true", help="allow strong-tier execution at the user's request")
    plan_view_parser.add_argument("--master", help="work kept by the lead")
    run_parser = subparsers.add_parser("run", help="run a batch plan", epilog=RUN_EXIT_HELP)
    run_parser.add_argument("plan", type=Path)
    run_parser.add_argument("--run-dir", type=Path)
    run_parser.add_argument("--detach", action="store_true", help="start the run in the background")
    run_parser.add_argument("--_background", action="store_true", help=argparse.SUPPRESS)
    run_parser.add_argument("--_fix-request", dest="fix_request", type=Path, help=argparse.SUPPRESS)
    run_parser.add_argument(
        "--in", dest="into", metavar="FOLDER", help="add the run as the next wave of an orchestration folder, or 'current'"
    )
    run_parser.add_argument("--policy", type=Path)
    run_parser.add_argument("--strategy", choices=list(STRATEGIES))
    run_parser.add_argument("--allow-strong", action="store_true", help="allow strong-tier execution at the user's request")
    run_parser.add_argument(
        "--allow-low-quota", action="store_true", help="start workers past quota.stopAt; only after the user agrees"
    )
    run_parser.add_argument("--brief", action="store_true", help="print a compact plain-text wave summary")
    for wave_parser in (run_parser, dry_run_parser, plan_view_parser):
        wave_parser.add_argument("--refresh-codex", action="store_true", help="read fresh Codex quota before deciding")
        wave_parser.add_argument("--allow-provider", action="append", default=[], choices=list(BUILTIN_PROVIDERS),
                                 help="allow a conserved provider for this wave only; repeatable")
    dry_run_parser.add_argument("--brief", action="store_true", help="show resolved models and efforts as text")
    fix_parser = subparsers.add_parser(
        "fix", help="send review findings back to an isolated write worker, reusing its worktree",
        epilog=RUN_EXIT_HELP,
    )
    fix_parser.add_argument("worker_id", metavar="WORKER_ID")
    fix_parser.add_argument("--notes", required=True, help="review findings text or @path/to/file")
    fix_parser.add_argument("--run", type=Path, help="run directory or orchestration folder")
    fix_parser.add_argument("--provider", help="override provider (name or auto)")
    fix_parser.add_argument("--brief", action="store_true", help="print compact plain-text summary (default)")
    fix_parser.add_argument("--detach", action="store_true", help="start the fix wave in the background")
    fix_parser.add_argument("--allow-path", action="append", default=[], metavar="PATTERN",
                            help="also allow this path for this fix only; repeatable")
    fix_parser.add_argument("--policy", type=Path)
    integrate_parser = subparsers.add_parser("integrate", help="apply an isolated worker's current patch to this checkout")
    integrate_parser.add_argument("worker_id", metavar="WORKER_ID")
    integrate_parser.add_argument("--run", type=Path, help="run directory or orchestration folder")
    integrate_parser.add_argument("--check", action="store_true", help="only check whether the patch applies")
    integrate_parser.add_argument("--no-mark", action="store_true", help="do not mark the worker used after applying")
    report_parser = subparsers.add_parser(
        "report", help="explain what runs did, why, and what they reported spending"
    )
    report_parser.add_argument(
        "runs",
        nargs="*",
        type=Path,
        help="run directories, or a folder holding one per wave; defaults to the latest run",
    )
    report_parser.add_argument("--format", choices=["markdown", "json", "html", "brief"], default="markdown")
    report_parser.add_argument(
        "--write", type=Path, help=f"also save the report to this file; html defaults to {REPORT_PAGE_FILE} in the folder"
    )
    report_parser.add_argument("--no-open", action="store_true", help="with --format html, write the page without opening it")
    status_parser = subparsers.add_parser(
        "status", help="print a few lines on where an orchestration stands, to pick it up again"
    )
    status_parser.add_argument("runs", nargs="*", type=Path)
    status_parser.add_argument("--policy", type=Path)
    status_parser.add_argument("--format", choices=["text", "json"], default="text")
    wait_parser = subparsers.add_parser("wait", help="wait for running waves to finish")
    wait_parser.add_argument("folder", nargs="?", type=Path)
    wait_parser.add_argument("--run-dir", type=Path, help="alias for folder")
    wait_parser.add_argument("--timeout", type=int, default=DEFAULT_WAIT_SECONDS,
                             help="seconds to wait, 0-540 per loop; larger values use repeated loops")
    wait_parser.add_argument("--brief", action="store_true", help="print a compact plain-text wave summary")
    new_parser = subparsers.add_parser("new", help="start an orchestration folder and make it the current one")
    new_parser.add_argument("title", nargs="?")
    new_parser.add_argument("--title", dest="title_option", help="alias for the positional title")
    new_parser.add_argument("--playbook")
    new_parser.add_argument("--why")
    new_parser.add_argument("--lead", help="the CLI and model leading it, as provider:model, such as claude:opus")
    list_parser = subparsers.add_parser("list", help="list recent orchestrations; * marks the current one")
    list_parser.add_argument("--limit", type=int, default=10)
    list_parser.add_argument("--format", choices=["text", "json"], default="text")
    use_parser = subparsers.add_parser("use", help="make an orchestration folder the current one")
    use_parser.add_argument("folder", type=Path)
    note_parser = subparsers.add_parser(
        "note", help="record a change to the plan, such as a skipped phase or a switched playbook"
    )
    note_parser.add_argument("text")
    note_parser.add_argument("--kind", choices=list(NOTE_KINDS), default="change")
    note_parser.add_argument("--in", dest="into", type=Path, metavar="FOLDER")
    stop_parser = subparsers.add_parser("stop", help="stop the running waves of an orchestration")
    stop_parser.add_argument("folder", nargs="?", type=Path)
    clean_parser = subparsers.add_parser("clean", help="preview or delete old, completed orchestration folders and runs")
    clean_parser.add_argument("--older-than", type=float, default=14, metavar="DAYS")
    clean_parser.add_argument("--yes", action="store_true", help="delete eligible folders")
    mode_parser = subparsers.add_parser(
        "mode", help="keep orchestration on for a project, with a goal, care level and the user's standing rules"
    )
    mode_parser.add_argument("action", choices=["on", "off", "show"])
    mode_parser.add_argument("--goal", choices=list(MODE_GOALS))
    mode_parser.add_argument("--care", choices=["normal", "careful"])
    mode_parser.add_argument("--rule", action="append", default=[], help="a standing instruction, in the user's words")
    mode_parser.add_argument("--clear-rules", action="store_true")
    mode_parser.add_argument("--cwd", type=Path, default=Path("."))
    mode_parser.add_argument(
        "--everywhere", action="store_true", help="the default for every project; mode off still turns it off in one"
    )
    subparsers.add_parser("hook", help="print due passive checks or explicit mode reminders; never fails")
    spend_parser = subparsers.add_parser("spend", help="estimate lead and delegated Claude transcript spend at list price")
    spend_parser.add_argument("--transcript", type=Path)
    spend_parser.add_argument("--session")
    spend_parser.add_argument("--json", action="store_true")
    budget_parser = subparsers.add_parser(
        "budget", help="show or set the limits for every wave in an orchestration folder"
    )
    budget_parser.add_argument("folder", nargs="?", type=Path)
    budget_parser.add_argument("--max-calls", type=int)
    budget_parser.add_argument("--max-reported-cost-usd", type=float)
    budget_parser.add_argument("--max-reported-tokens", type=int)
    budget_parser.add_argument("--clear", action="store_true", help="remove the orchestration budget")
    mark_parser = subparsers.add_parser(
        "mark", help="record whether a worker's result was used, so the report shows what the spend bought"
    )
    mark_parser.add_argument("target", nargs="+", metavar="[FOLDER] WORKER MARK")
    mark_parser.add_argument("--why")
    policy_parser = subparsers.add_parser("policy", help="show or change skill-only preferences")
    policy_parser.add_argument("policy_action", choices=["show", "set", "reset"])
    policy_parser.add_argument("strategy", nargs="?", choices=list(STRATEGIES))
    policy_parser.add_argument("--file", type=Path)
    policy_parser.add_argument("--trust-cwd-root", action="append", metavar="DIR",
                               help="with set: let workers use DIR (appends to trust.cwdRoots); for the user to run")
    policy_parser.add_argument("--backend", choices=["auto", "skill", "mcp"])
    policy_parser.add_argument("--provider-switch", choices=["ask", "automatic", "never"])
    policy_parser.add_argument("--agent-guard", choices=list(AGENT_GUARD_MODES),
                               help="what the PreToolUse hook does with an implementation Agent subagent while Claude is critical")
    policy_parser.add_argument("--spare-lead", choices=["on", "off"],
                               help="keep worker units off the lead's own provider family when other providers have headroom")
    policy_parser.add_argument("--lead-context-warn", type=int, metavar="N",
                               help="warn on UserPromptSubmit when lead context reaches N tokens (0 disables)")
    policy_parser.add_argument("--lead-edit-guard", choices=list(LEAD_EDIT_GUARD_MODES),
                               help="what the PreToolUse hook does when the lead edits code in a git working tree")
    policy_parser.add_argument("--provider-order", nargs="+", choices=list(BUILTIN_PROVIDERS))
    policy_parser.add_argument(
        "--conserve-providers", nargs="*", choices=["", *BUILTIN_PROVIDERS]
    )
    policy_parser.add_argument("--max-workers", type=int)
    policy_parser.add_argument("--max-concurrent", type=int)
    policy_parser.add_argument("--max-calls", type=int)
    policy_parser.add_argument("--max-wall-seconds", type=int)
    policy_parser.add_argument("--max-estimated-prompt-tokens", type=int)
    policy_parser.add_argument("--max-reported-cost-usd", type=float)
    policy_parser.add_argument("--max-reported-tokens", type=int)
    policy_parser.add_argument("--cheap-model", nargs="*", metavar="PROVIDER=MODEL")
    policy_parser.add_argument("--cheap-effort", nargs="*", metavar="PROVIDER=EFFORT")
    policy_parser.add_argument("--strong-model", nargs="*", metavar="PROVIDER=MODEL")
    args = parser.parse_args(argv)

    try:
        if args.command == "strategies":
            print(json.dumps(strategies_payload(), indent=2))
            return 0
        if args.command == "playbook":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            if (args.init or args.path) and (args.id or args.pick or args.json):
                raise PlanError("--init and --path cannot be combined with an id, --pick or --json")
            if args.init:
                print(str(init_playbooks(policy_path, args.force)))
                return 0
            path = effective_playbooks_path(policy_path)
            if args.path:
                print(str(path))
                return 0
            print(playbook_output(policy_path, args.id, args.pick, args.json))
            return 0
        if args.command == "profile":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            print(json.dumps(profile_payload(policy_path, args.name), indent=2, ensure_ascii=False))
            return 0
        if args.command == "roles":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            plan_ends = {}
            for pair in args.plan_ends:
                provider, separator, date = pair.partition("=")
                if not separator:
                    raise PlanError(f"expected provider=YYYY-MM-DD, got {pair!r}")
                plan_ends[provider] = date
            print(json.dumps(roles_payload(policy_path, args.write, plan_ends), indent=2, ensure_ascii=False))
            return 0
        if args.command == "commands":
            cwd = args.cwd.expanduser().resolve()
            print(json.dumps({"cwd": str(cwd), "allowCommands": project_commands(cwd)}, indent=2, ensure_ascii=False))
            return 0
        if args.command == "editor":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            payload = write_editor(policy_path, args.out)
            payload["opened"] = not args.no_open and open_page(Path(payload["path"]))
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        if args.command == "probe":
            providers = args.providers or ["codex", "claude", "agy", "kimi"]
            print(json.dumps([probe_provider(provider) for provider in providers], indent=2))
            return 0
        if args.command in ("usage", "models"):
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            if args.command == "usage" and args.refresh_codex and probe_codex_quota(policy_path) is None:
                print("warning: Codex printed no fresh rate-limit information, so its quota stays unknown", file=sys.stderr)
            if args.command == "usage" and args.refresh_claude and probe_claude_quota(policy_path) is None:
                print("warning: Claude printed no rate-limit event, so its quota stays unknown", file=sys.stderr)
            if args.command == "usage" and args.refresh_agy and probe_agy_quota(policy_path) is None:
                print("warning: Antigravity printed no quota buckets, so its quota stays unknown", file=sys.stderr)
            if args.command == "models" and args.refresh_agy and refresh_agy_models(policy_path) is None:
                print("warning: agy models listed nothing, so the Antigravity list stays as it was", file=sys.stderr)
            payload = usage_payload(policy_path) if args.command == "usage" else models_payload(policy_path)
            if args.command == "usage":
                unused = unused_agy_models(policy_path)
                payload["unusedAgyModels"] = unused
                # stdout stays pure JSON; the readable line goes with the other notes on stderr
                if unused:
                    print(unused_agy_line(unused), file=sys.stderr)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        if args.command == "doctor":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            refresh = {} if args.no_refresh else refresh_usage(policy_path)
            print(json.dumps({**doctor_payload(policy_path, args.cwd), "refresh": refresh}, indent=2, ensure_ascii=False))
            return 0
        if args.command == "report":
            runs, folder = report_target(args.runs)
            report = build_report(runs, folder)
            if args.format == "html":
                path = write_report_page(report, args.write or (folder or runs[-1]) / REPORT_PAGE_FILE)
                opened = not args.no_open and open_page(path)
                print(json.dumps({"path": str(path), "opened": opened}, indent=2))
                return 0
            if args.no_open:
                raise PlanError("--no-open only applies to --format html")
            if args.format == "json":
                text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
            elif args.format == "brief":
                text = render_brief(report)
            else:
                text = render_markdown(report)
            if args.write:
                atomic_write_text(args.write.expanduser(), text)
            print(text, end="")
            return 0
        if args.command == "status":
            report = build_report(*report_target(args.runs))
            if args.format == "json":
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                print(render_status(report), end="")
                policy_path = (args.policy or default_policy_path()).expanduser().resolve()
                print("\n".join(usage_summary(usage_payload(policy_path, refresh=False))))
            return 0
        if args.command == "wait":
            if args.folder is not None and args.run_dir is not None:
                raise PlanError("use either folder or --run-dir, not both")
            folder = args.folder if args.folder is not None else args.run_dir
            payload = wait_payload(folder, args.timeout)
            if args.brief:
                print(render_brief(payload), end="")
            else:
                print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        if args.command == "fix":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            return fix_worker_command(args, policy_path)
        if args.command == "integrate":
            return integrate_worker_command(args)
        if args.command == "new":
            if args.title is not None and args.title_option is not None:
                raise PlanError("use either the positional title or --title, not both")
            title = args.title if args.title is not None else args.title_option
            if title is None:
                raise PlanError("new requires a positional title or --title TEXT")
            print(json.dumps(new_orchestration(title, args.playbook, args.why, args.lead), indent=2, ensure_ascii=False))
            return 0
        if args.command == "list":
            entries = list_payload(max(1, args.limit))
            if args.format == "json":
                print(json.dumps(entries, indent=2, ensure_ascii=False))
            else:
                print(render_list(entries), end="")
            return 0
        if args.command == "use":
            folder = args.folder.expanduser().resolve()
            if not folder.is_dir():
                raise PlanError(f"not an orchestration folder: {folder}")
            set_current(folder)
            print(json.dumps({"current": str(folder)}, indent=2))
            return 0
        if args.command == "note":
            print(json.dumps(add_note(resolve_folder(args.into), args.text, args.kind), indent=2, ensure_ascii=False))
            return 0
        if args.command == "mode":
            if args.action != "on" and (args.goal or args.care or args.rule or args.clear_rules):
                raise PlanError("--goal, --care and --rule go with mode on")
            payload = mode_payload(
                args.action, args.cwd, args.goal, args.care, args.rule, args.clear_rules, args.everywhere
            )
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        if args.command == "hook":
            try:
                write_utf8(hook_output(hook_stdin()))
            except Exception:  # Even an unreadable stdin must leave the prompt unblocked.
                pass
            return 0
        if args.command == "spend":
            payload = spend_payload(args.transcript, args.session)
            print(json.dumps(payload, indent=2) if args.json else session_spend_text(payload), end="\n" if args.json else "")
            return 0
        if args.command == "stop":
            print(json.dumps(stop_payload(resolve_folder(args.folder)), indent=2))
            return 0
        if args.command == "clean":
            print(json.dumps(clean_payload(args.older_than, args.yes), indent=2))
            return 0
        if args.command == "budget":
            updates = {
                key: value
                for key, value in (
                    ("maxCalls", args.max_calls),
                    ("maxReportedCostUsd", args.max_reported_cost_usd),
                    ("maxReportedTokens", args.max_reported_tokens),
                )
                if value is not None
            }
            if args.clear and updates:
                raise PlanError("pass --clear or new limits, not both")
            print(json.dumps(budget_payload(resolve_folder(args.folder), updates, args.clear), indent=2))
            return 0
        if args.command == "mark":
            if len(args.target) not in (2, 3) or args.target[-1] not in MARKS:
                raise PlanError(f"usage: mark [FOLDER] WORKER {{{','.join(MARKS)}}}")
            folder = resolve_folder(Path(args.target[0]) if len(args.target) == 3 else None)
            entry = mark_payload(folder, args.target[-2], args.target[-1], args.why)
            print(json.dumps(entry, indent=2, ensure_ascii=False))
            return 0
        if args.command == "scaffold":
            plan = scaffold_plan(args.strategy, args.workers, args.cwd, args.provider)
            if args.write:
                atomic_write_json(args.write, plan)
            print(json.dumps(plan, indent=2))
            return 0
        if args.command == "policy":
            policy_path = (args.file or default_policy_path()).expanduser().resolve()
            policy = update_policy(args, policy_path)
            print(json.dumps({"path": str(policy_path), "policy": policy}, indent=2))
            return 0
        if args.command == "validate":
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            refresh_usage(policy_path)
            plan = validate_plan(
                read_json(args.plan),
                args.plan.resolve(),
                load_policy(policy_path),
                args.strategy,
                policy_path,
                allow_strong=args.allow_strong,
            )
            summary = {
                "valid": True,
                "strategy": plan["strategy"],
                "requestedStrategy": plan["requestedStrategy"],
                "maxConcurrent": plan["maxConcurrent"],
                "budget": plan["budget"],
                "policyPath": str(policy_path),
                "warnings": plan_warnings(plan, advisory_usage(policy_path)),
                "workers": [
                    {
                        "id": worker["id"],
                        "provider": worker["provider"],
                        "requestedProvider": worker["requestedProvider"],
                        "mode": worker["mode"],
                        "isolate": worker["isolate"],
                    }
                    for worker in plan["workers"]
                ],
            }
            print(json.dumps(summary, indent=2))
            return 0
        if args.command in ("dry-run", "plan-view"):
            policy_path = (args.policy or default_policy_path()).expanduser().resolve()
            refresh_usage(policy_path)
            raw = read_json(args.plan)
            raw["allowConserved"] = list(dict.fromkeys([*validate_provider_list(
                raw.get("allowConserved", []), "plan.allowConserved", allow_empty=True), *args.allow_provider]))
            if args.refresh_codex:
                refresh_wave_codex(raw, policy_path, force=True)
            plan = validate_plan(
                raw,
                args.plan.resolve(),
                load_policy(policy_path),
                args.strategy,
                policy_path,
                allow_strong=args.allow_strong,
            )
            plan["workers"] = apply_quota_failover(plan["workers"], plan["policy"], policy_path)
            preview = plan_payload(plan, args.plan.resolve(), policy_path)
            if args.command == "plan-view" or args.brief:
                print(render_plan_view(preview, usage_payload(policy_path, refresh=False), getattr(args, "master", None)), end="")
                return 0
            if args.write:
                atomic_write_json(args.write, preview)
            print(
                json.dumps(
                    preview,
                    indent=2,
                    ensure_ascii=False,
                )
            )
            return 0
        policy_path = (args.policy or default_policy_path()).expanduser().resolve()
        run_dir = args.run_dir
        if args.into:
            if run_dir is not None:
                raise PlanError("pass --run-dir or --in, not both")
            raw = read_json(args.plan)
            folder = resolve_folder(None if args.into == "current" else Path(args.into))
            run_dir = next_wave_dir(folder, raw.get("phase") if isinstance(raw, dict) else None)
        elif run_dir is None and not args._background:
            raw = read_json(args.plan)
            phase = raw.get("phase") if isinstance(raw, dict) else None
            current = current_orchestration()
            if current is not None:
                run_dir = next_wave_dir(current, phase)
            else:
                matched = matching_orchestration(raw, args.plan)
                if matched is not None:
                    set_current(matched)
                    run_dir = next_wave_dir(matched, phase)
                    print(
                        f"reusing orchestration {matched}; run 'use <folder>' to pick another",
                        file=sys.stderr,
                    )
                else:
                    print(
                        "warning: no current orchestration matches; writing wave to a temp folder "
                        "(report/status of orchestrations will not see this wave). Run 'new' or 'use' first.",
                        file=sys.stderr,
                    )
        wave_raw = read_json(args.plan)
        wave_raw["allowConserved"] = list(dict.fromkeys([*validate_provider_list(
            wave_raw.get("allowConserved", []), "plan.allowConserved", allow_empty=True), *args.allow_provider]))
        if args.refresh_codex:
            refresh_wave_codex(wave_raw, policy_path, force=True)
        if args.detach:
            print(json.dumps(detach_run(args.plan, run_dir, policy_path, args.strategy, args.allow_low_quota,
                                        allow_strong=args.allow_strong, raw_plan=wave_raw)))
            return 0
        if args._background and sys.stdin.buffer.read(1) != b"1":
            raise PlanError("detached launcher exited before preparing the run")
        request = read_json(args.fix_request) if args.fix_request else {}
        return run_batch(args.plan, run_dir, policy_path, args.strategy, args._background, args.allow_low_quota,
                         allow_strong=args.allow_strong, brief=args.brief, raw_plan=request.get("plan", wave_raw),
                         reuse_worktrees=request.get("reuseWorktrees"))
    except QuotaRefusal as error:
        print(f"error: {error}", file=sys.stderr)
        return QUOTA_REFUSAL_EXIT
    except PlanError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
