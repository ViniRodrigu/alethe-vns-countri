# Batch operations

Read this reference when creating a plan, setting a budget, inspecting outcomes, reporting on a
run, carrying dirty state into a worktree, or cleaning up.

## Run the helper

Use Python 3.9 or newer. On Windows, prefer `py -3` when `python` is not on `PATH`.

```text
python scripts/orchestrate.py probe
python scripts/orchestrate.py doctor
python scripts/orchestrate.py strategies
python scripts/orchestrate.py policy show
python scripts/orchestrate.py playbook --pick
python scripts/orchestrate.py playbook scout-then-build
python scripts/orchestrate.py usage
python scripts/orchestrate.py spend [--transcript PATH] [--session ID] [--json]
python scripts/orchestrate.py roles [--write] [--plan-ends provider=YYYY-MM-DD]
python scripts/orchestrate.py models
python scripts/orchestrate.py scaffold research --workers 3 --cwd .
python scripts/orchestrate.py validate <plan.json>
python scripts/orchestrate.py dry-run <plan.json>
python scripts/orchestrate.py dry-run <plan.json> --write <preview.json>
python scripts/orchestrate.py plan-view <plan.json> [--master TEXT]
python scripts/orchestrate.py new "Rename the login helper" --playbook scout-then-build --why "..."
python scripts/orchestrate.py run <plan.json> --in current --detach
python scripts/orchestrate.py run <plan.json> --brief
python scripts/orchestrate.py fix <worker-id> --notes <text | @file> [--run <folder>] [--provider <name|auto>] [--allow-path <pattern>] [--detach] [--brief]
python scripts/orchestrate.py wait --timeout 60 --brief
python scripts/orchestrate.py wait --run-dir <folder> --timeout 60
python scripts/orchestrate.py budget --max-calls 8 --max-reported-cost-usd 2
python scripts/orchestrate.py note "review: the diff was three lines" --kind skip
python scripts/orchestrate.py status
python scripts/orchestrate.py stop
python scripts/orchestrate.py mark <worker> used --why "merged as is"
python scripts/orchestrate.py report
python scripts/orchestrate.py report <folder> --format brief
python scripts/orchestrate.py report <folder> --format json --write <report.json>
python scripts/orchestrate.py list
python scripts/orchestrate.py use <folder>
```

`doctor` checks the environment before you promise anything: Python version, installed provider
executables and versions, whether each CLI is logged in (`loggedIn`, or `null` when it cannot
tell), whether the saved policy exists, parses, and carries a budget, and whether the user's
playbooks copy is valid. It also summarizes quota. Its `hints` explain what is missing.

Before `validate`, `dry-run` and each `run` wave, Alethe automatically refreshes installed
providers whose quota reading is missing or older than 15 minutes. Only one probe per provider
runs at a time, guarded by `alethe-usage.<provider>.probe.lock` beside the policy file. Set
`ALETHE_NO_REFRESH=1` to skip automatic probes; `doctor --no-refresh` does the same for that
diagnostic run.

Playbooks may set `budget.monthlyUsd` to per-provider dollar caps. Alethe tracks reported worker
costs in `alethe-spend.jsonl` beside the policy and blocks a provider at its cap only when
`alethe-prices.json` marks its billing as `api`. This ledger reflects API-reported billing only;
subscription quota is not capped by it.

`scaffold` prints a starter plan for a runner strategy so a plan never has to be written from memory.
Worker tasks come back as TODO placeholders to replace, `parallel` workers already carry
`isolate: true`, and `rescue` requires `--provider` because a resumed session belongs to one
CLI. Pass `--write <path>` to save it instead of printing.

`dry-run` validates the plan and explains what a run would do — resolved runner strategy and why,
effective provider per worker, concurrency, estimated prompt tokens, the effective budget, and
`listPriceEstimateUsd`, labeled as an estimate, without starting a worker or creating a worktree.
Run it before any runner strategy you did not pick yourself.

`validate` and `dry-run` also print `warnings` about money and safety before anything is spent: a
cost limit that some providers cannot see, a worker on its CLI's default model, several writers
with briefs so short that each worker's startup costs more than the work, Kimi read-only work, a
brief that mentions MCP while servers are off, and a writer in a checkout that already has
uncommitted changes. `dry-run` also warns per worker on a low provider. Fix warnings or say why
they do not apply. An effort alone does not pin a model; default-model warnings still apply.

## Lead session spend

