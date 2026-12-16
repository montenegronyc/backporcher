"""One issue, start to pull request: worktree → coding shifts → gate → review → PR.

Build steps 1 and 4 of docs/issue-to-pr-design.md; no CI watching yet. A
shift's commits survive only if the tree is clean, the integrity check passes
and the repo's own gate is green. Then a reviewer on another model judges the
branch (src/issue_review.py): what it asks for goes back to the coder, on top
of the work that already passed, out of the same budget of attempts.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from .agent_health import AgentEnvironmentError, AgentRateLimited
from .feature_model import DEFAULT_DIFFICULTY, DIFFICULTY_TIERS, Feature
from .gate import REASON_OUTPUT_CHARS, run_gate
from .integrity import check_integrity
from .issue_github import Issue, open_pr, push_branch
from .issue_limits import Unlimited
from .issue_prompt import build_issue_prompt
from .issue_review import Review, bullet_list, run_review
from .issue_worktree import IssueWorktree, branch_name
from .project_config import MODEL_TIERS, ProjectConfig
from .readonly_agent import AgentAnswerError
from .shift import DEFAULT_SHIFT_TIMEOUT_SECONDS, run_shift

log = logging.getLogger("backporcher.issues")

#: Under the repo's (gitignored) run state.
ISSUES_STATE_DIRNAME = "issues"
#: Rate limits in a row on one issue before the run stops. With the back-off
#: doubling to 15 minutes, this is roughly an hour and a half of waiting: past
#: that the limit is not a burst, and a human should look.
MAX_RATE_LIMIT_RETRIES = 8
#: Worktrees live BESIDE the repo, not inside it: a test runner started in the
#: main checkout (pytest ignores .gitignore) would otherwise collect every
#: issue's copy of the tests too.
WORKTREES_SUFFIX = "-backporcher-worktrees"


def worktrees_root(repo_root: Path) -> Path:
    return repo_root.parent / f".{repo_root.name}{WORKTREES_SUFFIX}"


class Outcome(str, Enum):
    PR_OPENED = "pr-opened"
    #: The agent said the issue needs a human decision.
    BLOCKED = "blocked"
    #: Every attempt was rejected.
    GAVE_UP = "gave-up"
    #: Closed already, or otherwise not ours to work on.
    SKIPPED = "skipped"
    #: The base branch fails its own gate, so nothing on it can be judged.
    BASE_RED = "base-red"


@dataclass
class IssueResult:
    number: int
    outcome: Outcome
    reason: str = ""
    pr_url: str = ""
    branch: str = ""
    attempts: int = 0
    models: list[str] = field(default_factory=list)
    #: The PR's target: the base branch, or the parent issue's branch when stacked.
    base: str = ""
    #: Files the PR changes, to catch overlaps the plan did not predict.
    files: list[str] = field(default_factory=list)
    reviewer: str = ""
    #: Times the reviewer sent the work back before approving it.
    review_rounds: int = 0
    review_notes: list[str] = field(default_factory=list)


def model_for_attempt(config: ProjectConfig, attempt: int, difficulty: str = DEFAULT_DIFFICULTY) -> str:
    """Start at the difficulty's tier (the plan's guess) and climb one per rejection."""
    floor = MODEL_TIERS.index(config.agents.model_floor)
    ceil = MODEL_TIERS.index(config.agents.model_ceil)
    start = min(max(DIFFICULTY_TIERS[difficulty], floor), ceil)
    return MODEL_TIERS[min(start + attempt - 1, ceil)]


def find_rejection(config: ProjectConfig, worktree: IssueWorktree, since: str, gate_slot=nullcontext) -> str:
    """Why this attempt's work cannot stand, or "" if it can.

    *gate_slot* is entered around the gate run alone, so parallel issues
    share the machine's build capacity (src/issue_limits.py).
    """
    if worktree.commits_since(since) == 0:
        return "No commits: the attempt finished without committing anything."
    if not worktree.is_clean():
        return f"Left uncommitted changes (did not finish or commit):\n{worktree.leftovers()}"
    report = check_integrity(worktree.path, since, config)
    if not report.ok:
        return f"Integrity check failed:\n{report}"
    with gate_slot():
        failure = run_gate(config, worktree.path)
    if failure is not None:
        return f"Gate [{failure.stage}] failed: {failure.command}\n{failure.output[-REASON_OUTPUT_CHARS:]}"
    return ""


def pr_body(issue: Issue, worktree: IssueWorktree, config: ProjectConfig, result: IssueResult, note: str = "") -> str:
    gate = "\n".join(f"- `{command}`" for _, command in config.gate.all_commands()) or "- (no gate configured)"
    note_section = f"\n> {note}\n" if note else ""
    sent_back = f" after asking for changes {result.review_rounds} time(s)" if result.review_rounds else ""
    # In a PR body "@name" notifies that user and "fixes #12" closes that issue
    # on merge; a reviewer's note must do neither.
    notes = bullet_list(result.review_notes).replace("@", "@\u200b").replace("#", "#\u200b")
    review_notes = f"\nIts notes, none of them blocking:\n\n{notes}\n" if notes else ""
    return f"""Closes #{issue.number}
{note_section}
## What changed

