# Changelog

The version is the integer in `skills/alethe/SKILL.md` under `metadata.version`.
Alethe installs and updates the skill by that number.

## 40

Fixes from real use (Sprint 3c CP5) and the Codex token drain diagnosis:

- Diagnosis: Codex workers ran tests 8-13 times per turn (cached input was 95% of Codex volume),
  the quota forecast under-projected waves 2.5-4x and ignored workers that died at the usage limit,
  and a stale Codex reading let a wave start that failed in 150 s.
- `fix`: inherits `acceptance` (plan, run plan, state, or outcome); a fix whose acceptance does not
  run is `unverified` (exit 2), not `succeeded`; finds the worker's run on its own; `--detach`;
  `--allow-path`; keeps `forbiddenPaths` and the original `baseCommit` across fixes and retries.
- Refusals exit non-zero; the `cwdRoots` error names the remedy (`policy set --trust-cwd-root`);
  the repository's own worktrees are trusted; read-only Claude reviewers run without plan mode.
- `red_only`: a writer that stops at TDD red (only test files changed, tests failing) is resumed once.
  Claude writers get `--allowedTools` for the acceptance command and project checks.
- Quota: `--refresh-codex` (and an automatic refresh before Codex waves, which never refuses a wave
  on a failed probe); forecast counts usage of failed workers and calibrates from observed percent
  deltas; runner invariant "run only affected tests, at most twice"; dry-run shows and checks the
  model; `--conserve-providers ""` clears the list; per-wave pin with `allowConserved` / `run --allow-provider`.
- `integrate <worker>`: regenerates and applies the worker's patch (only the fix delta for fix
  links), enforcing allowed, forbidden and frozen paths; `attach` copies files from outside the
  repository into `.alethe/attach/` with ancestor containment checks.
- `acceptance.lock` serializes acceptance runs on a shared resource; the report shows the whole fix chain.

## 39

Two-level delegation (`strategy: delegate`), `review-then-audit`, and review fixes:

- `strategy: delegate` with per-unit `budget` (`maxCalls` required; `mode: write`, `isolate: true`,
  `tier: strong`): the sub-master writes `.alethe/subplan.json` and ends with `STATUS: DELEGATE`,
  and the runner validates it with `validate_subplan` (no nested `delegate`, no `tier: strong`
  children, `isolate: true` required, `allowedPaths` bounded by parent, `cwd` forced to the
  sub-master's worktree; one retry on invalid subplan).
- Nested sub-wave in `workers/<id>/children/` charged to the unit's `BudgetTracker`, reserving 1
  call and 15% of `maxReportedTokens` and `maxWallSeconds` (`AUDIT_RESERVE_FRACTION`) for the
  `tag="audit"` resume turn; accepted child patches apply via `git apply --3way` with conflicts
  reported to the audit turn.
- Unit status `partial` when acceptance passes with `BLOCKED:` handoff lines or failed children;
  second `STATUS: DELEGATE` on audit becomes a `BLOCKED` part instead of launching another wave.
- Report tree in `report --format brief` (`  ├ ` / `  └ ` lines and `(sub-mestre <tokens>)`),
  `children` in JSON reports, provider totals including children, and `concerns` warning when the
  sub-master spends more tokens than its children combined.
- `review-then-audit` playbook role (cheap/standard `execute` writer + strong `audit` reader with
  `reviewDiff` and `auditOf`) and `executedBy`/`auditedBy` linking in `build_report`.
- Review fixes: `delegate needs resume` validation for providers without resume, `STOP_FILE` during
  a sub-wave stops cleanly with `stopped on request`, child patch conflicts surface in
  `audit-prompt.txt`, and sub-master vs. children token warnings.

## 38

Fixes from real use (CP3, Sprint 3c):

- A read-only Antigravity worker is told that shell is denied and not to stop after a denial; an
  agy read-only result with denied actions and no `STATUS:`/`SUMMARY:` is `incomplete`, not success.
- New failure kind `account_verification` (agy 403 "Verify your account"): the report says to verify
  the account in Antigravity, and it is not retried on the same provider.
- `attachments` worker field: files outside the checkout are copied into `.alethe-attachments/` of an
  isolated worktree (or inlined, within the prompt limits), limited to trusted roots and kept out
  of the diff; `validate` warns when a task cites an absolute path outside the checkout.
- `dry-run` and the quota line check Antigravity's third-party `3p-5h`/`3p-week` windows for
  non-Google models, as `run` already did.
- `run` without a current orchestration reuses the latest one with the same cwd or title instead of
  a temp folder, and a temp fallback never becomes the current orchestration.
- `finalize` (default on): an isolated write worker that ends without the handoff gets one short
  resume turn asking only for it; failures there never change the worker's status, and the turn is
  charged to the budget.
- Per-project worktree recipe `.alethe/worktree.json` (`seedPaths` and `setup` commands run before
  the worker), trusted per file and content hash in the policy, run without secrets in the
  environment and kept out of the worker's diff; `worktreeRecipe: false` turns it off.
- Write briefs ask to run formatters and linters only on changed files.

## 37

- `leadContextWarnTokens` (default 150000): the prompt hook says when the lead's conversation is
  that large, since every lead tool call re-reads it, and suggests `/compact` or a fresh session.
- `leadEditGuard` (`off`, `warn`, `ask`, `deny`): the lead's edits to code files in a git checkout
  are flagged or blocked so fixes go to workers; one-line edits, docs and scratch files pass.
- `orchestrate.py fix <worker-id> --notes "..."` sends review findings back to the worker in its
  own worktree with the same acceptance; a lead-family provider is rerouted when `spareLead` is on.

## 36

- `policy set --spare-lead on`: the lead's own family becomes the last resort for `provider: auto`
  and quota failover, so a Claude Code lead stops sending worker units to Claude while Antigravity
  or Codex have room; the agent guard then covers implementation subagents at any Claude quota.
- `run --brief`, `wait --brief` and `report --format brief` print one line per worker (status,
  acceptance, diff size, time, cost) instead of the full JSON, for the lead to read after a wave.
- Workers in a repository with `graphify-out/graph.json` get a short Code map hint to query the
  graph before broad searches; Antigravity writers may run `graphify` headless.
- SKILL.md: "Spare the lead" lists how the lead saves its own tokens (scouts, brief reports,
  reviewer workers with `reviewDiff`, one suite run per wave).

## 35

- Quota decides again: the skill tells leads to give workers `provider: auto` with a tier, and the
  dry-run warns when a pinned provider has much less headroom than the router's pick.
- `doctor` and `usage` list Antigravity models that no tier uses, so a plan upgrade that adds
  models shows up.
- `reviewDiff` (`{"base": "<ref>", "paths": [...]}`) attaches the diff to a read-only reviewer's
  brief (capped at 150000 characters, full copy in `review.diff`), so Antigravity can review
  without a shell.
- `acceptance.prepare` runs up to three fixers, such as a formatter, in the worktree before the
  acceptance command; output in `prepare.log`, scope still checked after it.
- A worktree made from an alethe worktree is created under the main checkout instead of nesting
  until Windows paths get too long.

## 34

- Antigravity models stay valid: the bundled tiers use `gemini-4-hydrogen-low|medium|high`, alethe
  refreshes the `agy models` list once a day, and a slug the CLI no longer lists is swapped for the
  closest listed one with the same thinking level (the plan shows a note).
- A model the provider CLI rejects (`model_unavailable`) moves the unit to the next provider when
  `providerSwitch` is automatic, instead of stopping it.
- Acceptance commands run with `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8`, so helpers that print
  non-ASCII text no longer fail on Windows code pages.
- A write unit whose acceptance fails gets an automatic fix turn (`acceptanceRetries`, 0-3,
  default 1): same worktree, same provider, with the acceptance command and output in the brief.
  It counts against the run budget and shows in the report as a `fix` entry.

## 33

- A read-only worker no longer undoes changes in the shared checkout: edits made by the user or the
  lead while it ran were reverted or deleted. The runner now keeps the evidence, lists the paths in
  `readOnlyWrites`, and leaves the files as they are.

## 32.0.0

- Stage 1: automatic quota refresh before waves, routing by lead family and headroom, and API
  budgets per provider.
- Stage 2: a write unit that hits a usage limit fails over with a handoff package.
- Stage 3: FreeLLMAPI as a free proposal provider for mechanical units, with one paid escalation.
- Stage 4: the strong tier only reviews and fixes; `plan-view` shows a plan as Markdown; `doctor`
  lists API keys by name and scopes to `--cwd`; `roles --write --plan-ends` saves roles and renewal
  days; CLI frictions are smoothed (git retry, UTF-8 workers, `wait --run-dir` and longer waits,
  `new --title`).

## 32 stage 3

- Mechanical units can explicitly use the local FreeLLMAPI app as a free proposal provider, with
  bounded paths and briefs, automatic proposal application and one paid `cheap` escalation on
  failure. `doctor` detects the app and reports whether its key is configured.

## 32 stage 2

- A write unit that hits a provider usage limit continues on the next provider with a handoff
  package and, for isolated work, reuses its worktree. If acceptance fails, it gets one clean
  restart; both attempt directories and the handoff package remain in the run artifacts.

## 32 stage 1

- Automatic quota refresh runs before validation, dry runs and waves when installed providers have
  missing or older-than-15-minute readings. A per-provider lock prevents duplicate probes.
- Automatic routing prefers the lead's provider family when it has headroom, then the provider
  with the most room; role-specific provider lists take precedence. Five-point headroom ties follow
  the configured provider order.
- Playbooks can set `budget.monthlyUsd` caps for API-billed providers. Reported worker costs are
  recorded in `alethe-spend.jsonl`; subscription billing is not subject to these caps.

## 31

- Antigravity permissions follow the user's project, with nothing tied to one machine: an agy
  writer without `allowCommands` gets the checks detected from the project's manifests (Laravel,
  Pest/PHPUnit, Pint, PHPStan, Composer scripts, npm/pnpm/yarn/bun scripts, pytest, Go, Cargo).
  `orchestrate.py commands` lists them and `doctor` shows them for the current folder. The
  `acceptance` command is always allowed.