`spend` reads Claude Code transcripts locally from `$CLAUDE_CONFIG_DIR/projects/<cwd-slug>`
(default config: `~/.claude`); the slug replaces each non-alphanumeric character in the absolute
cwd with `-`. Without flags it first tries `<CLAUDE_CODE_SESSION_ID>.jsonl` when set, falling
back to the latest modified `*.jsonl` if absent or missing. `--session ID` selects that session
in the same folder; `--transcript PATH` selects a file directly. `--json` exposes
per-model and total input, output, cache-read and cache-write tokens, cache-read share of input,
response counts, first/last timestamps, and USD list-price estimates for lead and delegated work.
Sidechain responses and `<session>/subagents/*.jsonl` are delegated. Response ids are deduplicated
across files; malformed complete lines are skipped and unfinished lines retried. Unknown model
prices stay unknown. Subscription estimates are a yardstick, not a per-token bill.

Incremental totals, response ids and hook throttles live under `orchestrations/passive/`
(`ALETHE_ORCHESTRATE_HOME` overrides the parent). Appends read only new complete lines;
truncation, replacement or a changed boundary rebuild totals. Original transcripts stay read-only.
Delete a session's cache to force a full recount and a new first-prompt brief. Hooks stay silent
on errors and in workers; explicit non-passive reminders remain prompt-only. Both plugin hooks
start through the small, stdlib-only `scripts/hook.py` wrapper with `python -S` to skip site
initialization, importing the runner only when needed. On
`PostToolUse`, a cached `checkEveryMinutes` interval gates the full check: spend-step and quota
transitions wait until the timed check is due. `UserPromptSubmit` still checks spend and quota on
every prompt. A changed interval takes effect after the next full check; `orchestrate.py hook`
remains available with its original full-check behavior.

## Quota and model prices

Before each wave run `usage`. It reads Claude quota from each worker's `rate_limit_event` (only
as fresh as the last Claude worker) and Codex quota freshly from its own session files, without
Alethe. `usage --refresh-claude` reads Claude now with a one-line Haiku call, for when Claude's
reading is missing or stale. `alethe-usage.json` next to the policy caches the readings and the
per-wave samples behind `dry-run`'s `quotaForecast`. Each provider/window has `usedPercent`,
`resetsAt`, `ageMinutes`, `low` (>= the active `quota.criticalThreshold`), `blocked`
(>= `quota.stopAt`), `stale` (>30 minutes), and `reset`. `status` and `doctor` summarize it. Treat
missing or stale readings as unknown and tell the user when they are stale; see
[playbooks.md](playbooks.md) for routing rules and the forecast.

`run` and `run --detach` exit with code 3 and an error naming the provider, window, percent and reset time
when a worker's provider is blocked (a run whose workers were all skipped for quota also exits 3), and a running wave skips its queued workers on a provider
that crosses the line, with `failureKind: quota_low`. Ask the user, as the skill's "Watch the
quota" section says, before passing `--allow-low-quota`.

`models` lists each provider's models with price, relative `low`/`mid`/`high` rank, `asOf`, and
`stale` (>60 days) or `missing` flags. The bundled `prices.json` records USD per 1M tokens, with
an official `source` and `asOf` on every entry. A user copy, `alethe-prices.json` next to the
policy, overrides bundled entries and holds `billing: {<provider>: "subscription" | "api"}`.

When the plan needs a model whose price is missing or stale, the lead looks it up only on the
vendor's official pricing page, tells the user, and writes the verified entry, `source` URL and
`asOf` date into `alethe-prices.json`, preserving other entries and billing choices. Never guess
or fill an unavailable price. Say it is unknown if the vendor does not publish it.

With subscription billing, quota percent is what is spent; with API billing, the price is.
`dry-run` uses the table for `listPriceEstimateUsd`, an estimate rather than reported spend or a
subscription bill. The report continues to show only metrics the CLIs reported.

## Handoff when a provider runs out mid-unit

Only a `rate_limited` failure in a `mode: "write"` unit creates a handoff. The next provider
receives a continuation brief with the previous provider and reason, touched paths from
`status.txt`, the prior diff when it is at most 200 KB, and the tail of `result.md`. Oversized
diffs are omitted with an instruction to read `git diff`. The package is saved as
`workers/<id>.handoff-N.json`; the previous attempt stays in
`workers/<id>.attempt-N-<provider>`.

For an isolated unit, the next provider reuses the same worktree, so untracked partial files remain
available. If that continued attempt fails its acceptance check, the runner preserves it as
`workers/<id>.attempt-N-<provider>-continued`, resets and cleans the worktree to the unit starting
commit, then retries once on the same provider with a clean restart brief. No second clean restart
is made. `quota_low`, read-only units and other failures do not create handoffs. Handoff read or
reset errors are recorded as `handoffError` and fall back to the existing failover behavior.

## The current orchestration

`new "<title>"` (or `new --title "<title>"`) creates an orchestration folder under `orchestrations/` next to the saved policy
(`ALETHE_ORCHESTRATE_HOME` overrides it), saves the title, playbook, why and lead in
`orchestration.json`, and makes it current. `--lead provider:model` names the CLI and model that
plan and write the prompts; without it the runner records Claude Code when it runs inside one, with
no model, since Claude Code does not expose it. `report` and `status` show the lead. `run <plan> --in current` adds the next wave as
`<NN>-<phase>`, so `report` reads every wave together.

