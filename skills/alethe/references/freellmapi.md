# FreeLLMAPI proposal workers

Alethe can use a running [FreeLLMAPI](https://github.com/tashfeenahmed/freellmapi) app as a free
proposal provider for bounded mechanical units. The adapter uses its OpenAI-compatible API and
returns proposals through Alethe's custom worker interface. It supplies no model tools; Alethe
provides the current contents of allowed files in the brief and applies the returned proposal in
the isolated worktree.

## What to send

Use `provider: "freellmapi"` only for a unit with a clear acceptance check: a mechanical edit from
an exact list, fixtures and test data, data extraction, text variants or translation, or a first
test draft from given names and assertions. Keep planning, decisions, review, debugging,
multi-file integration and framework API work with paid models. The free result remains a
proposal: Alethe applies it in the isolated worktree and runs the acceptance check. On
`invalid_output`, `acceptance_failed`, `rate_limited`, `error` or `timed_out`, the runner makes one
fresh attempt on an available paid provider at the `cheap` tier.

## Configure the app and key

`doctor` detects the app from its configuration file and probes the configured local port. The
default config location is `%APPDATA%\FreeLLMAPI\config.json` on Windows,
`~/Library/Application Support/FreeLLMAPI/config.json` on macOS, and
`$XDG_CONFIG_HOME/FreeLLMAPI/config.json` (or `~/.config/FreeLLMAPI/config.json`) on Linux.
`FREELLMAPI_BASE_URL` can override the detected API base URL, which must end in `/v1` and use
HTTPS or loopback HTTP. To point detection at a nonstandard config location, set
`ALETHE_FREELLMAPI_CONFIG` to its `config.json` path.

Set `FREELLMAPI_API_KEY` in the environment that starts Alethe. On Windows PowerShell, save it
for the current user with:

```powershell
[Environment]::SetEnvironmentVariable('FREELLMAPI_API_KEY','<paste>','User')
```

Close and reopen the shell or application after setting a persistent user variable. `doctor`
reports whether the app is installed, running and has a key; it never displays the key. The key
is passed only to the worker process through `trust.workerEnv`. Approval must cover the
FreeLLMAPI instance and the upstream providers its configuration can send the brief to.

## Guard rails and model choice

A FreeLLMAPI plan unit must set `mode: "write"`, `isolate: true`, an `acceptance` command, and
between one and three `allowedPaths`. Its complete brief is capped at 6,000 estimated tokens,
counted as `ceil(characters / 4)`. This includes the appended `## Current files` section: each
allowed existing file is included with its current contents, and each missing file is identified
as `<path> (new file)`.

Alethe asks the app for available logical models through `GET /v1/models?available=true`; it does
not choose from the SQLite `models` table's per-platform rows. It uses the app's rank and context
information, with the local database used for matching upstream ranks and daily token usage when
available. Candidates must have a context window of at least twice the sum of the estimated
input and the 2,048-token output allowance. Models for OCR, embeddings, speech, images and vision are excluded,
as are candidates whose tracked daily token limit is already reached. The worker does not pin a
`FREELLMAPI_MODEL`: it tries up to three candidates in rank order and moves to the next after
HTTP 500, 502, 503, 504 or 429, or a request timeout.

## Proposal format and acceptance

The model should return each changed or new file as a complete file in a fenced block beginning
with ```` ```file:<path> ````. Alethe validates every returned path against `allowedPaths` before
writing any file; absolute paths and paths containing `..` are rejected. The worker folder keeps
`proposal.files.json`, and the reported diff is captured from git. A fenced `diff` block is also
accepted as a fallback and applied with `git apply --recount`. Missing or invalid output fails as
`invalid_output` and triggers the one-time paid `cheap` escalation. The runner then checks scope
and runs `acceptance`; inspect the resulting diff and evidence before integrating the work.

The automatic `provider: "auto"` route never selects FreeLLMAPI. Name `freellmapi` explicitly in
the plan for an eligible unit. Keep the brief limited to the approved material: its text and the
current contents of the listed paths are sent to the configured app and may be routed to its
upstream providers.
