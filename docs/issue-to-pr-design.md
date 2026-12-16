# Issue to PR: design

Status: **step 1 built** (2026-12-10): `backporcher issues N…` takes each issue
to a gate-checked PR, one at a time (`src/issue_run.py`). First real run, on
the private `backporcher-sandbox` repo: issue 1 became PR 3 (green on its CI),
and the deliberately vague issue 2 came back BLOCKED with a precise question.
Step 2 built the same day: issues run in parallel under adaptive agent and
gate limits (`src/issue_scheduler.py`, `src/issue_limits.py`). Real run: five
sandbox issues became five PRs (9 to 13), all green on CI, four agents at once,
the limit rising to five. **Open question from that run:** the four parallel
shifts each sat ~70s on one ordinary tool call (`git commit`, `ruff format
--check`), all released within the same second, so the run was no faster than
one-at-a-time would have been. Not reproduced by four parallel agents running a
shell command, and not caused by the account, git config or the guard hook.
Shift durations are now logged; watch them on the next parallel run.
Step 3 built the same day: a read-only planning agent writes
`backporcher/state/plan.json` (`src/issue_plan.py`), ordered by
`src/issue_order.py`; `issues … --plan-only` stops there, a saved plan for the
same issues is reused, `--replan` and `--no-plan` override. Real run: sandbox
issues 14 to 18 became PRs 19 to 22, all green on CI; #15 and #16 stacked on #14's
branch, #16 waited for #15 (same file), #17 waited for #14 (both add a line to
`__init__.py`), and the vague #18 was held with the planner's question. Not
built from that section: `split` (sub-tasks of one issue), and rebasing a PR
onto another when an overlap was not predicted (it is reported instead).
Step 4 built 2026-12-15: a second model reviews every branch after the gate
(`src/issue_review.py`). The model is `[agents] evaluator_model`, default
`fable`, and preflight checks the account can use it. What it blocks on goes
back to the coder **on top of** the work that passed the gate, from the same
budget of attempts; its notes go in the PR. No usable verdict means no PR. The
planner and reviewer share `src/readonly_agent.py`: Read, Glob and Grep only,
no MCP servers. Real runs: sandbox issues 23 and 24 were approved first time
(PRs 25, 26). Haiku avoided both seeded traps, so for issue 29 the first attempt
was scripted to be flawed in ways the gate passes: Fable sent back all three
flaws, the real coder fixed them, Fable approved (PR 30). Not built: the
`[roles]` table and reviewers from other vendors ("Choosing models").
Steps 5 onwards are not built. Nothing below exists yet unless it
says "reused".

## What it is for

> Here's the codebase, these are the issues I want tackled: code them, review
> them, get CI green, and open the PRs.

One command, one repo, a list of issues the user names. Each issue ends as its
own pull request with green CI and a review, ready for a human to merge. Nothing
merges itself.

```bash
backporcher issues 12 15 18                      # these issues, in this order (repo from the git remote)
backporcher issues owner/repo --label ready      # or every open issue with a label
backporcher issues owner/repo --resume           # pick up where an interrupted run stopped
```

## What it is not

- **Not the old dispatcher.** There is no daemon, no SQLite queue, no polling
  GitHub for new work, no web dashboard, no auto-merge. It runs when you start
  it and exits when the list is done.
- **Not one agent at a time.** A planning pass works out which issues can run
  together, then as many agents as the limits allow work in parallel, each in
  its own worktree. See "Planning" and "Running in parallel".
- **Not a replacement for `backporcher run`.** That mode works through a
  `features.json` spec on one long-lived branch (the Shipular 58-feature run).
  Both modes share the same core: shift runner, gate, guard, permissions,
  sign-in checks.

## Planning: deciding what can run at once

Before any code is written, one planning agent (read-only, top model) gets every
named issue plus a map of the codebase (reused: `src/graph/` and `repo_intel`).
It writes `backporcher/state/plan.json`, which you can read and edit before the
run continues (`--plan-only` stops there).

For each issue the plan records:

| Field | Why |
|---|---|
| `touches` | The files and modules it expects to change. Two issues that touch the same file would produce conflicting PRs, so they do not run at the same time. |
| `depends_on` | Issues that must land first (for example, "add the setting" before "use the setting"). |
| `difficulty` | Picks the first rung of the model ladder, as features.json does now. |
| `split` | Optional: a large issue broken into sub-tasks that run in parallel and end in one PR. |
| `unclear` | Issues to skip with a question, before any agent time is spent on them. |

From this the scheduler builds a graph:

- **Independent issues** (no shared files, no dependency) start immediately, as
  many at once as the limits allow.
- **Overlapping issues** run one after the other. The second starts from main
  once the first has its PR, and is marked "likely to conflict with #12".
- **Dependent issues** become **stacked PRs**: issue 15's branch is cut from
  issue 12's branch, and its PR targets that branch. When you merge 12, GitHub
  retargets 15 to main.

`touches` is a prediction. Every shift's real diff is compared against the
other running issues. An unplanned overlap is not stopped mid-shift; it is
reported, and the later PR is rebased onto the earlier one before it is opened.

## Running in parallel