Start every wave with `run <plan> --in current --detach`; it returns at once. Then call
`wait [--timeout N]` until `done` is true. Each wait blocks until the wave ends or its timeout
(at most 540 seconds per call; a longer total loops in 540-second waits), and returns status plus
`done`. `wait --run-dir <folder>` is the same as the folder argument. Choose a timeout within the shell tool's
limit. In Claude Code the shell tool's background mode is an alternative. Never run a wave in
the foreground of a shell tool with a short timeout. Interrupted runners are detected; inspect
`status` before attempting recovery.

`report`, `status`, `budget`, `note`, `stop` and `mark` act on the current orchestration when no
folder is given. The current one is the folder `new` created, the one `use <folder>` picked, or
the last folder a `run` wrote to: the parent of `--run-dir`, or the run itself when the runner
picked a temporary directory. `list` shows recent orchestrations with their waves and spend, and
marks the current one with `*`.
`CLAUDE_CODE_SESSION_ID` (or `ALETHE_SESSION` when absent) uses `current/<safe-session>.json` with no global fallback; `use` selects that session's pointer, while no id keeps global `current.json`.

`--run-dir <empty-directory>` still works when a fixed location is useful; give each wave its own
folder inside one parent, such as `<folder>/01-explore` and `<folder>/02-build`. Without either
flag the runner creates a unique directory under the operating system's temporary directory.

## Staying on

`mode on [--goal save|balanced|max|freestyle] [--care careful] [--rule TEXT]... [--cwd DIR]` keeps
orchestration on for the repository that holds `--cwd` (or that folder outside git), saved in
`modes.json` next to the orchestrations. Calling it again changes only the flags given; rules add
up to 8, and `--clear-rules` drops them. `mode show` prints the mode, and `mode off` removes it. A
mode with no prompt for 12 hours is dropped.

`mode on --everywhere` applies in every project for 30 days from the last time it was set.
`mode show` reports `expiresAt`, and setting the mode again renews it. Legacy everywhere modes
count from a valid `since`, or from their first read when missing/invalid, then persist the expiry.
After expiry the built-in passive default applies again; passive itself never expires. `mode off`
inside a project then turns it off there only (listed under `offIn` in `modes.json`), `mode on`
there brings it back, and `mode off --everywhere` removes the default and those exceptions. A
project mode always wins over the default. `mode show` says which one applies, as `source`.
Rules are validated on both write and read: at most 8 strings of 300 characters, with C0/C1
controls removed and invalid or overlong entries dropped when reading. Invalid goal/care values
fall back to `balanced`/`normal`; invalid project `seenAt` values expire that override.

`hook` reads an agent hook's JSON from stdin and prints a one-paragraph reminder of the goal, care
level and rules when the hook's `cwd` is inside a project with a mode on, and nothing otherwise.
It never fails. The Claude Code plugin runs it on every prompt (`hooks/hooks.json`). Under goal
`freestyle` the reminder asks for no orchestration at all: the lead works as usual, watches quota,
and offers one-line suggestions for cheaper routes.

## Changing course

`note "<text>" [--kind change|skip|add|switch|lead]` appends a line to `journal.jsonl` in the
orchestration folder. The report lists them under "Changes to the plan" with the time, and
`status` shows the count and the latest one. Record a skipped or added phase, a switched playbook,
a move to freeform waves, or a step the lead did itself, with the reason.

`stop` writes a `stop` file into every running wave of the orchestration. Each running worker's
process tree ends within a few seconds with status `stopped`, workers still queued are skipped
with `failureKind: stopped`, and the wave ends as `stopped`. It also kills leftover worker
processes after a runner was interrupted. Results that finished before stay.

If Python is unavailable, do not install it without permission. Use the command shapes in
`references/providers.md` with the host's native background-process facility and reproduce the
same deadlines and result checks.

## Minimal plan

```json
{
  "version": 1,
  "title": "Add the export API",
  "playbook": "plan-big-execute-small",
  "phase": "build",
  "why": "Two independent units: one writer for the API and one read-only UI review.",
  "strategy": "balanced",
  "workers": [
    {
      "id": "api",
      "why": "writer for src/api on the standard tier",
      "provider": "auto",
      "mode": "write",
      "cwd": "C:\\work\\project",
      "isolate": true,
      "task": "Implement the API unit. Own src/api and tests/api only."
    },
    {
      "id": "ui-review",
      "provider": "agy",
      "mode": "read-only",
      "cwd": "C:\\work\\project",
      "task": "Review the UI state flow. Return findings with file and line evidence."
    }
  ]
}
```

Use `taskFile` instead of `task` for a long instruction. Relative `cwd` and `taskFile` values are
resolved from the plan file's directory.

