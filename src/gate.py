"""The judge. Deterministic, and the reason this works at all.

The orchestrator calls it; it decides. No model is asked whether the work is
good. A shift's commits survive only if, in this order:

1. The shift actually committed something and left the tree clean.
2. The integrity check passes — it satisfied the spec rather than editing it.
3. The feature's own verify command passes, run here, by us. The agent is never
   asked whether it finished and has no way to record a pass: the gate runs the
   verify and records the result. The harness this came from had the agent run
   `features.py pass <ID>` itself, which meant an agent could forget the step
   and turn a finished feature into a no-op. Taking it away removes the whole
   failure class and leaves less for the prompt to ask for.
4. The repo-wide gate from `backporcher.toml` is green: build, test, lint.

Anything else and every commit from the shift is discarded and the reason is
recorded for the next shift to read. Rejection is cheap; a wrong "done" that
reaches the main branch is not.

Ported from `harness/gate.sh`. Where this differs from the original it is
noted, because most of that script's oddities are scar tissue from a real
failure and should not be smoothed away.
"""

from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .feature_model import Feature
from .features import FeatureStore
from .integrity import GIT_TIMEOUT_SECONDS, check_integrity
from .project_config import ProjectConfig
from .run_state import ROLE_CODER, RunState

log = logging.getLogger("backporcher.gate")


def _timestamp() -> str:
    """The same shape FeatureStore.mark_pass writes, so the two agree."""
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


#: A whole gate run — a build, a test suite and a linter — on a real project.
#: The harness's Swift gate took several minutes; this is the ceiling before we
#: call it hung.
GATE_TIMEOUT_SECONDS = 3600

#: How much of a failing command's output goes into the rejection reason. Enough
#: for the next shift to recognise the failure, not so much that it drowns the
#: prompt.
REASON_OUTPUT_CHARS = 2000

#: Where a rejected shift's diff is kept. Thrown-away work is still the best
#: evidence of what the agent was thinking, and it is gone from git forever.
REJECTED_DIRNAME = "rejected"


class Verdict(str, Enum):
    """What the gate decided about a shift."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    NO_OP = "no-op"
    #: The agent said the feature could not be done as specified. Not a
    #: failure: noticing that the spec is wrong is the outcome worth having,
    #: and it does not count towards the stall limit.
    BLOCKED = "blocked"


class NextStep(str, Enum):
    """What the orchestrator should do next."""

    WORK = "work"
    DONE = "done"
    STOP = "stop"


@dataclass
class GateDecision:
    """The gate's answer about one shift."""

    verdict: Verdict
    feature_id: str
    iteration: int
    model: str = ""
    reason: str = ""
    newly_passing: list[str] = field(default_factory=list)
    stall: int = 0
    evaluation_due: bool = False
    blocked_feature: bool = False

    @property
    def accepted(self) -> bool:
        return self.verdict is Verdict.ACCEPTED


@dataclass
class ShiftPlan:
    """What the orchestrator should run next, or why it should not."""

    step: NextStep
    feature: Feature | None = None
    model: str = ""
    reason: str = ""


@dataclass
class CommandResult:
    stage: str
    command: str
    exit_code: int
    output: str

    @property
    def passed(self) -> bool:
        return self.exit_code == 0


def run_gate_command(stage: str, command: str, cwd: Path) -> CommandResult:
    """Run one gate command in *cwd*. Exit 0 is the only pass.

    Module-level so the issue runner (src/issue_run.py) judges a worktree with
    exactly the same runner the feature loop uses.
    """
    log.info("gate[%s]: %s", stage, command)
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=GATE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(stage, command, -1, f"timed out after {GATE_TIMEOUT_SECONDS}s")
    except OSError as e:
        return CommandResult(stage, command, -1, f"could not run: {e}")
    return CommandResult(stage, command, result.returncode, (result.stdout or "") + (result.stderr or ""))


def run_gate(config: ProjectConfig, cwd: Path) -> CommandResult | None:
    """Run build, then test, then lint, in *cwd*. Returns the first failure, or None."""
    for stage, command in config.gate.all_commands():
        result = run_gate_command(stage, command, cwd)
        if not result.passed:
            return result
    return None


