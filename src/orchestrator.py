"""The loop. Pick a feature, run one agent, let the gate decide, repeat.

This is the dispatcher the harness ran as an interactive Claude Code session
following `ORCHESTRATOR.md`. Making it code rather than a prompt removes the one
weakness that design admitted: the dispatcher was *asked* not to write code,
judge work, or argue with the gate, and nothing stopped it. A loop cannot be
talked round.

What it does per iteration:

1. `gate.begin()` — tree clean, pick the next workable feature, choose its
   model, snapshot what was passing.
2. `store.start()` — charge an attempt, collect what earlier shifts got wrong.
3. Run ONE agent on that one feature.
4. `gate.judge()` — accept, or discard every commit and record why.
5. If the gate says an evaluation is due, run the adversarial evaluator.

It never inspects the diff, never decides whether work is good, and never
retries by hand. The next shift gets the rejection reason and tries again on a
stronger model.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import notifications
from .agent_health import AgentEnvironmentError, check_claude_signed_in
from .constants import clean_agent_env
from .evaluator import run_evaluation
from .feature_model import FeatureError
from .features import FeatureStore
from .gate import Gate, GateDecision, NextStep, Verdict
from .project_config import ProjectConfig
from .run_state import RunState
from .shift import DEFAULT_SHIFT_TIMEOUT_SECONDS, build_shift_prompt, run_shift

log = logging.getLogger("backporcher.orchestrator")

#: The tag marking the commit the run started from. The integrity check compares
#: against it, so it must be set once, before the first shift, and never moved
#: by anything but a deliberate re-baseline.
BASELINE_TAG = "backporcher-baseline"

#: Branches a run refuses to touch. Rejection rolls the working tree back hard,
#: so it must never run where someone keeps their own work.
PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "HEAD"})


@dataclass
class RunSummary:
    """How the run ended, and what it did."""

    iterations: int = 0
    accepted: int = 0
    rejected: int = 0
    no_ops: int = 0
    self_blocked: int = 0
    evaluations: int = 0
    blocked: list[str] = field(default_factory=list)
    stop_reason: str = ""
    completed: bool = False

    def record(self, decision: GateDecision) -> None:
        self.iterations += 1
        if decision.verdict is Verdict.ACCEPTED:
            self.accepted += 1
        elif decision.verdict is Verdict.REJECTED:
            self.rejected += 1
        elif decision.verdict is Verdict.BLOCKED:
            self.self_blocked += 1
        else:
            self.no_ops += 1
        if decision.blocked_feature:
            self.blocked.append(decision.feature_id)


class PreflightError(Exception):
    """The run must not start. The message says what to fix."""


class Orchestrator:
    """Runs features until there are none left, or something says stop."""

    def __init__(
        self,
        config: ProjectConfig,
        store: FeatureStore,
        state: RunState,
        gate: Gate,
        *,
        db=None,
        agent_name: str = "claude",
        build_command=None,
        shift_timeout: int = DEFAULT_SHIFT_TIMEOUT_SECONDS,
        on_event=None,
    ):
        self.config = config
        self.store = store
        self.state = state
        self.gate = gate
        self.db = db
        self.agent_name = agent_name
        self.build_command = build_command
        self.shift_timeout = shift_timeout
        self._on_event = on_event or (lambda _message: None)

    def _emit(self, message: str) -> None:
        log.info("%s", message)
        self._on_event(message)

    # MARK: - Preflight

    def preflight(self, *, skip_baseline_gate: bool = False, allow_any_branch: bool = False) -> str:
        """Refuse to start unless the run can be safe and meaningful.

        Ported from `harness/start.sh`, which learned each of these the hard
        way. Returns the baseline ref.
        """
        # The feature list must parse, and have something to do.
        features = self.store.load()
        status = self.store.status(features)
        if not status.remaining:
            raise PreflightError(f"Nothing to do: {status}")

        gate_only = [f.id for f in features if f.is_gate_only and f.is_workable]
        if gate_only:
            self._emit(
                f"Warning: {len(gate_only)} workable feature(s) have no verify command "
                f"({', '.join(gate_only[:5])}). The project gate is their only judge, so it cannot "
                "tell whether they were built."
            )

        if self.config.gate.is_empty:
            self._emit(
                "Warning: [gate] in backporcher.toml is empty. Nothing will independently check a "
                "shift's work, which gives up the main reason this tool exists."
            )

        # Rollback is destructive, so never run it where someone works.
        branch = self.gate._git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not allow_any_branch and branch in PROTECTED_BRANCHES:
            raise PreflightError(
                f"Refusing to run on '{branch}'. A rejected shift is rolled back hard, which would "
                f"discard anything uncommitted here. Make a dedicated branch or worktree first:\n"
                f"    git worktree add ../{self.config.name}-run -b backporcher/run\n"
                f"(or pass --allow-any-branch if you are certain)"
            )

        # An agent that cannot sign in turns every shift into a charged no-op.
        # Only the real CLI is checked: an injected build_command is a test.
        if self.build_command is None and self.agent_name == "claude":
            problem = check_claude_signed_in(clean_agent_env())
            if problem:
                raise PreflightError(problem)

        if not self.gate.is_tree_clean():
            dirty = self.gate._git("status", "--short").stdout.strip()
            raise PreflightError(f"Working tree is not clean. Commit or set aside first:\n{dirty[:1000]}")

        # The harness only works from green. Starting from red means the first
        # shift is rejected for breakage it did not cause, and every shift after
        # it too.
        baseline = self._ensure_baseline(skip_gate=skip_baseline_gate)
        # A gate that leaves files behind (__pycache__/, target/) makes every
        # shift look unfinished, so every shift is rejected for the gate's own
        # mess. Found on the first real run on a fresh repo (2026-12-10).
        if not self.gate.is_tree_clean():
            leftovers = self.gate._git("status", "--short").stdout.strip()
            raise PreflightError(
                "Running the gate left files that git does not ignore, so every shift would be "
                "rejected as unfinished. Add them to .gitignore and commit:\n" + leftovers[:1000]
            )
        self._emit(f"Baseline is {baseline[:12]} on branch {branch}")
        return baseline

    def _ensure_baseline(self, *, skip_gate: bool) -> str:
        """Tag the commit the run starts from, after proving it is green."""
        existing = self.gate._git("rev-parse", "-q", "--verify", BASELINE_TAG)
        if existing.returncode == 0:
            self._emit(f"Reusing the existing {BASELINE_TAG} tag")
            return BASELINE_TAG

        if skip_gate:
            self._emit(f"Skipping the baseline gate — trusting that {self.config.name} is green")
        else:
            self._emit("Running the project gate on the baseline (it must be green before anything starts)")
            failure = self.gate.run_gate_commands()
            if failure:
                raise PreflightError(
                    f"The baseline is RED: gate {failure.stage} failed (`{failure.command}`).\n"
                    "Fix HEAD first — the harness can only tell a shift's breakage from inherited "
                    "breakage if it starts from green.\n\n"
                    f"{failure.output[-2000:]}"
                )
            self._emit("Baseline gate is green")

        self.gate._git("tag", BASELINE_TAG)
        return BASELINE_TAG

    # MARK: - The loop

    def run(self, *, max_iterations: int | None = None, once: bool = False) -> RunSummary:
        """Work until done, stopped, or out of iterations."""
        summary = RunSummary()
        limit = 1 if once else max_iterations

        while limit is None or summary.iterations < limit:
            plan = self.gate.begin()

            if plan.step is NextStep.DONE:
                summary.completed = True
                summary.stop_reason = plan.reason or "every feature passes"
                self._emit(f"DONE — {summary.stop_reason}")
                break
            if plan.step is NextStep.STOP:
                summary.stop_reason = plan.reason
                self._emit(f"STOP — {plan.reason}")
                notifications.notify_run_event(
                    "failed", f"{self.config.name}: the run stopped. {plan.reason.splitlines()[0]}"
                )
                break

            feature = plan.feature
            try:
                attempt, previous_failures = self.store.start(feature.id)
            except FeatureError as e:
                # Auto-blocked on its last attempt. Not a stop: the next
                # iteration simply picks something else.
                self._emit(str(e))
                continue

            status = self.store.status()
            self._emit(
                f"Shift {self.state.iteration + 1}: {feature.id} on {plan.model} "
                f"(attempt {attempt}/{self.config.features.max_attempts}) — {status}"
            )

            try:
                decision = self._run_one(feature, plan.model, attempt, previous_failures)
            except AgentEnvironmentError as e:
                summary.stop_reason = f"the agent could not run: {e}"
                self._emit(f"STOP — {summary.stop_reason} ({feature.id}'s attempt was refunded)")
                notifications.notify_run_event("failed", f"{self.config.name}: {summary.stop_reason}")
                break
            summary.record(decision)
            self._report(decision)

            if decision.evaluation_due:
                summary.evaluations += 1
                self._evaluate(decision)

        if not summary.stop_reason and limit is not None:
            summary.stop_reason = f"reached the {limit}-iteration limit"
        return summary

    def _run_one(self, feature, model: str, attempt: int, previous_failures: str) -> GateDecision:
        """One shift, start to verdict."""
        prompt = build_shift_prompt(
            feature,
            self.config,
            attempt=attempt,
            previous_failures=previous_failures,
            project_context=self._project_context(),
        )

        started_at = datetime.now(timezone.utc).isoformat()
        wall_start = time.monotonic()
        result = run_shift(
            feature,
            self.config,
            prompt=prompt,
            model=model,
            state_dir=self.state.state_dir,
            agent_name=self.agent_name,
            build_command=self.build_command,
            timeout=self.shift_timeout,
            log_path=self.state.state_dir / "logs" / f"{feature.id}-{attempt}.log",
        )

        if result.environment_problem:
            # Not the agent's work, so not the gate's to judge. Undo anything
            # half-written, give the attempt back, and stop the run.
            self.gate.rollback()
            self.store.refund_attempt(feature.id)
            raise AgentEnvironmentError(result.environment_problem)

        if result.self_reported_blocked:
            # The agent noticed the spec was wrong rather than guessing, which is
            # the outcome worth having. Handled here instead of by the gate, and
            # in this exact order:
            #
            #   roll back, THEN block, THEN commit.
            #
            # Blocking before the rollback writes the block into the feature
            # list and the rollback then throws it away — which is precisely
            # what happened, and the feature came back unblocked on the next
            # iteration to be attempted again.
            self.gate.rollback()
            self.store.block(feature.id, result.blocked_reason)
            # The attempt is refunded: this feature will be retried once a human
            # clarifies it, and must not arrive already out of budget.
            self.store.refund_attempt(feature.id)
            self.gate.commit_feature_list(f"{feature.id} blocked: {result.blocked_reason[:120]}")
            self._emit(f"{feature.id} blocked by the agent: {result.blocked_reason}")
            notifications.notify_run_event(
                "hold",
                f"{self.config.name}: the agent set {feature.id} aside — {result.blocked_reason[:200]}",
            )
            decision = GateDecision(
                verdict=Verdict.BLOCKED,
                feature_id=feature.id,
                iteration=self.state.next_iteration(),
                model=model,
                reason=result.blocked_reason,
                blocked_feature=True,
            )
            self._record_shift(feature, result, decision, attempt, started_at, time.monotonic() - wall_start)
            return decision

        decision = self.gate.judge(feature.id)
        self._record_shift(feature, result, decision, attempt, started_at, time.monotonic() - wall_start)
        return decision

    def _project_context(self) -> str:
        """A short description of the stack, when the repo says one.

        Deliberately thin for now: Phase 4 wires in `repo_intel`'s stack
        detection and per-repo learnings. Guessing at it here would put a second
        copy of that logic in the tree.
        """
        return ""

    def _record_shift(self, feature, result, decision, attempt, started_at, duration) -> None:
        if self.db is None:
            return
        try:
            self.db.record_shift(
                self.config.name,
                feature.id,
                feature_title=feature.title,
                iteration=decision.iteration,
                attempt=attempt,
                agent=result.agent,
                model=result.model,
                verdict=decision.verdict.value,
                reason=decision.reason[:2000],
                exit_code=result.exit_code,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc).isoformat(),
                duration_seconds=duration,
            )
        except Exception:
            # Observability must never be able to stop the run.
            log.warning("Could not record the shift", exc_info=True)

    def _report(self, decision: GateDecision) -> None:
        if decision.verdict is Verdict.ACCEPTED:
            passed = ", ".join(decision.newly_passing) or "nothing new"
            self._emit(f"ACCEPTED {decision.feature_id} — now passing: {passed}")
            return
        if decision.verdict is Verdict.NO_OP:
            self._emit(f"NO-OP {decision.feature_id} — the agent committed nothing (stall {decision.stall})")
            return
        if decision.verdict is Verdict.BLOCKED:
            # Already reported where it happened, with the agent's own wording.
            return
        first_line = decision.reason.strip().splitlines()[0] if decision.reason.strip() else "(no reason)"
        self._emit(f"REJECTED {decision.feature_id} (stall {decision.stall}) — rolled back. {first_line}")
        if decision.blocked_feature:
            self._emit(f"{decision.feature_id} is now blocked: it has used all its attempts.")
            notifications.notify_run_event(
                "hold",
                f"{self.config.name}: {decision.feature_id} is blocked after "
                f"{self.config.features.max_attempts} rejected shifts. "
                f'`backporcher unblock {decision.feature_id} "<what you decided>"`',
            )

    def _evaluate(self, decision: GateDecision) -> None:
        """Hand the recent range to an adversarial reviewer."""
        self._emit("Evaluation due — launching the adversarial evaluator")
        try:
            outcome = run_evaluation(
                self.config,
                self.store,
                self.state,
                self.gate,
                agent_name=self.agent_name,
                build_command=self.build_command,
            )
        except Exception:
            # The evaluator is a check on quality, not a gate. If it falls over,
            # the run continues and the features it would have reopened stay
            # passing — which is the pre-existing state, not a regression.
            log.warning("The evaluator failed; continuing", exc_info=True)
            self._emit("The evaluator failed. Continuing; nothing was reopened.")
            return

        if outcome.reopened:
            self._emit(f"The evaluator reopened {len(outcome.reopened)}: {', '.join(outcome.reopened)}")
        else:
            self._emit("The evaluator found nothing to reopen")
        if outcome.report_path:
            self._emit(f"Report: {outcome.report_path}")


def make_orchestrator(
    config: ProjectConfig,
    *,
    db=None,
    baseline_ref: str = BASELINE_TAG,
    agent_name: str = "claude",
    build_command=None,
    shift_timeout: int = DEFAULT_SHIFT_TIMEOUT_SECONDS,
    on_event=None,
) -> Orchestrator:
    """Assemble the store, state, gate and loop for one repo."""
    state_dir = Path(config.features_path).parent / "state"
    store = FeatureStore(config.features_path, config.features.max_attempts, repo_root=config.root)
    state = RunState(state_dir)
    gate = Gate(config, store, state, baseline_ref=baseline_ref)
    return Orchestrator(
        config,
        store,
        state,
        gate,
        db=db,
        agent_name=agent_name,
        build_command=build_command,
        shift_timeout=shift_timeout,
        on_event=on_event,
    )
