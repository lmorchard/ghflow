# Setup

Install `ghflow` from a full checkout of this repository.
The agent uses this source checkout while it works in a target project.

## Requirements

Install Git, Python 3, and GitHub CLI (`gh`) in the agent environment.
Keep a local checkout of the target project for code investigation.
A command-line interface (CLI) accepts commands in a terminal.
The standard-library CLI in [bin/ghflow](../bin/ghflow) handles repeatable operations.
It uses existing Git and `gh` commands for other work.

Observed on 2026-10-09 while running `make check`: Python 3.14.7 and GitHub CLI 2.101.0.
These are observed versions, not minimum supported versions.

### Operation requirements

- Reading: [reconsider-issue](../references/tasks/reconsider-issue.md) needs a target checkout, source access, and permitted GitHub reads.
- Implementation: [implement-issue](../references/tasks/implement-issue.md) makes local commits. Subagents use the configured [machine identity](../references/shared/identity.md) and need target repository access for Git and GitHub commands.
- Coordinated delivery: [express-issue](../references/tasks/express-issue.md) needs [subagent dispatch](../references/shared/coordination.md#handoffs). Review follow-up leaves the PR open.
- Independent review: [review-changes](../references/tasks/review-changes.md) uses a fresh context and, by default, a different model recorded from runtime or dispatch metadata. See [Review](../references/shared/review.md).
- Board work: when a task uses a project board, select that board, use its actual Status options, and make sure the machine identity has writer access. See [Board status](../references/shared/board-status.md) and [Machine account access](#machine-account-access).
- Merge: [merge-pr](../references/tasks/merge-pr.md) needs separate, explicit authorization under [Authorization](../references/shared/authorization.md#limits).
- UI screenshots: [ui-screenshots](../references/tasks/ui-screenshots.md) uses a reachable browser or DevTools Protocol endpoint, a runnable preview, and an attachment route. The `--attach` flag needs `gh` 2.99.0 or later; an older version needs an authenticated browser session. Without these, the task reports the gap and continues.

Apply each [user-approved review exception](../references/shared/review.md#user-approved-exceptions) within its recorded scope. Report unavailable dispatch or model information. Self-review does not replace independent review. Direct operations remain usable without a coordinator, subject to their own requirements.

## Install the skill

Keep a full checkout of this repository.
A symbolic link is a path that points to another location.
From the source checkout, install personal symbolic links with:

```sh
make install
```

The target runs `python3 tools/install_skill.py claude codex`.
Set `AGENTS` to select other agents, and `ARGS` to pass installer options:

```sh
make install AGENTS=opencode ARGS="--project PATH"
```

A symbolic link points to the source checkout root. Source edits appear through the links without another installation.
A link to a separate checkout shows source edits only after `git -C ~/.agents/skills/ghflow pull --ff-only`.
The installer preserves correct links and refuses existing conflicting entries before it creates links.
It creates `~/.claude/skills/ghflow` and `~/.agents/skills/ghflow` on a clean installation.
If `~/.agents/skills/ghflow` is already a separate checkout, do not run the `codex` target. The installer refuses that destination.
The installer has no option to link another agent to the separate checkout.
Create that link by hand after you inspect and remove an old link:

```sh
ln -s ~/.agents/skills/ghflow ~/.claude/skills/ghflow
```

Keep an existing link if it already points to the separate checkout.
OpenCode also discovers these compatible directories. See the [root-package setup trial](research/trials/2026-10-07-ghflow-root-setup.md) for tested discovery and limits.
If you use only OpenCode and the source checkout has no worktrees, run `python3 tools/install_skill.py opencode` for its native personal directory.
Do not add a native OpenCode link when compatible links already expose `ghflow`.
If the source checkout has worktrees, use the separate OpenCode checkout below.

### OpenCode separate checkout

OpenCode discovers nested `SKILL.md` files through a symbolic link, including copies in `.claude/worktrees/`.
A worktree copy can become the selected skill instead of the main checkout.
When the source checkout has worktrees, use a separate checkout for OpenCode at `~/.agents/skills/ghflow`.
Do not link a working clone that has worktrees.

Create the separate checkout once:

```sh
git clone git@github.com:lmorchard/ghflow.git ~/.agents/skills/ghflow
```

Refresh it after skill changes:

```sh
git -C ~/.agents/skills/ghflow pull --ff-only
```

Do not edit the installed checkout.
Make skill changes in the source checkout, publish them, and pull them in the installed checkout.
Run `"$GHFLOW_CLI" facts` from a subject checkout and confirm that `skill_source.head` names the intended revision.
A separate checkout without worktrees gives OpenCode one copy of the skill.
Check it with:

```sh
git -C ~/.agents/skills/ghflow worktree list
```

The expected result is one line for the checkout.

If it lists more than the main checkout, remove a worktree only when it has no uncommitted changes and no open PR.
Otherwise use another clean checkout.
A worktree still exposes its copy through the separate checkout.

For one target project, use `--project TARGET_PATH` with the agent names.
For an isolated personal installation trial, use `--home TEMP_HOME`.
These options change the link destinations, not agent authentication or configuration.
The installer does not remove older generic skill installations. Remove those links separately after you inspect their sources.
If you move the source checkout, replace its stale links manually. The installer refuses to overwrite them.

## Try a read-only task

After you install `ghflow`, start an agent session in a local checkout of the target repository.
The agent needs the installed skill and access to its source checkout.
It also needs permission to read the target issue and related GitHub records.

Copy this request:

```text
Use ghflow to reassess https://github.com/lmorchard/gh-project-workflow/issues/23. Return findings only. Do not edit GitHub records or implement changes.
```

The [reconsider-issue task](../references/tasks/reconsider-issue.md) returns current evidence, remaining work, and unresolved decisions.
The request forbids repository and GitHub writes. Issue #23 is closed.
If current evidence shows that it is resolved, a result with no remaining work is correct.

## OpenCode discovery limits

OpenCode can discover nested `SKILL.md` files inside the linked checkout, including Git-ignored worktrees.
Repository checks ignore worktrees, but native discovery does not.
The selected policy permits root checkout links for a clean source checkout.
A working clone with worktrees can expose worktree copies, so use the separate OpenCode checkout above for that case.
Check the installed source's worktrees with `git -C ~/.agents/skills/ghflow worktree list`. Expect one line for the separate checkout.
Inspect the installed source's worktrees for nested skill files.
Maintain worktrees through authorized cleanup, and preserve worktrees with uncommitted changes or an open PR.
If additional skills are unwanted, use a separate source checkout without nested skill packages.
The [root-package trial](research/trials/2026-10-07-ghflow-root-setup.md#nested-worktree-discovery) records the evidence and decision.

## Runtime limits

An OpenCode bash tool call ends at its configured timeout and sends a hangup to the process group.
A full test suite can exceed that timeout.
Run a long suite detached with its output in a file and read the file.
Otherwise raise the tool timeout for the session.

## Prepare the project facts

After the first task in a project, ask for the project facts file:

```text
Use ghflow to prepare the project facts for this repository.
```

The agent writes `.ghflow/project.md` with the worktree setup, gates, generated files, test layout, and conventions that workers otherwise rediscover in every session, and records the source files it read. A `worktree:` frontmatter declaration makes the setup executable, and `worktree create` applies it to every child worktree. `"$GHFLOW_CLI" facts` reports the live checkout and issue state and names the sources that changed since the file was written. Refresh the file when it reports stale sources, not on a schedule.

## Request another operation

Start a new agent session in the target project. Request an operation explicitly:

> Use ghflow to define issue #123. Produce a draft only. Do not publish or implement.

> Use ghflow to deliver issue #123 through review follow-up.

> Use ghflow to review PR #456.

Read [ghflow](../SKILL.md) for routing and dependency access.
The entry skill resolves the source checkout root and uses its absolute `bin/ghflow` path.
Commands preserve the target project's current directory.
It does not require the workflow checkout to be the current directory.

## Source access permissions

The agent needs access to the resolved source checkout, including `references/`, `docs/writing.md`, and `bin/ghflow`.
If the agent requests external directory access, permit that source checkout for this task.
A link does not grant tool permissions.
For Claude Code, `--add-dir SOURCE_CHECKOUT` includes that checkout in the session's allowed directories.
Codex's read-only sandbox allowed these dependency reads in the setup trial.

OpenCode prompts for external directory access by default. An `opencode run --auto` session approves those prompts, but an interactive session stops at each one until you answer it. ghflow writes to two places outside the target project: coordinator task notes under `~/.local/state/ghflow/notes/`, and PR body files in a temporary directory, as [submit-pr](../references/tasks/submit-pr.md) allows. Merge these narrowly scoped rules into the target project's `opencode.json` after you inspect its existing rules:

```json
{
  "permission": {
    "external_directory": {
      "/ABSOLUTE/SOURCE_CHECKOUT/*": "allow",
      "/ABSOLUTE/HOME/.local/state/ghflow/*": "allow",
      "/tmp/*": "allow"
    },
    "edit": {
      "/ABSOLUTE/SOURCE_CHECKOUT/*": "deny"
    }
  }
}
```

Replace the source checkout paths with the resolved source checkout and `/ABSOLUTE/HOME` with your home directory.
The first rule permits source access, and the `edit` rule blocks file-tool edits to it. The other two let workers write notes and body files without a prompt. Other tool permissions still apply.
On 2026-10-13, an interactive delivery waited 40 minutes at a prompt for a write to `/tmp/pr1067-body.md` before anyone noticed.
The installer does not change agent permissions or write this configuration.
See [OpenCode permissions](https://opencode.ai/docs/permissions/#external-directories) for directory and tool rules.

## Run a queue unattended

`bin/ghflow-runner` drives unattended delivery from the project board with a deterministic reconciliation loop, starting a fresh session for each operation. Run it from the target project checkout:

```sh
/PATH/TO/ghflow/bin/ghflow-runner --project OWNER/NUMBER --hours 8 \
  --model lmstudio/qwen3.8-27b-mlx@4bit --review-model lmstudio/recursivesi/flint
```

`--project OWNER/NUMBER` selects the project board. If omitted, the runner automatically discovers the single open project linked to the repository. `--hours` sets the time budget (default 8). `--once` drives the single next item to its desired state and exits.

`--wait-for-ready` keeps an unattended run alive when the `Ready` queue empties and budget remains: it polls the board every 60 seconds for promoted work, logs one line per poll, and stops at the `--hours` deadline or a monitor stop. Without the flag, an empty queue still ends the run. When a run ends with nothing Ready, the closing summary names the Backlog count and the command that promotes items, so the stop reads as "nothing Ready" rather than completion; a board with no items reads `scope exhausted (board empty)`.

A board observation refused by a GitHub rate limit waits the refusal out instead of ending the run after the short read retry. A refusal that names `API rate limit already exceeded`, `abuse detection`, or `too many requests` retries with exponential backoff from 30 seconds up to a `--observation-rate-limit-minutes` horizon (default 45, matching the checkpoint-write horizon); each attempt logs the elapsed wait and the budget left, and the first attempt emits one `rate_limit` alert. A project-owner read that surfaces the same refusal as `unknown owner type` waits too. A 5xx or a timeout still exhausts the short read retry, so a malformed page fails quickly rather than waiting out the horizon.

A run also waits out pending CI without `--wait-for-ready`. When a complete observation has no executable action and at least one ready pull request waits on its checks, the runner polls at the same 60-second idle interval instead of stopping `scope exhausted`; each poll names the pending pull request, the poll count, and the budget left. The wait ends at the earlier of the `--hours` deadline and the `--ci-wait-minutes` cap (default 20, which matches the merge train's 1800-second check timeout); `0` disables the wait and exits immediately. The wait starts only when the remaining budget covers one poll plus the merge the resolved item would need. Waiting grants no merge authority: the merge still needs `merge:auto`, a clean current-head verdict, and a green head. `--once` and `--issue` run one item and exit, so they do not wait.

A completion-ratio guard stops a run that would otherwise pile up unreviewed drafts. When the open draft pull requests in an observation reach `--draft-guard-threshold` (default 4) and no merge or review has run within `--draft-guard-minutes` (default 30), the runner stops selecting `implement-issue`. It logs one `completion_guard` alert that names the draft count and the oldest draft, and continues selecting any completion step the oracle offers. The guard holds fresh work and polls at the 60-second idle interval; when no completion step appears within a further `--draft-guard-minutes` window it stops the run with a named `completion stalled` reason instead of running to the deadline. A merge, a posted review, or a ready submission resets the guard. `--draft-guard-threshold 0` disables the guard. The alert is one log line, so it appears in `queue status --tail` and in `monitor.json`.

A run holds every issue it stopped, so it does not select the same issue again. It reconsiders a held issue automatically when the recorded facts change since the stop: its labels, its project status, its branch head, or the run's own stop-record count. The log names the difference that admitted the issue. A hold that nobody touched still refuses the action, so it cannot loop. `--reconsider-held` admits every issue this run held, once, even when the recorded facts are unchanged; the log names the operator request. Use it when an operator clears the cause mid-run and wants the run to pick the issue up again.

`--dry-run-scheduler` records read-only `ghflow-runner next` advice beside the runner's own choice at every existing boundary: queue or parent selection, between-step reconciliation, merge checks, and deferred merge drains. For each boundary it reads one normalized snapshot, asks the decision core over that snapshot, and writes a comparison record under `scheduler-observer/` in the run notes directory. A record names the boundary, snapshot identity and schema version, policy and code identity, authorized scope, acquisition completeness and errors, the actual legacy choice, the proposed action or no-action, the full ranking, eligibility refusals, ranking reasons, and the rule that explains each difference. The same file holds the normalized snapshot for offline replay with `ghflow-runner next --state FILE`, and a monitor event links the record. The legacy choice stays authoritative: the observer never starts a worker, merges, or changes a retry, wait, stop, or selection decision. Without the flag the runner performs no scheduler acquisition and writes no comparison records. `--merge-train` refuses the flag, because its merge loop has no observed queue boundary.

`--observe-risk` records read-only risk-policy observations for open PRs whose linked issue carries neither `merge:auto` nor `merge:hold`. It never merges, never writes a label, and never changes merge authorization. `merge:hold` wins, including when both labels exist, and `merge:auto` keeps every existing launch, review, CI, and merge check. An observation binds the exact PR head and base to a complete changed-file read from GitHub, including both sides of renames. It reports file and line counts, protected-path and allowlist matches, generated and lockfile counts, and current-head CI/review readiness.
The result is `would-qualify`, `would-require-review`, or `unknown`, and no result grants merge permission. Readiness is separate: a candidate risk pass does not mean the PR is ready to merge. The optional policy is trusted operator input in a JSON file:

```json
{ "allowed_paths": ["docs/"], "protected_paths": [".github/workflows/"], "max_files": 10, "max_lines": 400 }
```

Path entries are prefixes or glob patterns. `max_files` and `max_lines` are positive limits; equality is accepted and an excess requires review. The policy content hash is its identity. A changed policy, head, or base produces a fresh observation; a PR cannot supply or weaken its own policy. Without `--risk-policy`, the runner still records raw signals plus `policy-not-configured` and an `unknown` result, and normal execution continues. Disabled observation performs no new evidence reads. Observation errors are visible but do not stop independent delivery. Records appear in `monitor.json`, `monitor.md`, and the run summary.

To start a long run without shell glue, check the preconditions, launch it detached, and inspect it with one command each:

```sh
/PATH/TO/ghflow/bin/ghflow-runner queue preflight --owner OWNER --project NUMBER \
  --checkout /PATH/TO/PROJECT --out /PATH/TO/RUN-STATE --worker-cmd opencode
/PATH/TO/ghflow/bin/ghflow-runner --project OWNER/NUMBER --detach \
  --out /PATH/TO/RUN-STATE --model lmstudio/qwen3.8-27b-mlx@4bit \
  --review-model lmstudio/recursivesi/flint
/PATH/TO/ghflow/bin/ghflow-runner queue status --out /PATH/TO/RUN-STATE --tail 50
```

`ghflow-runner watch` runs a live read-only terminal view; without `--out` it picks the newest live run under `--root` (default `~/.local/state/ghflow`). `--once` prints one frame and `--json` prints the structured view. Keys: `q` quit, `p` pause, `r` refresh, `/` filter, `?` help, left/right step replay.
Activity fills about half the terminal and story about a quarter. The model area adds turn-latency p50/p95; `--endpoint URL` adds llama.cpp generation, prompt, and KV-cache rates. Nerd Font glyphs compact the NOW labels when stdout is a terminal; pass `--no-icons` for text. `--match TEXT` filters activity and story entries; `--replay SECONDS` steps through activity one event at a time. The view reads only run files; it does not call a model or GitHub unless you pass `--endpoint`.

`ghflow-runner queue preflight` checks for a live pid file, a ready identity, that `gh api user` under that identity matches the selected login, the worker executable bit, a clean checkout on the default branch, and a non-empty `Ready` selection. On a board that spans repositories, add `--checkout-repo OWNER/REPO=PATH` or `--checkout-root PATH`; preflight resolves and validates every selected item's checkout, not only the controller checkout. It exits 3 at the first failed check and, with `--write-aborted`, writes `aborted-YYYY-MM-DD.json` in `--out`. `--fast-forward` also pulls both checkouts with `--ff-only`. `--detach` spawns the runner in a new session and writes `run.pid`, `run-YYYY-MM-DD.log`, `latest.json`, and `heartbeat.json` in `--out`, then returns; it refuses to launch while a pid file in that directory is alive. `ghflow-runner queue status` reports running or exited, the log tail, the exit outcome, the last heartbeat age, and a live-session `activity` line. The session writes `current.json` in `--out` at each turn, so `activity` reads `session active, turn N` with the issue and action in flight, or `no session for Ns`; a missing or malformed file reports activity `null`. Add `--owner` and `--project` to include the current queue counts. When the pid is dead and the heartbeat is stale, it records an abnormal stop time and reason in `latest.json`; the next launch archives that record as `abnormal-<pid>.json`.
When the remaining time is below `--floor` minutes, the runner stops before a long step. If that phase boundary leaves an open draft with committed work, the runner parks the issue with kind `time` and names the PR and remaining steps, so the next run resumes from the record.
`--model` names the local implementation model. `--review-model` names the local review model. Both flags are required. The implement and correction steps use `--model`. The review step uses `--review-model`. The local provider set is deployment state and has no built-in default. Declare it, in precedence order, with any of: repeat `--local-provider NAME`; set `GHFLOW_LOCAL_MODEL_PROVIDERS` (comma-separated provider prefixes, e.g. `lmstudio,ollama,portia-llamacpp`); or write the `local_model_providers` key in the per-machine settings file `~/.config/ghflow/ghflow.json`:

```json
{ "local_model_providers": ["portia-llamacpp", "lmstudio"] }
```

The file is the durable home — it survives a restart and a fresh shell, so a manual run and the scheduled run agree. The environment variable overrides it, so a schedule or container can pin the file value for one run; `--local-provider` adds one more prefix to the declared set. Any model whose provider is not declared is refused, as is a cloud provider such as `otari/` or `google-vertex/`. The runner stops at startup, before any session, when no provider is declared and `--allow-remote-models` is absent.
The same file holds the other deployment-state settings. Precedence is flag, then environment variable, then file, except that `--local-provider` adds to the declared provider set rather than replacing it. An absent optional key is a no-op with the fallback in this table:

| Key | Environment variable | Absence |
|---|---|---|
| `local_model_providers` | `GHFLOW_LOCAL_MODEL_PROVIDERS` | Required: the runner stops at startup unless `--allow-remote-models` is passed. |
| `worker_cmd` | `GHFLOW_WORKER_CMD` (deprecated alias: `GHFLOW_OPENCODE_CMD`) | Falls back to `opencode` on `PATH`. |
| `worker` | `GHFLOW_WORKER_DESCRIPTOR` | The built-in OpenCode dialect with today's behavior. |
| `worker_skill_dir` | `GHFLOW_WORKER_SKILL_DIR` | No-op: the worker runs in the controller's filesystem. |
| `cli_path` | `GHFLOW_CLI` | Falls back to `bin/ghflow` beside the runner; a configured path that no longer exists is ignored. |
| `runner_lock` | `GHFLOW_RUNNER_LOCK` | Defaults to `~/.local/state/ghflow/runner.lock`. |
| `no_model_unload` | `GHFLOW_NO_MODEL_UNLOAD` | No-op: models unload normally. A JSON `true`, or any non-empty environment value, skips the unload. |

A key that is required and unset stops the runner at startup, before any session. Optional keys never stop a run; they change one behavior or keep their fallback. Each key is one entry in the runner's `SETTINGS` registry plus one resolver call.

### Worker adapters

The worker executable is driven through one adapter interface. ghflow always
runs:

```text
WORKER run --auto --format json [--model MODEL] [ISOLATION ARGS] PROMPT
```

The worker writes JSON events to stdout. ghflow reads assistant text from
`{"type": "text", "part": {"type": "text", "text": ...}}` events and a session
identifier from any event carrying a string `sessionID`. A native agent with a
different command line belongs in an external adapter that translates its
commands and events into this interface; ghflow does not add native
integrations.

Without a descriptor, ghflow uses the built-in OpenCode dialect. That dialect
probes `--version`, passes `--standalone` only for OpenCode 2.x, defaults
session cleanup to `session delete`, and declares the `models` and
`session list` read-only checks. It also sets `OPENCODE_DISABLE_AUTOUPDATE=1`.
This is the unchanged compatibility path.

A `worker` object in the settings file selects another dialect or adjusts the
default. The per-run `--worker-descriptor JSON` flag and the
`GHFLOW_WORKER_DESCRIPTOR` environment variable override the file. The
descriptor is resolved once and reused by startup checks, task sessions,
notebook summaries, and merge-train conflict repair.

```json
{
  "worker": {
    "dialect": "generic",
    "isolation_args": ["--isolated"],
    "cleanup": {"command": ["myagent", "session", "rm", "{session_id}"], "timeout": 30},
    "version_probe": false,
    "env": {"MYAGENT_NO_TELEMETRY": "1"},
    "commands": {"models": ["myagent", "models"]}
  }
}
```

| Key | Meaning |
|---|---|
| `dialect` | `opencode` (default) or `generic`. An unknown name is rejected at startup. |
| `isolation_args` | Argument list for an isolated run. Generic default: empty. OpenCode ignores it and derives `--standalone` from its own version. |
| `cleanup` | Optional `{command, timeout}` object. `{session_id}` is replaced by one argument. Generic default: no cleanup, even when a session id was reported. OpenCode defaults to `session delete`. |
| `version_probe` | Run `--version` for diagnostics. Generic default: false. Only the OpenCode dialect parses or reports an OpenCode major. |
| `env` | Extra environment variables. OpenCode adds `OPENCODE_DISABLE_AUTOUPDATE=1`; a generic adapter gets only what it declares. |
| `commands.models` | Read-only model list command. When absent, the model check is unknown, not passed. |
| `commands.session_list` | Read-only active-session command. When absent, the concurrency check is skipped, not treated as success. |

Arguments are passed as separate argv elements; ghflow never shell-interpolates
an isolation flag, a path, or a session identifier. Cleanup runs only when it is
declared and a session id exists. A nonzero result, a timeout, or a spawn
failure prints one bounded warning naming the worker and operation and does not
replace the task result or discard a valid notebook summary. Diagnostics name
the resolved worker and dialect; an unreadable version is reported as
unreadable, never as a measured OpenCode major.
Local models are the default for a reason: an unattended run should not bill a cloud API on its own. When a task needs a homelab gateway such as Otari, or a cloud provider on purpose, pass `--allow-remote-models`. The run then accepts any `provider/model` and prints a startup line naming the non-local models and noting that they may incur cost. Local stays the normal path; the flag marks the exception.
The runner loads one model at a time. It loads `--model` for implementation, then loads `--review-model` for review. The swap takes time. If both flags name the same local model, the review is a fresh same-model session. Record the waiver in the run summary.
The runner unloads the LM Studio models with `lms unload --all` before a step that uses a different local model. The unload costs a reload. Set the `no_model_unload` key to `true`, or set `GHFLOW_NO_MODEL_UNLOAD=1`, to skip the unload in tests or on a shared server.
For a `llama.cpp/` provider the runner prepares the router instead of unloading in one call. It unloads every other loaded model, waits until the router reports the slot free, loads the session's model, and waits until the router reports it `loaded`. The endpoint and key come from `LLAMA_CPP_BASE_URL` and `LLAMA_CPP_API_KEY`, then from the OpenCode provider block. The model alias maps to the provider entry's `id`, because the router accepts only full model IDs. `no_model_unload` also skips this preparation. A session that fails because its model "is not running" is a transient router state: the runner prepares the model once and retries the session once. A stopped worker container still halts the run.
Check the installed local models with `lms ls` and the OpenCode names with `opencode models`. Use `--provider lmstudio` with a bare model ID. For example:

```sh
/PATH/TO/ghflow/bin/ghflow-runner --project OWNER/NUMBER --hours 8 \
  --model lmstudio/qwen3.8-27b-mlx@4bit --review-model lmstudio/recursivesi/flint
```

### Boards that span repositories

A project can hold issues from several repositories. The runner gives each selected issue its own checkout, so facts, gates, worktrees, and pull requests use that issue's repository.

Resolution order for each issue's `OWNER/REPO`:

1. `--checkout-repo OWNER/REPO=PATH` (repeatable).
2. The `GHFLOW_CHECKOUTS` JSON object.
3. The `checkouts` object in `~/.config/ghflow/ghflow.json`.
4. The controller checkout when its `origin` matches.
5. A full clone under the checkout root.

The root comes from `--checkout-root`, then `GHFLOW_CHECKOUT_ROOT`, then `checkout_root` in the config, then `~/.local/share/ghflow/checkouts`. A mapped path or clone path is used only when `git remote get-url origin` matches the issue repository. A path with another origin is an error. A clone failure stops the run before a session and names the repository, path, and error.

The runner works one issue and one repository at a time. Do not run two repositories concurrently. `worktree create`, `prepare`, and `ensure` accept `--checkout PATH` and refuse an issue from another repository. `--exclude` accepts a bare number, `OWNER/REPO#N`, or an issue URL; a bare number excludes that number in every repository.

A local model can take minutes to process a large context. The runner logs a warning after 120 seconds without events. It stops a step after `--step-idle-timeout` seconds (default 900). A local-model step uses the greater of that value and `--local-step-idle-timeout` (default 1800), because a local endpoint can stay silent for longer than the base limit. Set `--local-step-idle-timeout` to change the local tier.
OpenCode reports a background job with a `background_wait` event, and the runner also records a shell call that starts one with `background: true` or reports a job id in its output. While a job is active, turns spent waiting on it do not charge the write-free tail budget, so a `make check` or `make test` started in the background cannot stop a session that already committed. The worker stream has no per-job exit event, so the active set clears at the next `edit` or `write`, or at the session end. When the `background_wait` is the last event, the runner treats the session as busy and gives it one extra idle window before it stops the step. The abort reason names the job. A review directive also warns against starting `make run` or another command that does not exit. On macOS it runs under `caffeinate` so the machine does not sleep.

When `facts` reports stale sources on `origin`, the runner warns before the first issue and records a `facts_drift` monitor entry. It never writes `.ghflow/project.md`. Drift is computed at read time from `git diff --name-only since..HEAD -- <sources>`, so no hash ledger and no refresh pull request exist (#553). The run continues with the stale-source note in every handoff, which tells the worker to read the current files. `--require-facts-refresh` stops the run before the first issue instead.

On a board that spans repositories, the runner reports facts drift for the controller checkout only. Each item session reads its own worktree's `.ghflow/project.md`. The run summary lists every checkout the run used, with its repository and source.

The runner writes `monitor.json` and `monitor.md` to the run notes directory. The report names the preflight, per-step, post-step, and final checks, their states, and their evidence. It prints one status line at each phase boundary and every `--monitor-interval` seconds (default 300). A stop-level failure stops the run; a data-only failure records an alert. `--monitor-endpoint` probes `LLAMA_CPP_BASE_URL` for the endpoint check. The run summary lists every alert. A detached run also writes `heartbeat.json` at each monitor write and records its path, pid, time, and age in `monitor.json`.
For a parent issue, pass `--parent OWNER/REPO#NUMBER`; repeat `--parent` for several parent issues.
Parent selection skips children labeled `triage:needs-attention`, and children whose open native blocker has no open PR.
A child with one open native blocker starts when that blocker has an open PR. A child with more than one open blocker waits.
It orders the rest by board Priority, then Size, then issue number.
It creates a stack only for a native blocked-by link. A stacked PR stays a draft until the base merges and the operator retargets it.
Use `--require-label triage:ready` to keep a run to ready children, and `--exclude 1294,1295` for one-off exclusions. Do not use an `impl:*` label. The model-fit labels are retired. The session turn cap is 150 unless `--max-turns` is set. The runner warns when a step reaches 60% of the session model's declared context window, including cached prompt tokens. It reads that window from the OpenCode provider config's `limit.context`, and for a `llama.cpp` model prefers the router's loaded `context_length` when the endpoint answers. When the window is unknown it warns at 200000 tokens. `--context-warn-tokens N` sets an absolute warning level that wins over both. `--max-context-tokens N` stops a session at a step boundary at that token count (default 0, off). The runner refreshes the ctags index for the subject checkout when it is missing or stale, so symbol lookups use definitions rather than a git-grep fallback.

Worker sessions inherit `GHFLOW_CLI`, so the CLI path is available and a worker does not need to re-export it. OpenCode shell commands can start in the project checkout rather than the task worktree. The runner tells workers to `cd` to the worktree or use absolute paths. It warns when the primary checkout changes during a session, and after a read-only review session it restores the paths that session changed: the review contract is read-only there, so a `git checkout`, a copy, or an editor write is undone. A path that was already modified before the session is left alone, because the runner cannot tell the user's edit from the session's. `git show <sha>:<path>` reads an older revision without touching the checkout. When the project facts declare `generated` paths, the runner leaves them out of the automatic commit and restores their tracked files in the worktree after publishing. `tags brief SYMBOL...` returns compact definitions and file outlines. `tags find SYMBOL --refs` returns definitions and references. `tags outline FILE` returns compact line ranges. `review inspect` includes the PR checks, reviews, and verdicts; use `--no-gate` when the runner already ran `make check` at the head.

Runner session commits carry a `Ghflow-Session` trailer. The value is the session log path relative to the notes root, such as `runner-20261122-101500/session-implement-issue-20261122-101733`.
The runner sets an isolated `core.hooksPath` for the session and wraps the repository's own hooks, so those hooks still run. The runner's own auto-commit adds the same trailer.
A commit outside a runner session has no trailer, and `--no-verify` skips the hook.

When the repository has Discussions and a `Lab Notebook` category (slug `lab-notebook`), the runner publishes a run notebook: it starts or reuses the day's `Run notebook YYYY-MM-DD` thread, appends one note for each session, and appends the run result. One short model call summarizes each session log; when that call fails, the note states the step and outcome. The runner also comments "Work started" on the issue when implementation begins. Use `--narrative-category SLUG` for another category, or `--no-notebook` to disable the thread and its model calls. When Discussions are disabled or the category is missing, the runner prints the reason once and continues with the local notes and the issue checkpoint.

`make test-runner-integration` runs one real `opencode run` through `run_session` against `tests/support/fake_model.py`, a scripted OpenAI-compatible server.
It checks that the runner reads the session ID, counts a turn, writes the log, and deletes the session. It skips when `opencode` is absent or older than 2.x.
It is not part of `make check`, because CI does not install OpenCode.
In the morning, `gh pr list --author MACHINE_LOGIN` lists the delivered PRs, and the project's needs-attention view, or `gh issue list --label triage:needs-attention`, lists the parked issues with their questions as comments. The park comment names the next step: fix the preparation, or retry with a different local model or a person. Do not use a cloud model. When a step fails in both its session attempts, the park record names the observed cause (endpoint idle, background job wait, context limit, session time limit, or worker failure), the session IDs, and the last-event age.

The runner runs one session at a time and deletes each OpenCode session after its step. It holds `~/.local/state/ghflow/runner.lock` for the run and refuses to start while another runner holds it. Set the `runner_lock` key, or `GHFLOW_RUNNER_LOCK`, to name a different lock file. The runner tests use it so that they never take a live runner's lock. It also refuses to start while an unattended OpenCode session was active in the last 30 minutes; pass `--allow-concurrent` only on purpose. It starts OpenCode with `OPENCODE_DISABLE_AUTOUPDATE=1`.

To keep the transcripts, run `tools/research/export_opencode_sessions.py "Queue runner"` from the project checkout after the run ends. It exports sessions with `opencode export` and writes `session-ID.json` files into `opencode-sessions/` or the `--out` directory.
`tools/research/trial_stats.py DIR` summarizes those exports for a trial record. It reports each session's times, output tokens, largest context, reference reads before the worktree, other reads, shell commands by kind, amends, and force pushes, and the coordinator's dispatch timeline. `--watch TEXT` counts mentions of a string, such as the configured default model, and `--json` prints the raw figures. It reads OpenCode 1.x and 2.x exports.

## Machine account access

The repository owner grants access before an agent works in the repository or project board:

- Add the machine user as a repository collaborator with Write access.
- For a user-owned project board, add the machine user as a writer with `tools/ops/add-board-writer.sh OWNER PROJECT_NUMBER LOGIN`.

Resolve the script from the source checkout containing the entry skill. Do not resolve it from the target project.
Check the active identity with `"$GHFLOW_CLI" identity` and `"$GHFLOW_CLI" exec -- gh api user`. Expect `ready: true` and the configured login.
The [identity reference](../references/shared/identity.md) supplies runtime configuration and credential handling.
The [identity research and trials](research/agent-identity.md) document records the adoption evidence and historical limits.
