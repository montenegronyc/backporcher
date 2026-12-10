# CLAUDE.md — Backporcher

Backporcher is an autonomous build harness. A repo's `backporcher.toml` says how
to build and test it; `backporcher/features.json` says what "done" means, feature
by feature. The orchestrator loop runs one coding agent per feature and a
**deterministic gate** — the project's real build, tests, lint, plus an integrity
check — decides whether that shift's commits survive. No model is asked whether
the work is good.

Read `docs/harness-merge-plan.md` before changing the gate, the feature list, the
orchestrator loop, or anything else the harness merge touched. It records the four
decisions the design rests on, and changing one of them means re-reading the rest.

## The one thing not to undo

**An agent cannot record its own result.** It has no route to a feature's `passes`
flag, and the shift prompt never asks whether it finished. The gate runs the
feature's verify command itself and records the outcome. Every arrangement where
the agent reports its own success has failed, in this tree and in the harness this
came from: the agent either forgets the step (turning a finished feature into a
no-op, which then burns its remaining attempts redoing done work) or claims a pass
the tests do not support.

If you find yourself adding "and tell us when you're finished" to a prompt, that
is this rule being re-litigated.

## Architecture

```
backporcher plan                          # write the feature list
  → backporcher/features.json             # the definition of done, committed
backporcher run
  → preflight: list parses, tree clean, not on main, baseline gate GREEN
    → loop, until DONE or STOP:
       gate.begin()      pick the first feature whose dependencies passed,
                         choose its model, snapshot what was passing
       store.start()     charge an attempt, collect earlier failures
       run_shift()       ONE agent, ONE feature, PreToolUse guard installed
       gate.judge()      1. committed something, tree clean?
                         2. integrity: satisfied the spec, or edited it?
                         3. the feature's verify, run by us
                         4. the project gate: build, test, lint
                         → accept, record the pass, commit
                         → or keep the diff, discard EVERY commit, record
                           why, escalate the model next time
       evaluator         every `eval_every` passes (or at once for
                         `review: true`): does the test test anything?
                         May only reopen a feature.
```

## The gate's order, and why

Checks run cheapest-first and short-circuit. Once a shift is going to be rolled
back there is nothing to learn from also running a ten-minute test suite.

1. **Tree clean, something committed.** Uncommitted work means the shift did not
   finish; taking it leaves the next shift starting from a state nothing verified.
   Nothing committed at all is a no-op, counted towards the stall limit rather
   than punished.
2. **Integrity** (`src/integrity.py`). Spec immutability, protected paths, deleted
   test files, declared test count, added suppressions.
3. **The feature's own verify.** The question the agent is never asked.
4. **The project gate** from `[gate]`: build, then test, then lint. Build first —
   a compile error makes every test failure after it noise.

## Two layers of protection, and why both

| | Can be bypassed? | Buys |
|---|---|---|
| `src/guard_hook.py` (`PreToolUse`) | Yes — a shell heredoc, an unmatched tool shape | A *useful* failure: "that file is protected, block the feature instead", while the agent can still act on it |
| `src/integrity.py` (after the shift, against git) | No | Correctness, at the cost of discarding a whole shift |

This is not belt-and-braces for its own sake. A `lstrip("./")` bug let every
dotfile past the hook — including `.github/` — and the integrity check would
still have rejected the shift. See
`docs/solutions/lstrip-is-not-removeprefix.md`.

Only **added** lines are scanned for suppressions. Failing every shift over a
repo's inherited debt would stop a run on its first iteration.

## Model escalation

Deterministic, free, and identical between runs — which matters, because the
question "is haiku worth a shift on this repo" cannot be answered if the
selection is itself a coin-flip. This replaced a haiku triage call.

| | Starting tier |
|---|---|
| `difficulty: trivial` | haiku |
| `difficulty: standard` (default) | sonnet |
| `difficulty: hard` | opus |
| `review: true` | always the top tier |

Each rejected shift escalates one tier, clamped by `[agents].model_floor` and
`model_ceil`. A wrong difficulty guess costs one shift, not the feature. After
`max_attempts` the feature is blocked for a human; `backporcher stats` shows
acceptance rate per model, which is how the floor stops being guesswork.

## Verdicts

| Verdict | Meaning | Stall? | Attempt charged? |
|---|---|---|---|
| `accepted` | All four checks green. Pass recorded and committed. | reset | yes |
| `rejected` | Something failed. Diff kept, every commit discarded, reason recorded. | +1 | yes |
| `no-op` | The agent committed nothing. | +1 | yes |
| `blocked` | The agent said the feature cannot be done as specified. | no | **refunded** |