- Allowed commands write file paths with forward slashes and repair control characters left by
  `\a`, `\b`, `\t`... in a backslashed Windows path, which made agy deny the command.
- `profile [name]` shows the profiles or switches the active one (`savings`, `base`,
  `aggressive`) in the user's playbooks copy.
- A `roles` map in the playbooks (top level or per profile) chooses which AI takes each role; a
  worker with `role` and `provider: auto` follows it.
- With `providerSwitch: automatic`, units move off a provider at `quota.criticalThreshold` before
  a wave, and a unit that hits its usage limit mid-run finishes on the next provider.

## 30

- Antigravity writers can run the shell commands they need: `allowCommands` (default: the
  acceptance command) becomes an agy `--settings` allow list of exact commands, listed in the
  brief. A denied command with edits present lets the runner's checks decide.
- Dry runs warn for an agy writer with `requires` and no allowed command.
- When a preferred worker provider's window is exhausted, the hook names the next provider with
  room instead of leaving the lead to wait for the reset.

## 29

- While Claude is past `quota.criticalThreshold`, each prompt in passive and `on` modes says so,
  names the providers with room, and with `providerSwitch: ask` tells the lead to ask the user
  before the next dispatch. `on` modes now carry every provider's quota.
- A `PreToolUse` hook on the Agent tool applies the new `policy.agentGuard` (`ask` by default,
  `deny`, `warn` or `off`) to implementation subagents while Claude is critical, and reminds the
  lead once per session to show which provider and model each unit uses.