`title`, `why`, `playbook`, `phase` and each worker's `why` are optional notes for the report and
never reach the workers. Keep them to one line: `title` up to 120 characters, the plan's `why` up
to 500, and a worker's `why` up to 300.

A worker may declare `tier: cheap`, `standard` or `strong` to use the playbooks and active
profile's model for its provider (legacy policy overrides still win), instead of pinning `model`
or `effort` (see [routing.md](routing.md)). Tiers compose with `provider: auto`; explicit models do not.

Codex and Claude workers start without MCP servers; set `mcp: true` on a worker whose brief needs
one. `idleTimeoutSeconds` (5 to 86400) stops a worker that prints nothing for that long, which
catches a CLI waiting on a prompt nobody will answer; leave it unset for checks that run quietly.

`provider: auto` uses the saved provider order and conservation preferences. Name a provider when
the user requested it, a model or effort belongs to it, or a session is being resumed. The legacy
`preset` field is still accepted, but new plans use `strategy`.

`--strategy` is a one-run override. Its precedence is command line, plan, saved policy, then
`auto`; it never changes the saved default.

## Execution budget

A plan may carry an optional `budget` object; every field is optional and absent means unlimited:

```json
{
  "version": 1,
  "budget": {
    "maxCalls": 4,
    "maxWallSeconds": 1800,
    "maxEstimatedPromptTokens": 60000,
    "maxReportedCostUsd": 2.5,
    "maxReportedTokens": 400000
  },
  "workers": []
}
```

- `maxCalls` caps how many worker processes the run may start. A worker refused by a budget gate
  finishes with status `skipped` and counts as unsuccessful.
- `maxWallSeconds` caps the whole batch clock; each worker's effective timeout is the smaller of
  its own `timeoutSeconds` and the remaining wall time.
- `maxEstimatedPromptTokens` is checked at validation time against the summed prompt-only
  estimate (chars/4), so `validate`, `dry-run`, and `run` all reject an over-budget plan before
  anything starts. Provider-side context such as repository reads is additional and not included.
- `maxReportedCostUsd` gates later workers on the cost earlier workers actually reported. Only
  Claude reports cost, so this limit cannot see Codex, Agy, Kimi or custom workers. Each Claude
  worker also gets the part of it that is left as `--max-budget-usd` when the installed CLI
  supports that flag, split across concurrent workers, so Claude stops a worker that spends its
  share. Without the flag, only the gate for later workers applies. The runner does not start a
  Claude worker when less than $0.01 is left for it.
- `maxReportedTokens` gates later workers on the tokens earlier workers reported. Codex, Claude
  and Agy report tokens, so this covers workers that report no cost. Cache reads are separate and
  excluded from this limit and the Value token split; cache writes still count.

Budget gates are checked when a worker is submitted. With `maxConcurrent` above one, workers
already running are not retroactively cancelled — the gates stop new work, they do not recall
in-flight work.

## Orchestration budget

A plan's budget covers one wave. `budget [folder]` sets limits for every wave of an
orchestration: `--max-calls`, `--max-reported-cost-usd` and
`--max-reported-tokens`. It saves them in `<folder>/budget.json`. Each run adds up what the earlier
waves in that folder used and refuses to start once a limit is spent; a wave that reaches a limit
part way stops starting workers. `budget` without limits shows them with the usage so far
and what remains, and `--clear` removes them. Waves are counted after they finish, so run one wave
at a time in a folder.

The saved policy can hold the same fields as defaults (`policy set --max-calls 4`); a plan
overrides them field by field. When Alethe is installed, its Orchestration preferences own the
backend, default runner strategy, provider switching, conserved provider and concurrency, and put the
preferred provider first in the saved order; budgets, legacy `policy.modelTiers` overrides and
the rest of the order stay as `policy set` left them. New tiers belong in the playbooks copy.

`state.json` records the effective `budget` and a `budgetUsage` block with `calls`,
`wallSeconds`, `reportedCostUsd`, and `reportedTokens`; the `reported*` fields are `null` when no
worker reported the corresponding metric.

## Output layout

```text
<folder>/
|-- budget.json           from budget, optional
`-- <NN>-<phase>/         one run
    |-- state.json
    |-- plan.json
    `-- workers/
        `-- <id>/
            |-- prompt.txt
            |-- stdout.log
            |-- stderr.log
            |-- result.md
            |-- outcome.json
            |-- status.txt
            |-- diff.patch
            |-- review.diff   from reviewDiff, optional
            `-- mark.json  from mark, optional
```

`state.json` is the compact batch view. While a worker runs, its entry shows `outputBytes` and
`idleSeconds`, so a watcher can tell a busy worker from a stuck one. A worker succeeds only when it
exits before its deadline, its declared structured output parses, and a non-empty final result can
be extracted. Raw stdout and stderr are diagnostic artifacts, not final answers.