A self-block is the outcome worth having — the agent noticed the spec was wrong
instead of guessing — so it is not a failure, and the attempt is refunded because
the feature will be retried once a human clarifies it and must not arrive already
out of budget.

The ordering on that path is **roll back, THEN block, THEN commit**, and it is
wrong in the obvious arrangement: blocking first writes the block into the
feature list and the rollback then throws it away, so the feature comes back
unblocked to be attempted again. There is a comment saying so in
`src/orchestrator.py`; leave it there.

## Where state lives

Two stores, one writer per fact. Do not add a second copy of either.

| Fact | Home | Why |
|---|---|---|
| `passes`, `blocked`, notes | `features.json`, committed | Reviewable, diffable, human-editable; the git-visible record of what was built |
| Attempts, failure logs, counters, rejected diffs | `backporcher/state/`, **gitignored** | A rejected shift is rolled back hard. The record of the attempt that just failed must survive that, or the next shift repeats it |
| Shift history: model, verdict, duration, attempt | SQLite `shifts` table | What a feature cost — `status` and `stats` |

`run_state.py` is one tiny file per counter rather than a database row, on
purpose: `cat backporcher/state/stall` works when the connection, the process and
the agent are all gone.

## Key Files

All modules are under 300 lines where possible (hard ceiling 450).

### The harness
| File | Purpose |
|------|---------|
| `src/orchestrator.py` | The loop, and preflight |
| `src/gate.py` | The judge: integrity → verify → project gate → accept or roll back |
| `src/integrity.py` | Did the shift satisfy the spec, or edit it? |
| `src/guard_hook.py` | `PreToolUse` hook, run as `python -m src.guard_hook` |
| `src/features.py` | `FeatureStore`: the only way to read or mutate the feature list |
| `src/feature_model.py` | `Feature`, `StatusCounts`, and the difficulty ladder |
| `src/evaluator.py` | Adversarial review; may only reopen |
| `src/shift.py` | The shift prompt, and launching one agent |
| `src/agent_permissions.py` | What a shift may run without asking, and what it never may |
| `src/agent_health.py` | "The agent could not run" (sign-in, usage limit) — stop, never judge |
| `src/project_config.py` | `backporcher.toml` |
| `src/project_init.py` | `init`'s build-system detection; never invents a gate command |
| `src/run_state.py` | The loop's counters, outside git |
| `src/run_lock.py` | One run per repo |
| `src/mac.py` | Re-exec under `caffeinate` |
| `src/prompts.py` | Every prompt template, including the shift and evaluator ones |

### CLI
| File | Purpose |
|------|---------|
| `src/cli.py` | `main()` argparse entry point |
| `src/cli_run.py` | `run`, `reopen`, `unblock`, `block` |
| `src/cli_init.py` | `init` |
| `src/cli_plan.py` | `plan`, including `--from-issues` |
| `src/cli_tasks.py` | `status`, `fleet`, `cancel`, `cleanup` |
| `src/cli_control.py` | `approve`, `hold`, `release`, `reject`, `edit`, `requeue`, `escalate`, `pause`, `resume` |
| `src/cli_repo.py` | `repo add/list/verify/learnings` |
| `src/cli_stats.py` | `stats` |
| `src/cli_render.py` | Tables: tasks, shifts, detail, logs |
| `src/cli_theme.py` | Design tokens: primitives → semantic → component |
| `src/task_actions.py` | Task mutation rules, web-free, behind the CLI |

### Kept from the issue pipeline
Reachable and used, but no longer driven by a daemon. The orchestrator will grow
into `navigation` and `repo_intel` in Phase 4.

| File | Purpose |
|------|---------|
| `src/dispatch.py`, `src/dispatch_helpers.py`, `src/dispatcher.py` | Task lifecycle and the re-export hub |
| `src/agent.py` | `run_agent`, `run_verify` |
| `src/backends/` | Multi-agent Protocol: Claude, Kimi, Codex, Gemini, OpenCode |
| `src/graph/` | Tree-sitter dependency graph, blast-radius BFS |
| `src/navigation.py` | Graph-informed file map for an agent |
| `src/review.py` | `create_pr`, and the old coordinator review |
| `src/safety.py` | Secret and dangerous-pattern scanning |
| `src/circuit_breaker.py` | Per-repo failure-rate protection |
| `src/repo_intel.py` | Stack detection, per-repo learnings |
| `src/github.py`, `src/github_base.py`, `src/github_pr.py` | `gh` CLI wrappers |
| `src/notifications.py` | Webhooks; `notify_run_event` is the harness's sync path |

