"""The judge. Deterministic, and the reason this works at all.

The orchestrator calls it; it decides. No model is asked whether the work is
good. A shift's commits survive only if, in this order:

1. The shift actually committed something and left the tree clean.
2. The integrity check passes — it satisfied the spec rather than editing it.
3. Every pass it newly claimed is re-verified here, by us, from the spec's own
   verify command. The agent's say-so is not evidence.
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
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from .feature_model import Feature
from .features import FeatureStore
from .integrity import GIT_TIMEOUT_SECONDS, check_integrity
from .project_config import ProjectConfig
from .run_state import ROLE_CODER, RunState

log = logging.getLogger("backporcher.gate")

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
        log.info("gate[%s]: %s", stage, command)
        try:
            result = subprocess.run(
                command,
                shell=True,
                cwd=str(cwd or self.repo_root),
                capture_output=True,
                text=True,
                timeout=GATE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return CommandResult(stage, command, -1, f"timed out after {GATE_TIMEOUT_SECONDS}s")
        except OSError as e:
            return CommandResult(stage, command, -1, f"could not run: {e}")
        return CommandResult(stage, command, result.returncode, (result.stdout or "") + (result.stderr or ""))

    def run_gate_commands(self, cwd: Path | None = None) -> CommandResult | None:
        """Run build, then test, then lint. Returns the first failure, or None."""
        for stage, command in self.config.gate.all_commands():
            result = self.run_command(stage, command, cwd=cwd)
            if not result.passed:
                return result
        return None

    # MARK: - Judging a shift

    def judge(self, feature_id: str) -> GateDecision:
        """Accept the shift's commits, or discard them and say why."""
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

        reason = self._find_reason(feature_id)
        if reason:
            return self._reject(feature_id, iteration, model, reason)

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

    def _find_reason(self, feature_id: str) -> str:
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

        # Re-verify every pass the shift claimed. This is the step that makes
        # "claiming done does not make it done" true rather than aspirational.
        claimed = self.store.passed_ids() - self.state.passed_before()
        features = {f.id: f for f in self.store.load()}
        for claimed_id in sorted(claimed):
            feature = features.get(claimed_id)
            if feature is None or feature.is_gate_only:
                # Nothing of its own to re-run; the repo-wide gate below is its
                # only judge, and `plan` has already said so loudly.
                continue
            passed, output = self.store.run_verify(feature)
            if not passed:
                return (
                    f"claimed {claimed_id} passes, but re-running its verify here failed:\n"
                    f"{output[-REASON_OUTPUT_CHARS:]}"
                )

        failure = self.run_gate_commands()
        if failure:
            return (
                f"gate {failure.stage} failed (`{failure.command}`, exit {failure.exit_code}):\n"
                f"{failure.output[-REASON_OUTPUT_CHARS:]}"
            )

        return ""

    def _reject(self, feature_id: str, iteration: int, model: str, reason: str) -> GateDecision:
        """Keep the diff, undo the work, record why, count the stall."""
        self._save_rejected_diff(iteration, feature_id)
        self.rollback()
        blocked = self.store.record_failure(feature_id, reason)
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