## What a worker reports

Besides its status, error, session, metrics and diff, `outcome.json` carries:

- `workerStatus` and `workerSummary`: the `STATUS:` and `SUMMARY:` lines the contract asks for.
  `DONE_WITH_CONCERNS`, `BLOCKED` and `NEEDS_CONTEXT` reach the report's "Left to do" even when the
  process succeeded.
- `verdict`: a `VERDICT:` line of `PASS`, `FAIL` or `NOT_PROVEN`, which validator briefs ask for
  (see [briefs.md](briefs.md)).
- `failureKind`: `rate_limited`, `auth_required`, `not_installed`, `timed_out`, `stalled`, `budget`,
  `budget_exceeded`, `invalid_output`, `no_result`, `acceptance_failed`, `scope_violation`, `environment`,
  `read_only_violation` or `error`, read from the error and the end of
  the logs. `resetHint` keeps a reset time the CLI printed.
- `permissionDenials` and `billedModels`: the tools Claude refused and the models it billed.
- `readOnlyViolation` and `touchedFiles`: whether a read-only worker in a checkout changed it,
  compared with git before and after. `null` means it could not be told, for example because a
  writer shared the checkout at the same time.
- `dirtyBefore`: for a writer in the main checkout, the paths that already had changes when it
  started; its `diff.patch` includes them.
- `costCapUsd`, `diffError` and `sharedCheckoutWith`.
- `scopeViolations` and `acceptance`: see "Operator guards" below.
- `environmentIssue`: the first log or result line showing a missing or denied program, and
  `revertedFiles`: what the runner undid after a read-only worker wrote (empty in a shared checkout).
  `readOnlyWrites` lists the changed paths that were clean when the worker started, including
  changes left in a shared checkout.

## Reviewing a diff without a shell

A `mode: read-only` worker can carry `reviewDiff`, so that the reviewer does not have to run git.
It works for every provider and is recommended for Antigravity reviewers, which cannot run shell
commands headless (`permission_denied`).

```json
{
  "id": "review", "provider": "agy", "mode": "read-only", "cwd": ".",
  "reviewDiff": { "base": "main", "paths": ["src/api"] },
  "task": "Review the diff below. Return findings with file and line evidence."
}
```

- `base` (required): a git ref, without spaces and not starting with `-`.
- `paths` (optional): paths relative to the worker's `cwd`, taken literally (no globs).

Just before the worker starts, the runner runs `git diff <base> -- <paths>` and its `--stat` in the
worker's `cwd` and appends both to the prompt under `## Diff under review`. Committed and
uncommitted changes against `base` are included; untracked files are not. The full diff is saved
as `review.diff` in the worker folder. The prompt holds at most 150000 characters of it and says
when it was truncated. A prompt passed as a command-line argument (Antigravity, Kimi, custom with
`promptTransport: argument`) is cut shorter to fit the operating system, 30000 characters in all on
Windows, and names the `review.diff` file; split a large review by `paths` there. If git
fails, for example on an unknown ref, the unit fails with `failureKind: error` before any provider
call. The attached diff is not counted in `maxEstimatedPromptTokens`.

## Graphify code map

When a worker's repository root (`cwd`) contains `graphify-out/graph.json`, the runner appends a
`## Code map` section to its prompt instructing it to query the knowledge graph
(`graphify query "<question>"`, `graphify explain "<name>"`, or `graphify path "<A>" "<B>"`) before
broad searches or reading many files. The hint is skipped when the task already mentions
`graphify` or for read-only Antigravity workers (which cannot run shell commands). For Antigravity
writers, `graphify` is automatically added to the commands allowed headless.

## Operator guards

A write worker with `isolate: true` can carry `allowedPaths`, `forbiddenPaths` and `acceptance`.
Patterns are relative to the checkout root and work like `.gitignore`: `**` spans folders, `*`
stays in one, a pattern without `/` matches at any depth and a trailing `/` means the whole folder.

The runner snapshots the worktree after seeding and again when the worker exits. Each changed path
is checked in order: a junk name (drive letter glued to a name, a reserved character, or the
U+F000 stand-ins that Cygwin, MSYS and WSL write), then `forbiddenPaths`, then frozen paths (an
existing file under `database/migrations/` or `migrations/`; new files there are fine), then
`allowedPaths`. Without `forbiddenPaths`, the defaults are `.env`, `.env.*`, PHPUnit config,
`tests/TestCase.php`, `composer.json`, `package.json`, `pyproject.toml`, `.gitignore`,
`.gitattributes` and lockfiles, minus any of them that `allowedPaths` names literally. An explicit
`forbiddenPaths` replaces the defaults and the frozen paths; `[]` turns both off.