### Data layer
| File | Purpose |
|------|---------|
| `src/db.py` | Async `Database` — SQLite, WAL, write lock |
| `src/db_sync.py` | Sync `SyncDatabase` — the CLI and the orchestrator |
| `src/db_schema.py` | Version constants and DDL |
| `src/db_migrations.py` | `_migrate_sync` — v1→v10 |

## Database

SQLite with WAL at `data/backporcher.db`. **Schema version 10.**

Tables: `repos`, `tasks`, `task_logs`, `metrics`, `repo_learnings`,
`system_state`, `schema_version`, `shifts`.

### Migrations — two traps, both of which have fired

1. **A migration that cannot be re-run strands a database.** SQLite commits DDL
   immediately, so when a later statement fails the columns have already landed
   while the version has not. v9 did exactly this and made every CLI command
   crash on connect. All DDL goes through `_add_column`; the version is written
   with `_set_version`, never a bare `UPDATE`. See
   `docs/solutions/migration-v9-not-idempotent.md`.
2. **The fresh-database path and the migration path are two copies of one
   schema.** The `version == 0` branch *returns*, so none of the `version < N`
   blocks run for a new database. v10's `shifts` table was added to the migration
   path only, and every new database was missing it. A new table must be added to
   BOTH. `tests/test_migrations.py` compares the two paths' tables.

Tests assert against `SCHEMA_VERSION`, never a literal, so a migration does not
break them.

## Configuration

`backporcher.toml` configures the **repo**; environment variables configure the
**machine**. Nothing is read from both — a value with two homes drifts the first
time one copy moves.

```toml
[project]
name = "my-project"

[gate]                       # every command must exit 0; build → test → lint
build = ["cargo build"]
test  = ["cargo test"]
lint  = ["cargo clippy -- -D warnings"]

[guard]
protected    = ["CLAUDE.md", "TestPlans/"]
no_cheats    = ["XCTSkip", "allow(clippy"]
test_patterns = []           # defaults cover seven languages

[agents]
default_backend = "claude"
model_floor = "haiku"
model_ceil  = "opus"
max_parallel = 1

[features]
file = "backporcher/features.json"
max_attempts = 3
eval_every = 8
stall_max = 4
```

`backporcher.toml` and `.github/` are protected whatever `[guard].protected`
says, and a repo's list is ADDED to that, never substituted for it. An agent that
can edit the gate commands, its own feature list, or the guard's allowlist can
pass every check without writing any code. This is the one setting a repo cannot
loosen.

`[guard].test_patterns` defaults are deliberately **precise rather than broad**: a
dropping test count rejects a shift, so a pattern matching a bare `test(` would
turn ordinary refactoring into a rejection. They were checked against eight real
test declarations and four over-match traps. Add a dialect; do not loosen them.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BACKPORCHER_BASE_DIR` | `~/backporcher` | Database and logs |
| `BACKPORCHER_DB_PATH` | `<base>/data/backporcher.db` | Database |
| `BACKPORCHER_TASK_TIMEOUT` | `3600` | Per-shift agent timeout |
| `BACKPORCHER_DEFAULT_MODEL` | `sonnet` | Fallback model |
| `BACKPORCHER_MAX_CONCURRENCY` | `2` | Legacy task executor only |
| `BACKPORCHER_ALLOWED_USERS` | (required for `--from-issues`) | Issue-author allowlist |
| `BACKPORCHER_GITHUB_OWNER` | — | GitHub org/owner |
| `BACKPORCHER_WEBHOOK_URL` | (none) | Slack/Discord-compatible |
| `BACKPORCHER_WEBHOOK_EVENTS` | `hold,failed` | `hold` = feature blocked, `failed` = run stopped |
| `BACKPORCHER_NAVIGATION_ENABLED` | `true` | Graph-informed navigation context |

## Security Model

Agents run as the user, on the user's Mac. The `sudo -u` / `prlimit` sandbox and
the systemd hardening are gone — that layer existed to defend a shared Linux host
and bought nothing locally. What remains:

- **The guard and the integrity check** (above) bound what an agent may change.
- **`clean_agent_env()`** (`src/constants.py`) strips secrets and agent-unsafe
  variables from every agent subprocess — API keys, GitHub tokens, SSH agent
  sockets, git credential helpers, and `CLAUDECODE` (which would make Claude
  Code think it is a nested session).
- **`gh` runs only in the orchestrator**, never in an agent.
- **Agent output is untrusted** and truncated before storage.
- **Graph data is wrapped** in `<graph-context>` delimiters with `VERDICT`
  stripped, so a malicious function name cannot steer a review.
- **A run refuses `main`/`master`** unless forced: a rejection rolls the tree back
  hard and would discard uncommitted work.
- **`[guard].protected` is a floor, not a ceiling** (above).

## Build Verification

A repo's `[gate]` commands are the gate. The older per-repo `verify_command`
(`backporcher repo verify <name> <cmd>`) still exists for the task pipeline.

```bash
backporcher repo verify <name> <command>   # set
backporcher repo verify <name>             # clear
backporcher repo learnings <name>          # recorded learnings
```

## Safety Scan, Circuit Breaker, Reflection

Unchanged from the task pipeline and still available: `src/safety.py` scans
changed files for secrets (BLOCK) and dangerous patterns (WARN);
`src/circuit_breaker.py` holds tasks for a repo whose recent failure rate exceeds
70% over an hour, half-opening after 30 minutes; `src/reflection.py` runs a cheap
haiku diagnosis before a retry. The harness loop does not call these yet — its
equivalent of reflection is the failure log handed to the next shift, which costs
nothing and is not a model's guess.

## CLI Commands

```bash
backporcher plan                     # write a feature-list skeleton
backporcher plan --show              # counts, what runs next, what is blocked
backporcher plan --from-issues O/R   # populate from labelled GitHub issues