- The passive brief no longer suggests Claude subagents as the fallback when Claude is low.

## 28

- `failureKind: environment` and `environmentIssue` for a program that is missing or denied where
  the worker runs, with a hint to fix the machine or move only that unit. `requires` checks
  programs before a worker starts, and `provider-limits.json` makes dry runs warn when a
  provider's sandbox could not reach one recently.
- Acceptance checks refuse `| & < > ^ % !` and quotes in arguments to `cmd`, `.cmd` and `.bat`,
  which cmd.exe would run as shell syntax.
- A read-only worker that writes fails with `read_only_violation`, and the runner reverts what it
  changed in files that were clean, keeping a copy.
- State and report reads retry when Windows briefly locks a file being replaced.
- Hook output is written as UTF-8 on Windows.
- Dry runs warn when a read-only Antigravity worker is asked to run commands.

## 27

- Passive mode tells the lead to run the runner with the interpreter that ran the hook, not a
  bare `python3`, which on Windows is often the Microsoft Store stub.

## 26

- Operator guards for write workers: `allowedPaths` and `forbiddenPaths` fail a unit with
  `scope_violation` when it changes files outside its scope, a default-forbidden path (`.env*`,
  test config, manifests, lockfiles), an existing migration or a junk name. `acceptance` runs a
  check in the worker's checkout and fails the unit with `acceptance_failed` on a non-zero exit,
  whatever `STATUS:` the worker reported.
- FreeLLMAPI guidance now routes only verifiable chores to free models and keeps planning,
  debugging, integration and framework API work with paid models.
- The FreeLLMAPI adapter reports a timeout as a timeout on Python 3.9 and on Windows.
- Antigravity: the runner finds `agy` in `~/.gemini/bin` when it is not on PATH, and
  `models --refresh-agy` reads the account's models from `agy models`. Bundled tiers and
  profiles now pin Gemini slugs for agy, passive mode may delegate to it, the third-party quota
  is chosen by model family, and thinking and cache-read tokens are counted.

## 25

- Use the independent `alethe-vns-countri` marketplace ID for this fork.

- Add an opt-in FreeLLMAPI proposal adapter for the local runner's custom workers, including
  reported token usage and a documented reassignment flow.
- Local Claude workers can opt in to installed skills and slash commands with `claudeSkills`.
  User settings and the nested-agent restrictions still apply.

## 24 (2026-11-04)

Fixed:

- Claude final-result selection ignores trailing system/task-summary and rate-limit events,
  preserving success and error outcomes (#3).
- Agy read-only plan mode keeps slash expansion; denied actions reach `permissionDenials` and
  empty denied responses are permission failures. Reviewers receive a diff file for shell-free
  inspection (#5).
- Custom commands detect unsafe flag/value, equals, short-form and config overrides, including
  after placeholder substitution (#7).
- Unreadable Claude/Codex safety help retries once, is never cached, and refuses worker launch.
  Worker environments filter unrelated secrets; Claude uses only user settings when supported (#8).
- `stop` skips final workers and verifies recorded OS process start times before signalling;
  unverifiable/legacy PIDs are reported without being killed (#11).
- Worktree and seed destinations reject symlink/junction escapes; every internal git call disables
  hooks and fsmonitor and ignores inherited `GIT_CONFIG_*` overrides. Editor trace labels render as text (#11).

Changed:

- Kimi/custom `mode: read-only` is refused: choose Codex, Claude or Agy, or use `mode: write`
  with `isolate: true` for a disposable worktree (#6).
- Worker `cwd` is confined to the invoking checkout (or invoking directory outside git); the user
  can allow additional absolute `trust.cwdRoots` in the saved policy. `taskFile` must resolve
  within the plan directory or orchestration folder; copy external briefs there (#8).
- Plan `allowUnsafe: true` now also requires user-authorized `trust.allowUnsafe: true` in the saved
  policy. A plan cannot grant trust; only explicit user instructions may change it (#7).

Added:

- Validated saved-policy `trust` settings: `allowUnsafe`, `cwdRoots` and `workerEnv`, all off/empty
  by default (#7, #8).
- `clean [--older-than DAYS] [--yes]` previews old completed orchestration folders and temporary
  runs (14 days by default), deleting only on request and retaining all current sessions,
  unfinished waves and open or unverifiable worktrees (#11).

## 23 (2026-11-03)

Added:

- Native Antigravity (`agy`) quota reading and guarding: `usage --refresh-agy` runs
  `agy -p /usage --output-format json` (zero tokens) and caches the `5h`, `week`, `argon`, `3p-5h`
  and `3p-week` windows. `run` and `dry-run` now guard `agy` workers by model family (`5h`/`week`
  for Gemini Flash, plus `argon` for Argon models, or `3p-5h`/`3p-week` for third-party Claude/GPT
  models inside Antigravity) and warn on model-specific low windows even when `5h`/`week` are not
  low.
- Two-stage review pattern (`spec-validator` + `quality-reviewer`) and external state resolution
  (`STATE.md` / `PLAN.md` + `note --kind add` after `STATUS: NEEDS_CONTEXT`) in `playbooks.yaml`
  and `references/briefs.md`.
- The passive quota line shows Antigravity after `usage --refresh-agy` has cached a reading.
  Spare-room suggestions apply to subscription workers in `passive.prefer`, never the lead's
  own Claude or API-billed providers (commit `387dcfd`).

Fixed:

- Validate `modes.json` on read as well as write: bound and sanitize rules, validate goal/care
  and timestamps, and prevent unvalidated rules from reaching hook context (#10).
- Explicit everywhere modes expire 30 days after being set and renew when set again. Legacy
  modes gain a persisted expiry; the built-in passive default remains on after expiry (#10).

Changed:

- Passive autonomy requires subscription billing and fresh quota room; API billing or unknown/
  stale quota needs approval. Unrequested multi-wave or multi-worker orchestrations require a
  dry-run preview and approval before the first wave, with the documented exceptions (#9).
- Keep `quota.whenSpare: spend-strong` as the default, restricted to subscription quota; onboarding
  now asks whether to keep passive, limit it to the project, or turn it off (#9).
- Both READMEs disclose hook frequency, local files read, no network traffic, and how to disable
  the behavior or uninstall the hook (#10).

## 22 (2026-11-03)

Added:

- Default goal `passive`: watch the lead session's spend and local quota, hand cheaper bounded
  units to workers without a playbook, preferring spare Codex subscription quota. `/alethe
  passive` enables it explicitly; project/everywhere off and `ALETHE_PASSIVE=0` control the default.
- `spend` reads Claude Code transcripts with incremental caching, deduplicates responses and
  separates lead/delegated tokens and list-price estimates. Unknown model prices stay unknown.
- Quiet session hooks: a first-prompt brief, then time/spend/quota checks, including JSON context
  on `PostToolUse`. Optional `passive` playbooks settings tune checks and routing preferences.
  `mode show` and `doctor` explain the active mode; workers receive no hook output. The small
  `hook.py` entry point skips tool checks before importing the runner until the cached interval
  expires; prompt checks still detect spend and quota changes immediately.

Fixed:

- Current orchestration pointers are isolated by `CLAUDE_CODE_SESSION_ID` or `ALETHE_SESSION`,
  with no fallback to another session's global pointer; sessions without an id keep `current.json`.
- `spend` prefers the active Claude session transcript before the newest file, and the passive
  brief names the alethe skill and the runner's absolute command path.
- The macOS current-folder test compares resolved paths across `/var` and `/private/var` aliases.

## 21 (2026-10-31)

Added:

- Playbook condition `price-above:<usd>`: holds when the model the unit would run on lists an
  input price above `<usd>` per 1M tokens in the price table `models` shows. A model with no known
  price cannot establish it. A rule such as `if: price-above:5` → `use: { tier: cheap }` steers a
  phase off expensive models.
- Playbook condition `spent-above:<usd>`: holds when the orchestration's reported spend, as
  `status` and `report` total it, is above `<usd>`. Only cost the CLIs reported counts.
- The editor has a `spent` selector in the scenario bar, kept in the link, and simulates
  `price-above` from a `model-prices` block that `editor` fills from the price table.

## 20 (2026-10-31)

Added:

- Goal `freestyle` (`/alethe freestyle`, or `mode on --goal freestyle`): no playbook, plan or
  waves. The lead works as usual, checks quota before heavy steps, and says in one line when a
  cheaper or better route exists, such as handing a mechanical step to a Sonnet worker. It takes
  cheaper routes that keep the quality and says so, and asks before anything that costs more.

Fixed:

- The editor builds a label, a mark and a quota window for any provider named in `providers` or
  `adapters` that it does not know, such as `opencode` in front of NVIDIA models. Before, its
  boxes rendered without a name or icon.

## 19 (2026-10-23)

Added:

- `report --format html` (`/alethe report html`) writes the report as one offline page in the
  orchestration folder and opens it: the totals in one line, a routing map from each wave through
  the lead to the providers it used with each one's share of the tokens, the plan changes, the
  workers, and what is left to do. Without Python the lead fills `assets/report.html` with the
  JSON it counted, and the page works out the totals.
- `new --lead provider:model` records which CLI and model lead the orchestration, the one that
  plans and writes the prompts. Without it, a lead running in Claude Code is detected. `report`,
  `status` and the report page show it, the page at the center of its routing map.

Fixed:

- The editor's YAML reader no longer holds two invisible line-separator characters in its source.

## 18 (2026-10-23)

Added:

- `editor` (`/alethe editor`) writes the playbooks as one offline flow page and opens it: each
  playbook as a flowchart with its conditions, fallbacks and resolved models, profile switches, the
  latest quota readings as the `now` preset, simulated quota, and YAML to copy or download after an
  edit. The page reads the YAML itself, so without Python the lead fills `assets/editor.html` from
  the shell.

## 17 (2026-10-22)

Added:

- `usage` reads real quota without Alethe: Claude's windows from each Claude worker's rate-limit
  event, Codex's from its own session files. Before every wave the lead checks it and, under any
  goal or profile, moves work off a provider that is running out, telling the user in one line
  with the numbers and reset time.
- A quota stop line, `quota.stopAt` (95%, 90% under savings, 98% under aggressive): `run` refuses
  a wave on a provider at or past it and skips queued workers once a wave crosses it, unless the
  user agreed to `--allow-low-quota`. When moving the work would lower the tier it needs, every
  provider is low, or the forecast passes the line, the lead stops and asks with options: wait for
  the reset, another provider, a cheaper tier for some units, only the units that fit, or another
  CLI or account.
- `dry-run` shows `quotaForecast`, what the wave may take of each window, learned from what past
  waves took. `usage --refresh-claude` reads Claude's quota now with a one-line Haiku call.
- `models` and a bundled `prices.json` with official list prices, each with its source and date.
  A model with no price or a price older than 60 days is looked up on the vendor's pricing page,
  never guessed, and saved to `alethe-prices.json` with the provider's billing. `dry-run` shows a
  labeled list-price estimate; the report still shows only what CLIs reported.
- `playbook --pick` and `playbook <id>` print only what the lead needs, instead of the whole
  600-line file.
- `run --detach` and `wait` keep a wave alive past the shell tool's timeout.

Changed:

- The playbooks file is the single source of model tiers: the runner resolves cheap, standard and
  strong from it and the active profile, so `economy` and the savings profile now take effect.
  `policy.modelTiers` still wins when set and `doctor` suggests moving it. `validate` and `dry-run`
  warn when a worker would run on a CLI's default model, and a broken playbooks copy is refused.
- Cache reads are reported apart and no longer count toward token budgets or the Value split.
  Codex usage is summed across turns and Claude's cost per model is kept.
- A short glossary separates playbook, profile, goal and runner strategy.
- One skill instead of two: the skill is now `alethe` in `skills/alethe`, and the separate `/alethe`
  shortcut is gone, so installers no longer ask which of the two to install. The plugin keeps the
  name `alethe-orchestrate`.

Fixed:

- A runner killed by its shell no longer leaves workers running: signals stop the wave, Windows
  workers run in a Job Object, spend is written as it happens, and `status`, `report` and `stop`
  detect an interrupted runner and kill its leftover workers.
- `seedPaths` refuses globs and pathspec magic and copies untracked files inside a tracked folder.
- The prompt hook reads UTF-8, so projects with accented paths keep their reminder.
- Windows file replacement retries while another process holds the file, git calls have
  timeouts, the Claude cost cap is recorded only when it was passed, Agy is no longer killed as
  idle, and `--run-dir` no longer makes a shared folder current.
- Docs matched to the code: `mode: read-only`, the `report` default, every wave status and the
  policy budget fields.

## 16 (2026-10-21)

Added:

- `/alethe` is now a skill of its own, so it comes with `npx skills add` and works in every agent,
  not only in the Claude Code plugin. It replaces the plugin command of the same name.

## 15 (2026-10-21)

Added:

- `mode on --everywhere` keeps orchestration on in every project with no expiry, so the user never
  has to call the skill. `mode off` in a project turns it off there only, and a project mode wins
  over the default. Setup offers it once, with the goal of the active profile.

Changed:

- The skill's description tells agents to use it proactively when a request splits into bounded
  independent units, so it comes into play without a command in agents that have no prompt hook.

## 14 (2026-10-21)

Added:

- Python is optional. Without it, or when the user asks, the lead follows `references/manual.md`:
  it detects the CLIs, offers two to four options, starts the workers from its own shell with the
  same flags the runner uses, and writes `report.md` from what each CLI reported. Limits are
  counted by the lead after each wave instead of enforced, and the preview diagram is Mermaid.

## 13 (2026-10-19)

Added:

- `/alethe` in Claude Code, and short commands after the skill's name elsewhere: `report`,
  `status`, `list`, `stop`, `skip`, `switch`, `freeform`, `budget`, `mark`, `setup` and `help`.
- `new "<title>"` starts an orchestration folder and makes it current, and `run --in current`
  adds the next wave. `report`, `status`, `budget`, `note`, `stop` and `mark` then need no folder,
  and `mark` needs no run.
- `list` shows recent orchestrations with their waves and spend, and `use` makes one current again.
- `stop` ends the running workers of an orchestration and skips the queued ones.
- `note` records a change to the plan. The report lists them under "Changes to the plan" and
  `status` shows the latest.
- `mode on` keeps orchestration on for a project with a goal (`save`, `balanced`, `max`), an
  optional `careful` level and the user's standing rules, until `mode off` or 12 idle hours. The
  Claude Code plugin's prompt hook reminds the agent while it is on, so the user calls the skill
  once.
- The skill joins mid-task and inside other workflows such as spec-driven development, taking the
  work so far as its plan, and runs with the CLIs it finds when nothing is configured yet.

Changed:

- Playbooks are where the lead starts, not a contract. Between waves it can skip, repeat or add a
  phase, do a step itself, switch playbooks or go freeform, and the user can ask for any of these.

## 12 (2026-10-19)

Fixed:

- On Windows, npm installs CLIs as `.cmd` shims, and cmd.exe cut a prompt passed as an argument at
  its first newline. Kimi workers lost everything after the first line of their task, including
  the worker contract, and a quote in a task could run another command. The runner now launches
  the shim's real target directly, and refuses risky arguments for a batch file it cannot read.
- Kimi write workers failed at startup: Kimi refuses `--yolo` with `--prompt`. Kimi's prompt mode
  always approves every tool, so `auto` no longer sends read-only work to Kimi.
- Codex resumed sessions without the worker's sandbox or effort.
- A Claude worker that timed out left no session id to resume; Claude now streams its events.
- A large prompt sent through stdin could block the runner before any deadline applied.
- On macOS and Linux, a child process that ignored the stop signal survived a timeout.
- A writer in a repository with no commits lost its result; it now succeeds with no diff.
- A stray non-JSON line made a worker's whole output unreadable.
- Workers whose CLI prints plain text now get a `result.md` too.
- The saved-policy note said Alethe erased budgets and model tiers, which it no longer does.

Added:

- `budget <folder>` sets limits on calls, reported cost and reported tokens for every wave of an
  orchestration, enforced by each run.
- Plan budgets take `maxReportedTokens`, the limit that covers CLIs that report no cost. Claude
  workers also get their share of the cost limit as `--max-budget-usd`.
- Codex and Claude workers cannot start subagents, and start without MCP servers unless a worker
  sets `mcp: true`. Every worker runs with `ALETHE_ORCHESTRATE_WORKER=1`, and `run` refuses to start
  inside one.
- Workers end with a `STATUS:` and a `SUMMARY:` line, and validators with a `VERDICT:` line. The
  runner reads them, and the report lists blocked, doubtful and failed work with what to do next.
- A read-only tripwire compares the checkout before and after each read-only worker, and a writer
  in the main checkout records which files already had changes.
- Each outcome has a `failureKind`, such as `rate_limited` or `auth_required`, read from the logs,
  plus the tools Claude denied and the models it billed.
- `mark` records whether a result was used, partly used or discarded; the report then splits the
  spend between them.
- `status <folder>` prints where an orchestration stands, for picking it up after compaction.
- `idleTimeoutSeconds` stops a worker that prints nothing for that long; `state.json` shows each
  running worker's output size and idle time.
- `validate` and `dry-run` warn about blind cost limits, unpinned models, briefs too small to
  delegate, Kimi read-only work, MCP mentions and writers in a checkout with uncommitted changes.
- `doctor` says whether each CLI is logged in.
- `references/briefs.md` covers writing a brief, reviews, adversarial reviews, validator verdicts
  and panels. Playbooks gain a `risky` condition, and review-gate asks for a verdict.
- The repository is also a Codex plugin marketplace.

## 11 (2026-10-18)

First version published from its own repository. Earlier versions shipped inside Alethe.

- `report` explains what an orchestration did and why: each worker's role, where it ran, how long
  it took, the tokens and cost its CLI reported, what it changed, and what is left to review. It
  reads one run or a folder with one run per wave, as Markdown or JSON, and never estimates a
  number a CLI did not report.
- Plans take optional `title`, `why`, `playbook` and `phase` notes, plus a `why` per worker, for
  the report. They never reach the workers.
- Every run saves its resolved plan as `plan.json`, without the task text.
- Worktrees under `.alethe/worktrees/` are added to the local `.git/info/exclude`, so they no
  longer show in `git status` or get staged by `git add -A`.
- Runs in folders with custom names get their own run id, so two orchestrations that reuse a wave
  name no longer collide on worktree paths.
- Output with non-ASCII text no longer fails when it goes through a pipe on Windows.
- `--version` and `doctor` show the skill version.

## 8 to 10 (inside Alethe)

- Setup takes inventory of the CLIs, models and routes you have, proposes base, savings and
  aggressive profiles, and saves them only after you approve.
- Strategy playbooks with conditions, spare-quota rules, `dry-run --write` and an SVG
  architecture preview.
- Flags that approve every tool in a custom CLI, such as `--trust-all-tools`, `--allow-all-tools`
  and `--yolo`, need `allowUnsafe`.