Any violation sets `failureKind: scope_violation`, lists up to 50 `{path, reason}` entries in
`scopeViolations`, and skips acceptance. Otherwise, if the worker succeeded, the runner executes
`acceptance` in the worker's `cwd` (or its `cwd` subfolder) with no shell and the lead's
environment, for up to `timeoutSeconds` (600 by default). Its output goes to `acceptance.log`, and
`acceptance` in `outcome.json` records `command`, `exitCode`, `timedOut`, `durationSeconds`,
`passed`, `logPath` and the last 4000 characters in `tail`. A failure sets
`failureKind: acceptance_failed`, even when the worker said `STATUS: DONE`. A worker's sandbox may
lack the interpreter (Codex reported "Python 3 unavailable"); then the worker cannot run its own
tests, so the `acceptance` command is the only verification and must be set.

By default (`acceptanceRetries: 1`, range `0` to `3`; `0` disables), when an isolated `write`
worker fails `acceptance` (except `continued` handoff attempts, which clean-restart, and
`freeProposal` units, which keep their own escalation), the runner moves its folder aside as
`workers/<id>.attempt-<n>-<provider>-fix`, reuses the same worktree without resetting it, and runs
one automatic fix turn on the same provider and model with the acceptance command and
`acceptance.tail` in the brief. Each fix turn counts against `budget.maxCalls` and appends
`{"from": provider, "to": provider, "reason": "acceptance failed; fix turn <k>", "fix": true, "at": ...}`
to `failover` in `outcome.json` and `state.json` for the report.

`acceptance.prepare` is for changes a worker's sandbox cannot make, such as running a formatter
before a `--test` check. It takes up to 3 `{command, args, timeoutSeconds}` objects (300 seconds by
default, 1 to 3600), validated like the acceptance command. They run only for isolated `write`
units that succeeded, in order, right before `acceptance` (fix turns included), in the same folder
and environment. Their combined output goes to `prepare.log`, and `prepare` in `outcome.json` lists
`command`, `exitCode` and `timedOut` for each (plus `error` when it could not start). A failure or
timeout does not stop acceptance. Files they change are part of the unit's diff, and the scope check
runs after them, so they must stay inside `allowedPaths`. A worker that is already out of scope
gets no prepare command.

```json
"acceptance": {
  "command": "php", "args": ["vendor/bin/pint", "--test"],
  "prepare": [{ "command": "php", "args": ["vendor/bin/pint"] }]
}
```

```json
{
  "id": "fixtures", "provider": "custom", "mode": "write", "isolate": true, "cwd": ".",
  "command": "python", "args": ["C:/path/to/worker.py"],
  "allowedPaths": ["database/factories/**", "tests/Fixtures/**"],
  "acceptance": { "command": "php", "args": ["artisan", "test", "--filter", "InvoiceFactoryTest"] },
  "taskFile": "fixtures.md"
}
```

The state records both `strategy` and `requestedStrategy`; they differ when `auto` resolves to a
concrete runner strategy. Validation also reports `requestedProvider` next to the effective
provider when automatic switching occurred.

An overall status is:

- `done`: every worker succeeded
- `partial`: at least one succeeded and at least one failed or timed out
- `failed`: none succeeded
- `stopped`: stopped by request
- `cancelled`: cancelled before completion
- `interrupted`: the runner ended before the wave completed

`plan.json` is the resolved plan, saved when the run starts: the notes, the runner strategy and why it
was chosen, and each worker's provider, model, effort and routing reasons. It never holds task
text; each worker's `prompt.txt` does.

## Report

`report` reads a run directory, or a folder holding one run directory per wave, and explains the
orchestration: what each worker did and why, where it ran, how long it took, the tokens and cost
its CLI reported, and what is left to review. Without a path it prefers the current orchestration;
only when none is selected does it fall back to the latest temporary run. Markdown is the default;
`--format brief` prints a compact plain-text wave summary (one line per worker, diff stats,
acceptance pass/fail, and the run folder path), which is recommended for the lead after each wave
via `run --brief`, `wait --brief`, or `report --format brief`. `--format json` returns the full
data for tools, and `--write <file>` also saves it.

The report never estimates. Claude Code reports tokens and a cost at API prices, Codex reports
tokens only, and other CLIs report whatever their output carries, often nothing; the report says
which ones reported nothing instead of guessing. On a subscription, Claude's figure is what the
work would have cost through the API, while the work itself counted against plan limits. "Lead
context" compares the transcripts that stayed on disk with the results the lead reads.

"Left to do" also lists workers that succeeded but said they were blocked or had concerns, got a
FAIL or NOT_PROVEN verdict, wrote while read-only, or had tool calls denied, each with what to do
next. With a folder budget, the report adds what every wave used against it.

