# Backporcher

An autonomous build harness. You write down what "done" means, feature by
feature, and it runs coding agents against that list until the list is finished
— judged by your real build, your real tests and your real linter, never by a
model's opinion of its own work.

```bash
backporcher plan          # write the feature list
backporcher run           # work through it
backporcher status        # what each shift cost
```

## Why the judge matters

Backporcher started as a GitHub-issue dispatcher whose reviewer was an LLM
reading a diff and deciding whether it was good. An LLM asked "is this done?"
says yes.

It was rebuilt around the methodology of a separate harness that completed 57 of
58 features over one weekend on a real Swift/Rust codebase with zero false
positives. The difference was not a better model or a better prompt. It was that
the judge was a shell script:

- The agent cannot record its own result. It has no route to the pass flag and
  is never asked whether it finished. The harness runs the feature's verify
  command itself.
- A shift that fails anything — the feature's verify, the project gate, an
  integrity check — has **every one of its commits discarded**, and the reason
  is handed to the next shift.
- The next shift runs on a stronger model. A wrong difficulty guess costs one
  shift, not the feature.

## How a shift works

```
backporcher run
  │
  ├─ preflight: feature list parses, tree clean, not on main,
  │             and the project gate is GREEN on the baseline
  │
  └─ loop:
       pick the first feature whose dependencies have passed
       choose its model (difficulty + one tier per failed attempt)
         │
         └─ ONE agent, ONE feature, in a sandboxed Claude Code session
            with a PreToolUse guard installed
                │
                └─ the gate decides:
                     1. did it commit, and leave the tree clean?
                     2. integrity — did it satisfy the spec, or edit it?
                     3. does the feature's verify command pass, run by us?
                     4. is the project gate green — build, test, lint?
                   │
                   ├─ all four → record the pass, commit, continue
                   └─ any one  → keep the diff, discard every commit,
                                 record why, escalate the model, retry
       every N passing features, an adversarial evaluator asks whether
       the tests actually test anything, and may reopen a feature
```

## The feature list

`backporcher/features.json` is the definition of done. It is committed, so it is
reviewable and diffable, and it is also the record of what passed.

```json
{
  "id": "ENC-001",
  "title": "23.976 to 25 conversion preserves duration",
  "difficulty": "standard",
  "behavior": "Converting a 10s 23.976fps clip to 25fps yields an output whose ffprobe duration is within one frame of 10s and whose r_frame_rate is 25/1.",
  "verify": "scripts/t.sh FrameRateTests/test_23976_to_25_duration",
  "depends_on": [],
  "review": false
}
```

Three rules decide whether a list is any good, and `backporcher plan` prints
them into the skeleton it writes:

1. **`behavior` names a measured outcome, not an implementation.** "ffprobe
   reports `r_frame_rate` 25/1", not "add a FrameResampler class".
2. **`verify` fails today.** The test it names usually does not exist yet — the
   agent writes it. A verify that already passes proves nothing, and a test
   filter matching zero tests "passes" vacuously, so prefer a runner that fails
   when nothing matched.
3. **One feature is one shift.** If the behavior needs the word "and", split it.

`difficulty` picks the starting model — `trivial`→haiku, `standard`→sonnet,
`hard`→opus — and each rejection escalates one tier. Set `review: true` where a
green test could still hide a serious bug (FFI boundaries, crash recovery);
those start at the top tier and trigger the evaluator immediately.

## Configuration

`backporcher.toml` in the repo configures the **repo**. Environment variables
configure the **machine**. Nothing is read from both.

```toml
[project]
name = "my-project"

[gate]                       # every command must exit 0
build = ["cargo build"]
test  = ["cargo test", "scripts/test-clean.sh"]
lint  = ["swiftlint lint --strict --quiet", "cargo clippy -- -D warnings"]

[guard]                      # what an agent may not touch or write
protected = ["CLAUDE.md", ".swiftlint.yml", "TestPlans/"]
no_cheats = ["XCTSkip", "swiftlint:disable", "#[ignore]", "allow(clippy"]

[agents]
default_backend = "claude"
model_floor = "haiku"        # raise to opt out of a model that is not earning its shifts
model_ceil  = "opus"
max_parallel = 1

[features]
file = "backporcher/features.json"
max_attempts = 3             # then the feature is blocked for a human
eval_every = 8               # passing features between evaluator runs
stall_max = 4                # iterations without progress before stopping
```

`backporcher.toml` and `.github/` are protected whatever `[guard].protected`
says. An agent that can edit the gate commands can pass every check without
writing any code.

| Variable | Default | Purpose |
|----------|---------|---------|
| `BACKPORCHER_BASE_DIR` | `~/backporcher` | Database and logs |
| `BACKPORCHER_TASK_TIMEOUT` | `3600` | Per-shift agent timeout |
| `BACKPORCHER_WEBHOOK_URL` | (none) | Slack/Discord-compatible notifications |
| `BACKPORCHER_WEBHOOK_EVENTS` | `hold,failed` | `hold` = a feature blocked, `failed` = the run stopped |
| `BACKPORCHER_ALLOWED_USERS` | (required for `--from-issues`) | Issue-author allowlist |

## Getting started

```bash
pip install -e .
```

Then, in the repo you want built:

```bash
# 0. Agents run headless as the `claude` CLI. Its sign-in must outlast the run:
claude setup-token        # a long-lived token for unattended runs

# 1. Describe how to build and test it, and what agents must not touch.
#    init detects cargo/go/npm/pnpm/yarn/pytest/ruff/swift/swiftlint and leaves
#    a TODO for what it cannot pin down (an Xcode scheme). Run the gate by hand
#    once and commit the file.
backporcher init

# 2. Write the feature list, then edit it. This is the part that decides
#    whether the run is any good.
backporcher plan
backporcher plan --show

# 3. Work on a dedicated branch. A rejected shift is rolled back hard, so
#    never run this where you keep uncommitted work.
git worktree add ../my-project-run -b backporcher/run
cd ../my-project-run

# 4. Go.
backporcher run
```

`run` refuses to start unless the project gate is already green — from a red
baseline the first shift is rejected for breakage it did not cause, and so is
every shift after it. It also refuses when the `claude` CLI is not signed in,
and stops (refunding the attempt) if a sign-in or usage limit kills a shift
mid-run: those shifts never ran, so they are not judged.

### What an agent may run

Each shift runs under a generated permission list (`src/agent_permissions.py`).
Read-only shell, `git add`/`commit` and every `[gate]` command's tool are
allowed without asking; `git push`/`reset`/`checkout`/`stash`, `curl`, `gh`
and web fetches are always denied. A repo adds to both in `[agents]`:

```toml
[agents]
allow = ["Bash(ffprobe:*)"]
deny = ["Bash(xcrun simctl erase:*)"]
evaluator_model = "fable"   # the adversarial reviewer; never on the coder ladder
```

The deny list is a speed bump, not a wall — anything that runs code can reach a
denied command indirectly. The wall is the gate's integrity check and rollback.

To work from GitHub issues instead of a hand-written list:

```bash
backporcher plan --from-issues owner/repo    # labelled `backporcher`
```

Those features arrive **gate-only**: an issue's prose cannot become a test
command, so `verify` is empty and the project gate is their only judge. It will
catch a regression; it cannot tell whether the feature was built. Filling in a
`verify` per feature is the single biggest improvement available to such a list.

## CLI

```bash
backporcher plan                     # write a feature-list skeleton
backporcher plan --show              # counts, what runs next, what is blocked
backporcher plan --from-issues O/R   # populate from labelled GitHub issues

backporcher run                      # the orchestrator loop
backporcher run --once               # a single shift
backporcher run --max-iterations 10
backporcher run --skip-baseline-gate # only if you know HEAD is green

backporcher status                   # shift history: feature, verdict, model, duration
backporcher status <task_id>         # one task in full, with its log
backporcher stats                    # pipeline performance

backporcher block   <ID> "<reason>"  # set a feature aside
backporcher unblock <ID> "<reason>"  # return it to the queue, attempts refunded
backporcher reopen  <ID> "<reason>"  # undo a pass (what the evaluator calls)
```

When a feature exhausts its attempts it is blocked and the run says so. The fix
is almost always to clarify the `behavior`, then `backporcher unblock`.

## What the agent cannot do

Two layers, which fail differently and are both needed.

A **PreToolUse guard** runs inside the agent's session and refuses the edit as
it happens, with a message saying what to do instead. It can be bypassed — a
shell heredoc, a tool whose shape no rule matches — and that is accepted,
because it buys a *useful* failure: the agent is told "that file is protected,
block the feature instead" while it can still act on it.

An **integrity check** runs afterwards against git and cannot be bypassed. It
rejects a shift that edited the spec, touched a protected path, deleted a file
containing tests, reduced the declared test count, or added a suppression. Only
*added* lines are scanned, so a repo's inherited debt does not fail every shift.

Neither layer lets the agent push, reset, rebase, tag or use `--no-verify`.

## Architecture

| File | Purpose |
|------|---------|
| `src/orchestrator.py` | The loop: preflight, pick, dispatch, judge, evaluate |
| `src/gate.py` | The judge: integrity → verify → project gate → accept or roll back |
| `src/integrity.py` | Did the shift satisfy the spec, or edit it? |
| `src/guard_hook.py` | `PreToolUse` hook: refuse the cheat as it is written |
| `src/features.py` | The feature list; running a verify is the only way to pass |
| `src/feature_model.py` | One feature, and the counts over a list of them |
| `src/evaluator.py` | Adversarial review: do the tests test anything? |
| `src/shift.py` | What one shift is told, and launching it |
| `src/project_config.py` | `backporcher.toml` |
| `src/run_state.py` | The loop's counters, on disk, outside git |
| `src/run_lock.py` | One run per repo |
| `src/backends/` | Multi-agent abstraction: Claude, Kimi, Codex, Gemini, OpenCode |
| `src/graph/` | Tree-sitter dependency graph and blast-radius analysis |
| `src/safety.py` | Pre-PR secret and dangerous-pattern scanning |
| `src/task_actions.py` | Task mutations behind the CLI |
| `src/cli_render.py`, `src/cli_theme.py` | Terminal tables and design tokens |

Run state lives in `backporcher/state/` beside the feature list, gitignored: a
rejected shift is rolled back hard, and the record of the attempt that just
failed has to survive that or the next shift repeats it.

## Not built yet

Named here so the gap is visible rather than discovered:

- **Parallel scheduling.** `--parallel N` is accepted and declines. One feature
  at a time for now.
- **A TUI.** `status` and `plan --show` are the views.
- **Stack detection and per-repo learnings in the shift prompt.** The machinery
  exists in `repo_intel.py` but is not yet wired into the harness prompt.

See `docs/harness-merge-plan.md` for where each of these sits.

## Requirements

- macOS (the run wraps itself in `caffeinate`; nothing else is platform-bound)
- Python 3.11+
- `git`, and the `claude` CLI logged in
- `gh` CLI, for `--from-issues`

## License

See `LICENSE`.