backporcher run                      # the orchestrator loop
backporcher run --once               # one shift
backporcher run --max-iterations N
backporcher run --skip-baseline-gate # only if you know HEAD is green
backporcher run --allow-any-branch   # permit main/master (rollback risk)
backporcher run --parallel N         # declines; Phase 3

backporcher status                   # shift history, then tasks
backporcher status <task_id>         # one task in full, with its log
backporcher stats                    # pipeline performance
backporcher fleet                    # active task overview

backporcher block   <ID> "<reason>"  # set a feature aside
backporcher unblock <ID> "<reason>"  # requeue it, attempts refunded
backporcher reopen  <ID> "<reason>"  # undo a pass (the evaluator calls this)

backporcher repo add <url>           # register a repo
backporcher repo list
backporcher approve|hold|release|reject|edit|requeue|escalate <task_id>
backporcher pause|resume
backporcher cancel|cleanup <task_id>
```

### Shift verdict badges

| Badge | Verdict |
|-------|---------|
| `PASS` | accepted |
| `RJCT` | rejected, rolled back |
| `NOOP` | the agent committed nothing |
| `BLOK` | the agent set the feature aside |

## The shift prompt

`src/prompts.py` → `SHIFT_PROMPT_TEMPLATE`, adapted from `harness/SESSION.md`.

```
You are ONE shift in a long relay...        ← no memory; the files are the memory
## Ground truth                             ← you do not record the result, and cannot
## Project context / Learnings / Navigation ← thin for now; Phase 4
## Previous attempts on this feature failed ← what earlier shifts got wrong
## Your feature                              ← id, title, behavior, verify
## How to work                               ← test first, watch it fail, then implement
## Rules                                     ← never skip, suppress, push or reset
## If you cannot do it                       ← BLOCKED: <reason>
## Finish                                    ← append to progress.md, commit, one line
```

The previous-failures section is load-bearing. An agent that cannot see the last
attempt reliably repeats it.

## The evaluator

The gate answers "do the tests pass". It cannot answer "do the tests test
anything" — a tautological assertion, a mock of the thing under test, or a filter
matching zero tests all pass a gate cleanly.

- **Always the strongest model.** A cheap model asked to find subtle vacuity finds
  none and reports everything fine, which is worse than not asking.
- **It can only reopen.** Not mark passing, not fix, not commit. Enforced by the
  guard's evaluator role, and the harness commits its report on its behalf —
  discarding anything else it touched.
- **It must name the mutation that would survive the test.** "This looks weak"
  gets ignored. "Deleting the encoder change keeps it green" is checkable.

## Known Gotchas

- **A red baseline stops everything.** `run` refuses to start unless the project
  gate passes on the baseline. From red, the first shift is rejected for breakage
  it did not cause, and so is every shift after it. `--skip-baseline-gate` only if
  you are certain.
- **The baseline tag.** `backporcher-baseline` is what integrity compares against.
  It is set once per run and reused if present. Editing the feature list or the
  gate config mid-run means re-tagging it by hand, or the integrity check rejects
  your own change.
- **Gate-only features.** An issue-sourced feature has no `verify`, so the project
  gate is its only judge: it catches a regression but cannot tell whether the
  feature was built. `plan` and `plan --show` say so loudly. Do not quietly treat
  these as equivalent.
- **The feature list must be committed after every write.** A pass recorded, a
  feature auto-blocked, a feature set aside — each edits a tracked file, and an
  uncommitted edit makes the next `begin()` see a dirty tree and stop the whole
  run. Everything goes through `gate.commit_feature_list`.
- **Array order is execution order.** `next_workable` returns the FIRST workable
  feature, not the best one. The plan's author chose the sequence.
- **"Nothing workable" is not "done".** Features stranded behind a blocked
  dependency stop the run with a reason; reporting DONE there would claim success
  on an unfinished run.
- **`lstrip` is not `removeprefix`.** A multi-character `lstrip` argument is
  almost always a bug. It let every dotfile past the guard. See
  `docs/solutions/lstrip-is-not-removeprefix.md`.
- **CLAUDECODE env var:** must be unset in agent subprocesses or Claude Code
  detects a nested session. `clean_agent_env()` strips it.
- **Model selection:** sonnet struggles with multi-file refactoring and may commit
  only auto-generated files. Mark such features `hard`. See
  `docs/solutions/opus-for-complex-refactoring.md`.
- **Graph DB corruption:** delete `.code-review-graph/` and it rebuilds.
- **Graph build on large repos:** the first full build can take minutes on 10k+
  files; later runs are incremental. Files over 1MB are skipped.
- **Graph prompt injection:** names from the graph reach a prompt. `VERDICT` is
  stripped, names capped at 120 chars, data wrapped in untrusted-data delimiters.
- **Safety scan `eval()` false positives:** matches `ast.literal_eval()`. WARN,
  not BLOCK.
- **SQLite write lock:** all async writes go through one `asyncio.Lock`; SQLite
  does not handle concurrent writers well even in WAL mode.
- **Git identity in worktrees:** set explicitly per worktree; a global gitconfig
  may not be inherited.

## Solutions Directory

`docs/solutions/` is the institutional knowledge base. Every solved problem becomes searchable documentation. Before starting work on a problem, search solutions first:

```bash
grep -r "relevant keyword" docs/solutions/
```

After solving a non-trivial problem, capture it using the template at `docs/solutions/TEMPLATE.md`. Include: problem, root cause, solution code, prevention strategy.

## Development

```bash
# Install in dev mode
pip install -e .