`--format html` writes the same report as one offline page, `report.html` in the orchestration
folder (or the latest run, or `--write <file>`), and opens it; `--no-open` only writes it. The page
shows the totals in one line, a routing map from each wave through the lead to the providers it
used, where line width and percent follow each provider's share of reported tokens, the plan
changes, a worker table whose rows open their details, and what is left to do. It embeds the JSON
report and adds nothing to it.

`mark [folder] <worker> used|partial|discarded [--why TEXT]` records whether you kept a worker's
result. Once any result is marked, the report adds a **Value** line that splits the reported cost
and tokens between results used, partly used and discarded, and lists the ones still unmarked.
Cache reads are reported separately and excluded from the Value token split. Reported cost keeps
what the CLI supplied, including any cache charges; it is never recalculated from the price table.

`status [folder]` prints a few lines: the waves and how they ended, what was spent, the changes
to the plan, the folder budget, what needs attention, open worktrees, unmarked results and a quota
summary. Run it first after compaction or in a new session, instead of reading the runs again.

## Worktrees and dirty state

`isolate: true` creates a detached worktree under `.alethe/worktrees/`. It is allowed only for a
writer and is never removed automatically. Unless the repository already ignores that folder, the
runner adds `/.alethe/worktrees/` to the local `.git/info/exclude`, which is never committed, so
worktrees stay out of `git status`.

Worktrees start from `HEAD`. To carry necessary uncommitted state, list only repository-relative
paths in `seedPaths`. The runner applies tracked diffs and copies explicitly listed untracked files.
Symlinked seed paths are rejected so an isolated worker cannot reach back into the main checkout.
The runner never stashes or commits the main checkout and never copies the whole dirty repository.

After completion, inspect `status.txt` and `diff.patch`. Apply or reproduce reviewed changes in the
main checkout, run combined validation there, and remove the worktree only after every useful
change has been handled.

### Worktree recipe (`.alethe/worktree.json`)

A repository may place `.alethe/worktree.json` at its main checkout root to configure isolated
worktrees across plans:

```json
{
  "seedPaths": ["vendor", ".env"],
  "setup": [
    { "command": "php", "args": ["artisan", "package:discover"], "timeoutSeconds": 300 }
  ]
}
```

- `seedPaths`: repository-relative paths merged and deduplicated with the worker's own `seedPaths`.
- `setup`: up to 5 `{command, args, timeoutSeconds}` commands (default 300 seconds, 1 to 3600) run
  in the new worktree, in order, after seeding and before the worker starts (and before
  `allowedPaths` snapshotting). Output goes to `worktree-setup.log` in the worker folder, and each
  step's result (`command`, `exitCode`, `timedOut`, and `error` if it could not start) is recorded
  in `worktreeSetup` in `outcome.json`; a failure does not stop the worker.
- Missing file is a no-op; invalid JSON or schema fails `validate` and `dry-run` naming the file.
  When a recipe applies, `validate` and `dry-run` report `worktree recipe .alethe/worktree.json: N seed paths, M setup commands`.
- Set `"worktreeRecipe": false` on a worker to ignore the recipe for that worker.
- The recipe comes from the repository, so its `setup` commands run only when the saved policy trusts
  that file and content: `trust.worktreeRecipes` maps the recipe's absolute path to its SHA-256.
  Until then (or after the file changes), `validate` and `dry-run` list the commands and print the
  exact entry to add; `seedPaths` still apply. Setup runs without secret variables in the environment
  and its changes are not part of the worker's diff.

## Sending review findings back to a worker

When a reviewer or the lead finds problems in an isolated writer's diff, use `fix` instead of
having the lead edit code or write a new plan JSON:

```text
python scripts/orchestrate.py fix <worker-id> --notes <text | @file> [--run <folder>] [--provider <name|auto>] [--allow-path <pattern>] [--detach] [--brief]
```