```
{worktree.log_since(worktree.base_sha)}
```

```
{worktree.diffstat_since(worktree.base_sha)}
```

## Checked before opening

The repo's gate ran green in a clean worktree off `{result.base}`:

{gate}

Integrity check passed (no deleted or weakened tests, no lint suppressions, no
protected files touched).

Attempts: {result.attempts} of {config.issues.attempts} (models: {", ".join(result.models)}).

## Reviewed by a second agent

`{result.reviewer}` approved this{sent_back}.
{review_notes}
**CI was not watched:** check it before you merge.

🤖 Opened by backporcher
"""


class IssueRunner:
    """Takes issues to PRs, each in its own worktree. Safe to call from many threads.

    *agents* and *gates* are the run's shared limits (src/issue_limits.py); the
    defaults impose none, for one issue at a time. *on_stage* hears every
    stage change, for the status board.
    """

    def __init__(
        self,
        config: ProjectConfig,
        *,
        build_command=None,
        build_review_command=None,
        shift_timeout: int = DEFAULT_SHIFT_TIMEOUT_SECONDS,
        emit=None,
        agents=None,
        gates=None,
        on_stage=None,
        stop: threading.Event | None = None,
    ):
        self.config = config
        self.build_command = build_command
        self.build_review_command = build_review_command
        self.shift_timeout = shift_timeout
        self.emit = emit or (lambda message: log.info(message))
        self.state_dir = config.features_path.parent / "state"
        self.agents = agents or Unlimited()
        self.gates = gates or Unlimited()
        self.on_stage = on_stage or (lambda number, stage: None)
        #: Set when the whole run must stop (sign-in lost, base branch red).
        #: Checked once a slot is granted, so queued issues never start.
        self.stop = stop or threading.Event()
        # fetch, worktree add/remove and push -u all write the shared repo's
        # config and refs; git refuses two of those at once ("could not lock").
        self._repo_lock = threading.Lock()

    def _worktree_config(self, worktree: IssueWorktree) -> ProjectConfig:
        return dataclasses.replace(self.config, root=worktree.path)

    def _record(self, result: IssueResult) -> None:
        path = self.state_dir / ISSUES_STATE_DIRNAME / f"{result.number}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = dataclasses.asdict(result) | {
            "outcome": result.outcome.value,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n")
        os.replace(tmp, path)

    def run(self, issue: Issue, *, base: str = "", difficulty: str = DEFAULT_DIFFICULTY, note: str = "") -> IssueResult:
        """Take one issue as far as it will go. Raises AgentEnvironmentError to stop the run.

        *base* is the branch to start from and to open the PR against: the
        base branch, or for a stacked PR the parent issue's branch. *difficulty*
        is the plan's guess, which picks the first model; *note* goes at the
        top of the PR body (for example, "stacked on #12").
        """
        base = base or self.config.issues.base_branch
        if not issue.is_open:
            result = IssueResult(issue.number, Outcome.SKIPPED, reason=f"issue is {issue.state.lower()}")
            self._record(result)
            return result

        self.on_stage(issue.number, "waiting")
        with self.agents.slot():
            if self.stop.is_set():
                result = IssueResult(issue.number, Outcome.SKIPPED, reason="not started: the run was stopped")
                self.on_stage(issue.number, result.outcome.value)
                return result
            return self._run_in_slot(issue, base, difficulty, note)

    def _run_in_slot(self, issue: Issue, base: str, difficulty: str, note: str) -> IssueResult:
        branch = branch_name(self.config.issues.branch_prefix, issue.number, issue.title)
        path = worktrees_root(self.config.root) / f"issue-{issue.number}"
        with self._repo_lock:
            worktree = IssueWorktree.create(self.config.root, path, branch, base)
        self.emit(f"#{issue.number}: worktree on {branch} from {worktree.base_sha[:12]}")
        result = IssueResult(issue.number, Outcome.GAVE_UP, branch=branch, base=base)
        try:
            self._work(issue, worktree, result, difficulty, note)
        finally:
            self._record(result)
            self.on_stage(issue.number, result.outcome.value)
            if result.outcome is Outcome.PR_OPENED:
                with self._repo_lock:
                    worktree.remove()
        return result

    def _work(self, issue: Issue, worktree: IssueWorktree, result: IssueResult, difficulty: str, note: str) -> None:
        config = self._worktree_config(worktree)
        self.on_stage(issue.number, "checking base")
        with self.gates.slot():
            base_failure = run_gate(config, worktree.path)
        if base_failure is not None:
            result.outcome = Outcome.BASE_RED
            result.reason = f"{result.base} fails [{base_failure.stage}] {base_failure.command}"
            return
        if not worktree.is_clean():
            result.outcome = Outcome.BASE_RED
            result.reason = f"the gate leaves files git does not ignore:\n{worktree.leftovers()}"
            return

        previous_failure = ""
        review_items: list[str] = []
        feature = Feature(id=f"ISSUE-{issue.number}", title=issue.title, behavior=issue.body or issue.title)
        attempt = 0
        rate_limits_in_a_row = 0
        while attempt < self.config.issues.attempts:
            attempt += 1
            model = model_for_attempt(self.config, attempt, difficulty)
            result.attempts, result.models = attempt, [*result.models, model]
            self.emit(f"#{issue.number}: attempt {attempt}/{self.config.issues.attempts} on {model}")
            self.on_stage(issue.number, f"coding ({model}, {attempt}/{self.config.issues.attempts})")
            start = worktree.head()
            shift = run_shift(
                feature,
                config,
                prompt=build_issue_prompt(
                    issue, config, attempt=attempt, previous_failure=previous_failure, review_items=review_items
                ),
                model=model,
                state_dir=self.state_dir / ISSUES_STATE_DIRNAME / str(issue.number),
                build_command=self.build_command,
                timeout=self.shift_timeout,
                log_path=self.state_dir / "logs" / f"issue-{issue.number}-{attempt}.log",
            )
            if shift.environment_problem:
                # Not the agent's work: undo it and give the attempt back.
                worktree.roll_back_to(start)
                result.attempts -= 1
                result.models.pop()
                attempt -= 1
                if shift.rate_limited and rate_limits_in_a_row < MAX_RATE_LIMIT_RETRIES:
                    rate_limits_in_a_row += 1
                    self._wait_out_rate_limit(issue)
                    continue
                result.reason = shift.environment_problem
                raise AgentEnvironmentError(shift.environment_problem)
            rate_limits_in_a_row = 0
            self.agents.shift_succeeded()
            # Logged so a stall shows up in the run log, not only in transcripts
            # (four parallel shifts once each sat 70s on one tool call).
            self.emit(f"#{issue.number}: attempt {attempt} finished in {shift.duration_seconds:.0f}s")
            if shift.self_reported_blocked:
                worktree.roll_back_to(start)
                result.outcome, result.reason = Outcome.BLOCKED, shift.blocked_reason
                return

            self.on_stage(issue.number, "gate")
            rejection = find_rejection(config, worktree, start, gate_slot=self.gates.slot)
            if not rejection:
                try:
                    review = self._review(issue, worktree, config, result, review_items)
                except AgentAnswerError as e:
                    result.reason = f"not reviewed, so no PR: {e} The work is kept on {worktree.branch}."
                    return
                if review.approved:
                    result.review_notes = review.notes
                    self._publish(issue, worktree, result, note)
                    return
                # The commits stay: they passed the gate, and the next attempt
                # builds on them. Only what the reviewer asked for is missing.
                result.review_rounds += 1
                review_items, previous_failure = review.blocking, ""
                self.emit(f"#{issue.number}: {review.model} asked for {len(review.blocking)} change(s)")
                continue
            self.emit(f"#{issue.number}: attempt {attempt} rejected: {rejection.splitlines()[0]}")
            worktree.roll_back_to(start)
            previous_failure = rejection

        result.outcome = Outcome.GAVE_UP
        if previous_failure:
            result.reason = previous_failure.splitlines()[0]
        elif review_items:
            result.reason = f"the reviewer still wants changes: {review_items[0]}"
        else:
            result.reason = "no attempts were made"

    def _wait_out_rate_limit(self, issue: Issue) -> None:
        pause = self.agents.rate_limited()
        self.emit(f"#{issue.number}: rate-limited; retrying after {pause:.0f}s")
        self.on_stage(issue.number, "rate-limited")
        self.agents.wait_for_capacity()

    def _review(
        self, issue: Issue, worktree: IssueWorktree, config: ProjectConfig, result: IssueResult, earlier: list[str]
    ) -> Review:
        """The reviewer's verdict, waiting out rate limits as a coding shift does."""
        result.reviewer = config.agents.evaluator_model
        log_path = self.state_dir / "logs" / f"issue-{issue.number}-{result.attempts}-review.log"
        retries = 0
        while True:
            self.on_stage(issue.number, f"review ({result.reviewer})")
            try:
                return run_review(
                    issue,
                    worktree,
                    config,
                    earlier=earlier,
                    log_path=log_path,
                    build_command=self.build_review_command,
                )
            except AgentRateLimited:
                if retries >= MAX_RATE_LIMIT_RETRIES:
                    raise
                retries += 1
                self._wait_out_rate_limit(issue)

    def _publish(self, issue: Issue, worktree: IssueWorktree, result: IssueResult, note: str) -> None:
        self.on_stage(issue.number, "opening PR")
        with self._repo_lock:
            push_branch(worktree.path, worktree.branch, self.config.issues.branch_prefix)
        body_file = self.state_dir / ISSUES_STATE_DIRNAME / f"{issue.number}-pr-body.md"
        result.files = worktree.files_since(worktree.base_sha)
        body_file.write_text(pr_body(issue, worktree, self.config, result, note))
        result.pr_url = open_pr(
            self.config.root,
            base=result.base,
            branch=worktree.branch,
            title=issue.title,
            body_file=body_file,
        )
        result.outcome = Outcome.PR_OPENED
        self.emit(f"#{issue.number}: PR opened {result.pr_url}")