# A single shift, against this repo's own feature list
backporcher run --once

# Python 3.11+ required (tomllib)
# Dependencies: aiosqlite, rich, tree-sitter, tree-sitter-language-pack, networkx
```

This repo has its own `backporcher.toml` and is its own first test case. Its gate
is `import src.cli`, `pytest`, `ruff check` and `ruff format --check`; all four
must be green before a run starts.

The codebase is intentionally minimal — no ORM, no task queue library, no graph
orchestration framework. Just sqlite + subprocess + Tree-sitter + the `gh` and
`claude` CLIs.

## Linting

**Always run `ruff check .` and `ruff format --check .` before committing.** Fix all issues before the commit — never push code that fails lint or format checks. Config is in `pyproject.toml`.

## Documentation Rules

When committing and pushing changes that meaningfully affect project structure or functionality, always update both `README.md` and `CLAUDE.md` in the same commit. "Meaningful" means: new features, changed architecture, new config options, new CLI commands, changed file purposes, or new known gotchas. Cosmetic changes (formatting, typos, internal refactors with no API change) do not require doc updates.

## The documents, and when to open one

`CLAUDE.md` is the only file guaranteed to be read at the start of a session, so
it is the index. A document nothing points at does not get opened — see the
breadcrumb rule in `~/.claude/CLAUDE.md`. `tests/test_doc_breadcrumbs.py` fails
if this table drifts.

| Document | Open it when |
|---|---|
| `docs/issue-to-pr-design.md` | Building the `issues` command: issues → parallel agents → reviewed, CI-green PRs; or anything about parallelism, the scheduler or the reviewer. |
| `docs/harness-merge-plan.md` | Working on the gate, features.json, the orchestrator loop, or anything the harness merge touched. |
| `docs/docker-install-notes.md` | Setting up or debugging the multi-agent backends. |
| `docs/ui-design-principles.md` | Designing any Backporcher interface — the CLI tables, a future TUI. |

`docs/archive/` is superseded. Do not act on it.