It finds `<worker-id>` in `--run` (or the newest run that has it in the current orchestration,
then in any orchestration), verifies `mode: write` with `isolate: true` and an existing worktree, and runs a one-worker
`-fix<N>` wave reusing that worktree with the same `allowedPaths`, `forbiddenPaths`,
`acceptance` (and `prepare`), `tier`, `cwd`, `requires`, and `allowCommands`. By default it keeps
the original provider (or routes via `auto` when `spareLead` is on and that provider is the
lead's family) and prints the `--brief` summary. Pass `--notes @file` to read findings from a
UTF-8 file. `--allow-path` (repeatable) widens the unit's `allowedPaths` for this fix only, and
`--detach` starts the wave in the background and prints the run folder and the `wait` command.

A write unit of a `fix`-phase wave that no `acceptance` check ran for ends as `unverified`, not
`succeeded`; `fix` then exits 2.

## Failure and retry

Treat non-zero exit, timeout, invalid structured output, an error result, or an empty final answer
as failure. Read `error` and `failureKind`, then the tail of `stderr.log`. Retry once only when a
narrower task or corrected invocation addresses a specific cause:

- `rate_limited`: that provider is low for the rest of the orchestration. Ask the user whether to
  wait for the reset in `resetHint` or run the unit on another provider.
- `quota_low`: the provider reached `quota.stopAt` before the worker started; ask the same way.
- `auth_required` and `not_installed`: tell the user; another attempt will fail the same way.
- `timed_out` and `stalled`: resume the session with runner strategy `rescue`, or narrow the task.
- `budget` and `budget_exceeded`: raise the budget only when the user agrees.
- `acceptance_failed`: retry once with `acceptance.tail` pasted into a narrower brief; after a
  second failure, move the unit to a stronger provider.
- `scope_violation`: discard the worktree. Narrow the brief or `allowedPaths`, or move the unit.
- `environment` (or `environmentIssue` on a `BLOCKED` worker): a program is missing or denied where
  the worker runs, for example `'php' is not recognized` or `Access is denied` inside the Codex
  Windows sandbox. Another provider or a stronger tier fails the same way on the same machine, so
  fix the environment or move only this unit; keep the other units delegated. The runner records
  the provider and the `requires` entries it could not reach in `provider-limits.json`, next to
  the policy, and dry runs warn for seven days.
- `read_only_violation`: the checkout changed while a read-only worker ran. The runner saves
  tracked edits in `readonly-violation.patch` and new files under `readonly-violation/` for paths
  that were clean when it started, and lists them in `readOnlyWrites`. Read-only workers run in
  the shared checkout, where someone else may be editing, so the runner leaves the files as they
  are: check `readOnlyWrites` and undo with the saved patch only what the worker wrote.

A partial writer diff is untrusted until reviewed.

Do not erase main-checkout changes after a failed non-isolated writer; inspect ownership first.

## Delegação em dois níveis

A large, divisible write unit can use a sub-master to plan, delegate a bounded sub-wave, audit,
and consolidate into one verified result:

- **Fields:** set `"strategy": "delegate"` (`DELEGATE_STRATEGY`), `"mode": "write"`,
  `"isolate": true`, `"tier": "strong"`, and a per-unit `"budget"` with `"maxCalls"` (plus optional
  `"maxReportedTokens"`, `"maxWallSeconds"`, etc.). `resume` cannot be set on a `delegate` unit,
  and providers without resume capability (such as `custom`) fail validation with
  `delegate needs resume`.
- **Cycle:** on Turn 1, the sub-master writes `.alethe/subplan.json` (`SUBPLAN_FILE`) in its
  worktree and ends with `STATUS: DELEGATE`. The runner removes `.alethe/subplan.json` from the
  worktree and validates it with `validate_subplan`: children cannot use `strategy: delegate` or
  `tier: strong`, must have `isolate: true`, must keep `allowedPaths` inside the parent's, and
  have `cwd` forced to the sub-master's worktree. An invalid subplan returns to the sub-master once
  via resume; a second refusal marks the unit `failed`. At most one `DELEGATE` is allowed per unit;
  a second `STATUS: DELEGATE` during the audit turn is recorded as a `BLOCKED` part
  (`"pediu outra sub-onda"`). Children run in `workers/<id>/children/` with worktrees branched
  from the sub-master's worktree; accepted child patches are applied with `git apply --3way`
  (conflicts are reported to the audit prompt), and the sub-master is resumed (`tag="audit"`) with
  each child's status, acceptance, files, conflicts, and `SUMMARY:`.
- **Reserve:** `split_delegate_budget` reserves `1` call and `15%` (`AUDIT_RESERVE_FRACTION = 0.15`,
  `ceil(0.15 * x)`) of `maxReportedTokens` and `maxWallSeconds` for the audit turn. Children only
  see the remaining budget, and each child call is charged to the unit's `BudgetTracker`.
- **`partial` status:** after the parent unit's `acceptance` runs on the consolidated worktree, the
  unit is `succeeded` if acceptance passed with no `blockedParts` or failed children, `partial` if
  acceptance passed with remaining `BLOCKED:` parts or failed children, and `failed` if acceptance
  failed. Batch status treats `partial` as partial success rather than `done`.
- **Tree:** `report --format brief` indents children under the parent (`  ├ ` / `  └ `) with
  provider/model, status, acceptance, and tokens, and shows `(sub-mestre <tokens>)` on the parent
  line. `collect_run` and `--format json` expose `children` on the worker, provider totals include
  children, and `concerns` warns (`sub-master spent more than its children`) when the sub-master
  spends more tokens than all children combined.
- **`auditOf`:** a read-only reviewer in a follow-up wave (such as `review-then-audit`) can set
  `"auditOf": "<worker-id>"`. `build_report` links the runs in the same orchestration with
  `"auditedBy": "<run>/<id>"` on the executed worker and `"executedBy": "<run>/<id>"` on the
  auditor.
