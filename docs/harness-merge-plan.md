# Merging the shipular-harness methodology into backporcher

Status: **Phases 1 and 2 are done** (2026-11-09). Phases 3 and 4 are specified
here but not built; `backporcher run --parallel N` declines and says so.

## Why

Two systems solved overlapping problems from opposite ends.

**backporcher** has the infrastructure: multi-backend agent abstraction, a
Tree-sitter code graph with blast-radius analysis, a SQLite state machine, a
learning loop, safety scanning, circuit breaking. Its weakness is the judge — an
LLM coordinator decides whether a PR is good, and an LLM asked "is this done?"
says yes far too often.

**shipular-harness** was ~400 lines of shell and Python with no infrastructure at
all, and it completed 57 of 58 features over one weekend on a real Swift/Rust
codebase with zero false positives. Its strength is exactly backporcher's
weakness: the judge is `gate.sh`, which runs real builds, real tests, real lint
and a real integrity check, and throws away every commit from a shift that
fails. An agent claiming done does not make it done.

The merge takes the harness's judgement and backporcher's infrastructure, drops
the Linux/VM/sandbox layer (this runs on Lee's Mac), and adds parallelism the
harness never had.

## The four decisions that shape this

Settled 2026-11-09. Changing one of these means re-reading everything below.

1. **Issues become features.** There is ONE orchestrator loop. GitHub issues are
   an alternate way to populate `features.json` (`backporcher plan
   --from-issues`), not a second pipeline. The issue poller, CI monitor and
   auto-merge loops are retired; PR creation survives as the landing step for
   issue-sourced work. The old loops are recoverable from git history — see the
   commit that deletes them.
2. **`features.json` owns pass/blocked state.** It is the committed,
   human-editable definition of done *and* the record of what passed. SQLite
   owns attempt history, timings, logs and metrics. One writer per fact. The
   harness's "the files are the memory" property is what makes a crashed run
   resumable, and it survives `git reset --hard` because run state lives in a
   gitignored sibling directory.
3. **The gate judges, not the LLM.** Build + test + lint + integrity, from
   `backporcher.toml`. The coordinator review becomes the *periodic adversarial
   evaluator*, which can only reopen features, never approve them.
4. **Phase at a time.** Phases 1+2 land and get reviewed before parallelism.

## Phase 1 — strip and restructure

- Delete the Linux/VM layer: systemd units, `docker-compose.example.yml`,
  `scripts/setup-sandbox.sh`, `scripts/configure.sh`, and all `sudo -u` /
  `prlimit` sandboxing. Agents run as Lee. Long runs are wrapped in
  `caffeinate -ims`, taken from the harness's `start.sh`.
- Retire the aiohttp dashboard (`dashboard.py`, `dashboard_sse.py`,
  `dashboard_api.py`, `static/`, `backporcher-theme.css`). `dashboard_actions.py`
  stays as the mutation layer behind the CLI. `backporcher status` prints a
  `rich` table. The web UI can come back later.
- `backporcher.toml` becomes the per-repo config: `[project]`, `[gate]`,
  `[guard]`, `[agents]`, `[features]`. Environment variables keep controlling
  machine-level things (paths, credentials); the toml controls everything a
  second user would need to change per repo.
- `features.json` becomes a first-class task source, ported from
  `harness/features.py`. `backporcher plan` writes a skeleton.

## Phase 2 — the methodology

- **The gate** (`src/gate.py`). After a shift: integrity check → re-verify every
  newly-claimed pass → run `[gate]` build/test/lint → accept, or
  `git reset --hard` to the pre-shift commit and record why. The next shift is
  shown the reason.
- **The integrity guard** (`src/guard_hook.py`). A Claude Code `PreToolUse` hook
  reading `[guard].protected` and `[guard].no_cheats` from `backporcher.toml`.
  It stops an agent from disabling tests, suppressing lint, or editing protected
  files *during* the session; the gate's integrity check catches whatever gets
  past it. Two layers because the hook can be bypassed and the gate cannot.
- **The adversarial evaluator** (`src/evaluator.py`). Every N passing features,
  an Opus agent reads the diff range and asks whether the tests actually exercise
  the stated behavior or pass vacuously. It may only write a report and reopen
  features. It never approves.
- **Model escalation.** `trivial→haiku, standard→sonnet, hard→opus`, plus one
  tier per rejected shift, clamped by `model_floor`/`model_ceil`. Replaces the
  Haiku triage call with something deterministic and free.

## What Phases 1 and 2 actually landed

Each of these is one commit, and the commit message carries the reasoning:

| Commit | What |
|---|---|
| `refactor: drop the Linux sandbox` | systemd, docker, `sudo -u`/`prlimit`, `agent_user` gone; `src/mac.py` added; the macOS PID-lock and migration-v9 bugs fixed |
| `feat: replace the web dashboard with rich terminal output` | aiohttp dashboard retired; `src/task_actions.py` extracted; `reject`/`edit`/`requeue`/`escalate` became commands; `cli_theme` + `cli_render` |
| `feat: backporcher.toml and features.json as the task source` | `project_config.py`, `features.py`, `feature_model.py`, `backporcher plan` |
| `feat: the deterministic gate` | `gate.py`, `integrity.py`, `run_state.py`; 27 tests playing eleven cheats |
| `feat: the integrity guard hook` | `guard_hook.py`; found and fixed the `lstrip` dotfile bypass |
| `feat: the orchestrator loop, the evaluator, and `backporcher run`` | `orchestrator.py`, `evaluator.py`, `shift.py`, `cli_run.py`, schema v10 |
| `refactor: retire the issue daemon` | six loops and `triage.py` deleted; PID lock became `run_lock.py`; `status` shows shifts |

Three departures from the original harness, all deliberate:

1. **The agent cannot record its own result.** The harness had each shift run
   `features.py pass <ID>` itself. The gate does it now. More faithful to "the
   gate decides" than the original, and it removes a step the agent can forget.
2. **The dispatcher is code, not a prompt.** `ORCHESTRATOR.md` *asked* an
   interactive session not to write code or argue with the gate. A loop cannot be
   talked round.
3. **The language-specific checks are configurable.** `[guard].test_patterns` and
   `[gate]` replace hardcoded `func test` / `swiftlint` / `cargo`.

Four bugs were found by writing the tests rather than by reading the code, which
is the only reason to trust the rest: migration v9 stranding the database, the
`lstrip` dotfile bypass, an auto-blocked feature leaving the tree dirty and
stopping the next shift, and the self-block ordering discarding its own block.

## Phase 3 — parallelism (not built)

**Superseded for issue work** by `docs/issue-to-pr-design.md` (2026-12-10),
which plans parallel worktrees per issue, each ending in its own PR.

Dependency-aware DAG scheduling over N worktrees; gate runs in the worktree;
pass means merge to the main branch, fail means roll back that worktree only. A
later finisher that conflicts gets rebased, and if the rebase fails its feature
is re-queued behind the other one. Pipeline the gate: while agent N codes, the
gate runs on N-1.

## Phase 4 — polish (not built)

`textual` TUI, and feeding `repo_intel`'s success/failure history into the
agent prompt alongside the harness's per-feature failure log.
(`backporcher init` with build-system detection landed 2026-12-10, along with
per-shift permission lists, a configurable evaluator model and the sign-in
preflight — the gaps between "ported" and "usable on another repo".)

## What is deliberately kept

`src/backends/` (the Protocol abstraction), `src/graph/` (used by the evaluator
now, not just review), `src/git_ops.py`, `src/safety.py`,
`src/circuit_breaker.py`, `src/prompts.py`, `src/github.py` and
`src/github_pr.py`.

## The harness this came from

`~/dev/shipular-harness/harness/` is the original, still on disk. `gate.sh`,
`features.py`, `hooks/guard.py` and the four prompt docs (`ORCHESTRATOR.md`,
`SESSION.md`, `EVALUATOR.md`, `PLANNER_CONTRACT.md`) are the reference
implementation. When a ported behavior looks arbitrary, read the original before
changing it — most of its oddities are scar tissue from a real failure.