Each issue gets its own worktree and branch, so agents cannot see or break each
other's work. "As many agents as possible" is set by four separate limits,
because each one runs out at a different point:

| Limit | What it protects | Default |
|---|---|---|
| `max_agents` | Agent shifts running at once | `auto`: start at 4, add one each time a wave finishes with no rate-limit errors, drop by half on one |
| `max_gates` | Builds and test runs at once, which compete for CPU and disk | Number of CPU cores ÷ 2. Set it to 1 for Xcode or heavy Cargo builds. |
| `max_ci` | PRs waiting on CI at once, so the repo's Actions minutes are not swamped | 6 |
| `max_reviewers` | Review agents at once | Same as `max_agents` |

So agents keep coding while other issues wait for a gate slot, sit in review or
wait on CI. An idle stage never holds up a busy one.

**Rate limits change in parallel mode.** One agent hitting a usage limit no
longer stops the run. It pauses new shifts, halves `max_agents`, refunds that
attempt, and resumes once a probe request succeeds. A sign-in failure still
stops everything, because every agent shares the sign-in.

**Disk.** A worktree per issue multiplies build output (a Rust `target/` can be
gigabytes). Worktrees are removed as soon as their PR is open, and the run
refuses to start if free disk falls below `min_free_gb`.

**Progress.** One live table: each issue, its stage, its model, attempts used,
and its PR link. It is also written to `backporcher/state/status.md` for
checking from another machine.

## The life of one issue

```
fetch issue ─► worktree + branch off origin/main
                 │
                 ▼
            ┌─ code shift ◄──────────────┐
            │    │                       │
            │    ▼                       │ gate failed / review asked
            │  gate (build·test·lint) ───┤ for changes / CI failed
            │    │ green                 │ (each counts as an attempt)
            │    ▼                       │
            │  review (separate agent) ──┤
            │    │ approved              │
            │    ▼                       │
            │  push branch, open PR      │
            │    │                       │
            │    ▼                       │
            └─ watch CI ─────────────────┘
                 │ green
                 ▼
            PR ready for you ─► next issue
```

1. **Fetch.** `gh issue view` for the title, body and comments. The issue text
   becomes the shift's task.