class Gate:
    """Judges shifts in one repo against one `backporcher.toml`."""

    def __init__(self, config: ProjectConfig, store: FeatureStore, state: RunState, baseline_ref: str):
        self.config = config
        self.store = store
        self.state = state
        self.baseline_ref = baseline_ref
        self.repo_root = config.root

    # MARK: - Git helpers

    def _git(self, *args: str, timeout: int = GIT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def head_sha(self) -> str:
        return self._git("rev-parse", "HEAD").stdout.strip()

    def is_tree_clean(self) -> bool:
        """No uncommitted changes, submodules included.

        A shift that leaves the tree dirty did not finish. Taking its work
        anyway means the next shift starts from a state nothing verified.
        """
        result = self._git("status", "--porcelain", "--ignore-submodules=none")
        return result.returncode == 0 and not result.stdout.strip()

    def rollback(self) -> None:
        """Discard everything the shift did, back to the commit it started from.

        Destructive by design, and safe because of where it runs: the shift's
        own worktree or a dedicated branch, never a checkout anybody is using.
        """
        start = self.state.start_sha
        if not start:
            log.error("Refusing to roll back: no recorded start commit")
            return
        self._git("reset", "--hard", "--quiet", start)
        self._git("clean", "-fdq")

    def commit_feature_list(self, message: str) -> None:
        """Commit the feature list, if it changed.

        Every path that writes to it must come through here. A pass recorded, a
        feature auto-blocked, a feature the agent set aside — each one edits a
        tracked file, and an uncommitted edit makes the next `begin()` see a
        dirty tree and stop the run.
        """
        self._git("add", self.config.features.file)
        if self._git("diff", "--cached", "--quiet").returncode != 0:
            suffix = f": {message}" if message else ""
            self._git("commit", "-q", "-m", f"backporcher{suffix}" if message else "backporcher: feature list")

    def _save_rejected_diff(self, iteration: int, feature_id: str) -> Path | None:
        """Keep the thrown-away diff. It is about to stop existing in git."""
        start = self.state.start_sha
        if not start:
            return None
        diff = self._git("diff", start)
        if diff.returncode != 0 or not diff.stdout:
            return None
        target = self.state.state_dir / REJECTED_DIRNAME / f"{iteration:04d}-{feature_id}.patch"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(diff.stdout)
        return target

    # MARK: - Starting a shift

    def begin(self) -> ShiftPlan:
        """Pick the next feature, snapshot the state a shift starts from."""
        self.state.role = ROLE_CODER

        if not self.is_tree_clean():
            # The harness recovered here by judging the interrupted shift first.
            # The orchestrator does that explicitly, so reaching this point means
            # something outside the run touched the tree.
            dirty = self._git("status", "--short").stdout.strip()
            return ShiftPlan(
                step=NextStep.STOP,
                reason=f"Working tree is dirty before the shift started; a human should look:\n{dirty[:1000]}",
            )

        if self.state.stall >= self.config.features.stall_max:
            return ShiftPlan(
                step=NextStep.STOP,
                reason=(
                    f"{self.state.stall} iterations without progress "
                    f"(stall_max={self.config.features.stall_max}). Stopping rather than burning the night."
                ),
            )

        features = self.store.load()
        self.state.start_sha = self.head_sha()
        self.state.snapshot_passed(self.store.passed_ids(features))

        feature = self.store.next_workable(features)
        if feature is None:
            status = self.store.status(features)
            if status.remaining:
                return ShiftPlan(
                    step=NextStep.STOP,
                    reason=(
                        f"Nothing workable but {status.remaining} feature(s) remain: every one is waiting "
                        "on a blocked dependency. Unblock one and start again."
                    ),
                )
            return ShiftPlan(step=NextStep.DONE, reason=str(status))

        model = self.store.pick_model(feature, self.config.agents.model_floor, self.config.agents.model_ceil)
        self.state.model = model
        return ShiftPlan(step=NextStep.WORK, feature=feature, model=model)

    # MARK: - Running the repo's own gate

    def run_command(self, stage: str, command: str, cwd: Path | None = None) -> CommandResult:
        """Run one gate command from the repo root. Exit 0 is the only pass."""
        return run_gate_command(stage, command, cwd or self.repo_root)

    def run_gate_commands(self, cwd: Path | None = None) -> CommandResult | None:
        """Run build, then test, then lint. Returns the first failure, or None."""
        return run_gate(self.config, cwd or self.repo_root)

    # MARK: - Judging a shift

    def judge(self, feature_id: str) -> GateDecision:
        """Accept the shift's commits, or discard them and say why."""
        feature = self.store.find(self.store.load(), feature_id)
        iteration = self.state.next_iteration()
        model = self.state.model
        start = self.state.start_sha

        # A shift that committed nothing is not a failure to punish, it is a
        # shift that did not happen. Counted towards the stall limit so a model
        # that keeps doing nothing eventually stops the run.
        if self.head_sha() == start and self.is_tree_clean():
            stall = self.state.record_stall()
            return GateDecision(
                verdict=Verdict.NO_OP,
                feature_id=feature_id,
                iteration=iteration,
                model=model,
                reason="no commits",
                stall=stall,
            )

        reason = self._find_reason(feature)
        if reason:
            return self._reject(feature_id, iteration, model, reason)

        self._record_pass(feature)
        newly_passing = sorted(self.store.passed_ids() - self.state.passed_before())
        self.state.clear_stall()
        self.state.add_since_eval(len(newly_passing))
        return GateDecision(
            verdict=Verdict.ACCEPTED,
            feature_id=feature_id,
            iteration=iteration,
            model=model,
            newly_passing=newly_passing,
            evaluation_due=self._evaluation_due(newly_passing),
        )

    def _find_reason(self, feature: Feature) -> str:
        """The first reason to reject this shift, or "" to accept it.

        Ordered cheapest-first, and deliberately short-circuiting: once the
        shift is going to be rolled back there is nothing to learn from running
        a ten-minute test suite as well.
        """
        if not self.is_tree_clean():
            dirty = self._git("status", "--short").stdout.strip()
            return f"left uncommitted changes (did not finish or commit):\n{dirty[:1000]}"

        report = check_integrity(self.repo_root, self.baseline_ref, self.config)
        if not report.ok:
            return f"integrity: {report}"

        # Defence in depth: the agent has no route to `passes` — the guard
        # refuses hand-edits of the feature list — so this set should be empty.
        # If anything got through, re-run it rather than trust it.
        claimed = self.store.passed_ids() - self.state.passed_before()
        known = {f.id: f for f in self.store.load()}
        for claimed_id in sorted(claimed):
            claimed_feature = known.get(claimed_id)
            if claimed_feature is None or claimed_feature.is_gate_only:
                continue
            passed, output = self.store.run_verify(claimed_feature)
            if not passed:
                return (
                    f"the feature list claims {claimed_id} passes, but re-running its verify here "
                    f"failed:\n{output[-REASON_OUTPUT_CHARS:]}"
                )

        # Did this shift actually do its feature? The one question the agent is
        # never asked.
        if not feature.is_gate_only:
            passed, output = self.store.run_verify(feature)
            if not passed:
                return (
                    f"{feature.id} is not done: its verify command (`{feature.verify}`) still fails:\n"
                    f"{output[-REASON_OUTPUT_CHARS:]}"
                )

        failure = self.run_gate_commands()
        if failure:
            return (
                f"gate {failure.stage} failed (`{failure.command}`, exit {failure.exit_code}):\n"
                f"{failure.output[-REASON_OUTPUT_CHARS:]}"
            )

        return ""

    def _record_pass(self, feature: Feature) -> None:
        """Mark the feature passing and commit the feature list.

        The agent cannot do this, so the harness does it on the agent's behalf,
        after proving it. For a gate-only feature there is nothing to prove
        beyond the project gate having passed — which is exactly as weak as
        `backporcher plan` says it is.
        """
        if feature.passes:
            return
        if feature.is_gate_only:
            features = self.store.load()
            target = self.store.find(features, feature.id)
            target.passes = True
            target.passed_at = _timestamp()
            self.store.save(features)
        else:
            passed, _ = self.store.mark_pass(feature.id)
            if not passed:
                # Cannot happen: _find_reason just ran the same command green.
                log.error("%s verified green and then failed on marking", feature.id)
                return

        self.commit_feature_list(f"{feature.id} passed")

    def _reject(self, feature_id: str, iteration: int, model: str, reason: str) -> GateDecision:
        """Keep the diff, undo the work, record why, count the stall."""
        self._save_rejected_diff(iteration, feature_id)
        self.rollback()
        blocked = self.store.record_failure(feature_id, reason)
        # The rollback left the tree at the baseline; recording the failure may
        # then have blocked the feature, which edits the feature list. Commit it
        # or the next `begin()` finds a dirty tree and stops the whole run.
        self.commit_feature_list(f"{feature_id} auto-blocked after repeated rejections" if blocked else "")
        stall = self.state.record_stall()
        return GateDecision(
            verdict=Verdict.REJECTED,
            feature_id=feature_id,
            iteration=iteration,
            model=model,
            reason=reason,
            stall=stall,
            blocked_feature=blocked,
        )

    def _evaluation_due(self, newly_passing: list[str]) -> bool:
        """Immediately for a `review: true` feature, else every `eval_every` passes.

        A feature flagged for review is one where a green test can still hide a
        serious bug, so it does not wait its turn.
        """
        if not newly_passing:
            return False
        flagged = {f.id for f in self.store.load() if f.review}
        if flagged.intersection(newly_passing):
            return True
        return self.state.since_eval >= self.config.features.eval_every