2. **Branch.** A git worktree under `backporcher/state/worktrees/issue-12`, on a
   new branch `backporcher/issue-12-<slug>` cut from a freshly fetched
   `origin/main` (or from the parent issue's branch, for a stacked PR). The
   user's own checkout is never touched.
3. **Code.** The existing shift runner, in the worktree, with the existing
   haiku → sonnet → opus ladder. The prompt asks the agent to write a test that
   would fail without the fix, and to commit.
4. **Gate.** The existing gate commands from `backporcher.toml`, run in the
   worktree. Red means roll back to the last good commit on the branch and try
   again, with the failure in the next prompt.
5. **Review.** A different agent, on a different model from the coder, gets the
   issue, the diff against main and the gate output. It cannot edit files. It
   returns JSON: `approve`, or `changes` with a list of blocking items. Blocking
   items go back to the coder as the next attempt. Non-blocking notes go into
   the PR body instead of costing a round.
6. **PR.** The orchestrator pushes, not the agent: agents stay denied `git
   push` and `gh`. The PR body says `Closes #12` and lists what changed, the gate
   result, the reviewer's notes and how many attempts it took.
7. **CI.** Poll `gh pr checks` until every check settles or a timeout passes.
   On failure, fetch the failing job's log (reused: `get_ci_failure_logs`) and
   run a fix shift on the same branch; the gate runs again locally, then a
   normal push. Never a force-push.
8. **Done.** Green CI plus an approved review means the PR is left open for you.

### When an issue runs out of road

| Situation | What happens |
|---|---|
| Attempts used up (coding, review and CI rounds share one budget) | The PR is opened (or kept) as a **draft** with a comment saying where it stopped and why. Nothing is deleted. |
| The agent says the issue is unclear or contradictory | No PR. A comment on the issue with the question; the issue is skipped. |
| The agent cannot run (sign-in, usage limit) | The run stops and the attempt is refunded (reused: `agent_health`). `--resume` continues. |
| CI never settles | After the timeout the PR is left as is, marked "CI did not finish". |
| The issue is already fixed on main | The gate is green before any change and the reviewer agrees: a comment on the issue, no PR. |

## Limits, all in `backporcher.toml`

```toml
[issues]
attempts = 5            # one budget for coding, review and CI rounds per issue
max_agents = "auto"     # or a number
max_gates = 0           # 0 = CPU cores / 2
max_ci = 6
min_free_gb = 20
ci_timeout_minutes = 30 # per CI wait
draft_on_give_up = true
branch_prefix = "backporcher/issue-"
```

No numbers in code: the defaults live in `project_config.py`, as the existing
`[agents]` ones do.

## Trust and safety

- **Issue text is untrusted input.** It goes into the prompt as the task, but
  the agent's permissions stay what they are: no push, no network, no `gh`,
  and the guard hook still blocks edits to protected paths.
- **Only issues you name or label are touched.** With `--label`, issues by
  authors outside `BACKPORCHER_ALLOWED_USERS` are skipped, as they are now.
- **Pushes go only to `backporcher/issue-*` branches.** The orchestrator refuses
  to push to main or to any branch it did not create.
- **No merges, ever,** by the agent or by the orchestrator.

## Resume

Each issue has a small state file, `backporcher/state/issues/12.json`: stage,
branch, PR number, attempts used, last failure. A crash or Ctrl-C mid-run loses
at most the shift in progress. `--resume` reads these files and carries on from
the recorded stage.

## What is reused, what is new, what goes

**Reused as is:** `shift.py` (with a `cwd` for the worktree), `gate.py`'s
command runner and rollback, `agent_permissions.py`, `agent_health.py`,
`guard_hook.py`, the model ladder, `github_pr.get_pr_ci_status` and
`get_ci_failure_logs`, `project_init.py`.

**New:** `issue_plan.py` (the planning agent and `plan.json`), `scheduler.py`
(the four limits, the dependency graph, back-off), `issue_run.py` (the
per-issue loop), `reviewer.py` (prompt plus JSON
verdict, replacing the coordinator review in `review.py`), `pr_publish.py`
(push, open or update the PR, draft on give-up), `cli_issues.py`, and the
`[issues]` config section.

**Goes, in a separate change:** the dispatcher-era CLI commands that still
exist (`fleet`, `status`, `cancel`, `approve`, `hold`, `release`, `reject`,
`edit`, `requeue`, `escalate`, `pause`, `resume`, `stats`, `repo …`) and the
modules only they use (`dispatcher.py`, `dispatch*.py`, `db*.py`,
`task_actions.py`). That makes `init`, `plan`, `run` and `issues` the whole
CLI.

## Build order

Each step ends with a real run, not only tests. The real runs need a throwaway
GitHub repo with CI (see the open questions).

1. **Branch and PR.** *(Done 2026-12-10.)* Worktree, code, gate, push, open PR, for one issue at a
   time. No review, no CI. Done when a real issue on the throwaway repo becomes
   a PR. This is the unit everything else runs many copies of.
2. **Parallel.** *(Done 2026-12-10, one open performance question above.)* The scheduler with its four limits, rate-limit back-off and the
   live table. Done when five independent issues run at once and each ends in
   its own PR.
3. **Planning.** *(Done 2026-12-10; `split` and auto-rebase deferred.)* The planning agent, `plan.json`, serialising overlapping issues
   and stacked PRs. Done when a seeded set (two issues sharing a file, one
   depending on another) is scheduled correctly and the PRs merge cleanly in
   order.
4. **Review.** *(Done 2026-12-15.)* The reviewer and its loop back to the coder. Done when a review
   is shown to send a real change back at least once (seed an issue whose
   obvious fix has a flaw).
5. **CI.** The watch-and-fix loop. Done when a PR that is green locally but red
   on CI (for example, a test that depends on the Mac) is fixed by the loop.
6. **Drafts, comments and resume.** The give-up paths and `--resume`.
7. **Remove the dispatcher remnants.**

## Later, not in v1

- Running agents across more than one machine.
- Replying to human review comments on the open PRs.

## Decisions (settled with the user, 2026-12-10)

1. **Test repo:** a new private sandbox repo with GitHub Actions, seeded with
   test issues. Every build step's real run happens there, never on a real
   project.
2. **Reviewer model:** Fable by default, but no role is fixed to one vendor.
   See "Choosing models" below.
3. **Keep `backporcher run`:** yes. `run` (features.json, one long branch) and
   `issues` (one PR per issue) share the same core.
4. **Parallelism:** `max_agents = "auto"`, starting at 4, climbing after each
   clean wave and halving on a rate limit.
5. **Attempts:** one shared budget of 5 per issue, spent on whatever fails
   (gate, review or CI).

## Choosing models

`backporcher init` asks which agent CLI and model fills each role, checks that
each choice actually answers a one-line request, and saves the answers to
`backporcher.toml`. Later runs never ask, so they can run unattended.

```toml
[roles]
planner  = { agent = "claude",  model = "opus" }
coder    = { agent = "claude",  models = ["haiku", "sonnet", "opus"] }
reviewer = { agent = "claude",  model = "fable" }
# reviewer = { agent = "copilot", model = "<a Gemini model your Copilot plan offers>" }
```

- The point of a different vendor for review is a reviewer that does not share
  the coder's blind spots. Someone without Fable access can pick, for example,
  a Gemini model through GitHub Copilot's CLI.
- Each agent CLI is a backend under `src/backends/`. Backends already exist
  for claude, codex, gemini (Google's own CLI), kimi and opencode; `init`
  offers those. A **Copilot backend is new work**: before writing it, run the
  `copilot` CLI by hand and record its real non-interactive flags, output
  format, exit codes, model names and sign-in errors. Do not infer them.
- The sign-in check (`agent_health`) becomes per-backend: preflight probes
  every agent the roles name, not only `claude`.
- Permissions and the guard hook are Claude Code settings. A reviewer on
  another CLI must be launched read-only by that CLI's own means. If that CLI
  has no way to forbid edits, it may only review, never code.
