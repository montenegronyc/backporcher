"""Many issues at once: a thread per issue, held back by the shared limits.

Build steps 2 and 3 of docs/issue-to-pr-design.md. Without a plan every issue
is independent: cut from main, its own PR, all in parallel. With a plan
(src/issue_plan.py, ordered by src/issue_order.py) an issue first waits for
the issues it must follow, then starts from the base branch, or from its
parent's branch when it is stacked. Waiting costs no agent slot: the slot is
taken only when the issue actually starts.

Threads, not processes: each worker spends its life waiting on a subprocess
(the agent, the gate, git), so the GIL is never the bottleneck.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from .agent_health import AgentEnvironmentError
from .feature_model import DEFAULT_DIFFICULTY
from .issue_github import GitHubError, Issue
from .issue_limits import (
    AUTO_AGENT_CAP,
    AUTO_START_AGENTS,
    AgentLimiter,
    GateSlots,
    LimitEvent,
    default_gate_slots,
)
from .issue_order import IssueOrder, order_issues
from .issue_plan import Plan
from .issue_run import IssueResult, IssueRunner, Outcome, worktrees_root
from .issue_worktree import WorktreeError
from .project_config import ProjectConfig

log = logging.getLogger("backporcher.issues")

STATUS_FILENAME = "status.md"
BYTES_PER_GB = 1024**3


def free_disk_problem(config: ProjectConfig) -> str | None:
    """None if there is room for the worktrees, else what is short."""
    where = worktrees_root(config.root).parent
    free_gb = shutil.disk_usage(where).free / BYTES_PER_GB
    if free_gb < config.issues.min_free_gb:
        return (
            f"Only {free_gb:.0f} GB free beside the repo ({where}); [issues].min_free_gb is "
            f"{config.issues.min_free_gb}. Each issue gets a worktree with its own build output."
        )
    return None


def make_limits(config: ProjectConfig, on_event: Callable[[LimitEvent], None]) -> tuple[AgentLimiter, GateSlots]:
    fixed = config.issues.max_agents
    if fixed is None:
        agents = AgentLimiter(AUTO_START_AGENTS, AUTO_AGENT_CAP, adaptive=True, on_event=on_event)
    else:
        agents = AgentLimiter(fixed, fixed, adaptive=False, on_event=on_event)
    gates = GateSlots(config.issues.max_gates or default_gate_slots())
    return agents, gates


class StatusBoard:
    """Each issue's stage, kept in memory and in a file anyone can open."""

    def __init__(self, path: Path, numbers: list[int]):
        self.path = path
        self.stages: dict[int, str] = {number: "queued" for number in numbers}
        self.links: dict[int, str] = {}
        self._lock = threading.Lock()

    def set(self, number: int, stage: str, link: str = "") -> None:
        with self._lock:
            self.stages[number] = stage
            if link:
                self.links[number] = link
            self._write()

    def _write(self) -> None:
        lines = [
            f"# backporcher issues — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "",
            "| Issue | Stage | PR |",
            "|---|---|---|",
        ]
        lines += [f"| #{n} | {stage} | {self.links.get(n, '')} |" for n, stage in self.stages.items()]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        os.replace(tmp, self.path)


class IssueScheduler:
    """Runs a list of issues in parallel and collects one result per issue."""

    def __init__(
        self,
        config: ProjectConfig,
        *,
        fetch: Callable[[int], Issue],
        runner_factory: Callable[..., IssueRunner] = IssueRunner,
        emit: Callable[[str], None] | None = None,
    ):
        self.config = config
        self.fetch = fetch
        self.emit = emit or (lambda message: log.info(message))
        self.agents, self.gates = make_limits(config, self._limit_changed)
        self.stop_reason = ""
        self._stop = threading.Event()
        self.board: StatusBoard | None = None
        #: Pairs of PRs whose real diffs share files the plan did not predict.
        self.unplanned_overlaps: list[tuple[int, int, list[str]]] = []
        self._finished: dict[int, threading.Event] = {}
        self._results: dict[int, IssueResult] = {}
        self.runner = runner_factory(
            config, emit=self.emit, agents=self.agents, gates=self.gates, on_stage=self._stage, stop=self._stop
        )

    def _limit_changed(self, event: LimitEvent) -> None:
        if event.kind == "raised":
            self.emit(f"agents: no rate limits lately, now up to {event.limit} at once")
        else:
            self.emit(f"agents: rate-limited, now up to {event.limit} at once, pausing {event.pause_seconds:.0f}s")

    def _stage(self, number: int, stage: str) -> None:
        if self.board is not None:
            self.board.set(number, stage)

    def _one(self, issue: Issue, order: IssueOrder | None) -> IssueResult:
        result = IssueResult(issue.number, Outcome.SKIPPED, reason="did not run")
        try:
            result = self._ordered(issue, order)
        finally:
            self._results[issue.number] = result
            self._finished[issue.number].set()
        return result

    def _ordered(self, issue: Issue, order: IssueOrder | None) -> IssueResult:
        """Wait for what the plan says comes first, then run from the right base."""
        if order is None:
            return self._started(issue)
        number = issue.number
        if order.unclear:
            return self._skipped(number, f"the plan says this needs a human answer first: {order.unclear}")
        if order.after:
            self._stage(number, "waiting on " + ", ".join(f"#{n}" for n in order.after))
        for earlier in order.after:
            self._finished[earlier].wait()
        if self._stop.is_set():
            return self._skipped(number, "not started: the run was stopped")
        missing = [n for n in order.needs_pr_from if self._results[n].outcome is not Outcome.PR_OPENED]
        if missing:
            listed = ", ".join(f"#{n}" for n in missing)
            return self._skipped(number, f"builds on {listed}, which ended without a PR")
        base = self._results[order.stack_on].branch if order.stack_on is not None else ""
        return self._started(
            issue, base=base, difficulty=order.difficulty or DEFAULT_DIFFICULTY, note="\n> ".join(order.notes)
        )

    def _skipped(self, number: int, reason: str) -> IssueResult:
        result = IssueResult(number, Outcome.SKIPPED, reason=reason)
        if self.board is not None:
            self.board.set(number, result.outcome.value)
        return result

    def _started(self, issue: Issue, **choices) -> IssueResult:
        number = issue.number
        try:
            result = self.runner.run(issue, **choices)
        except AgentEnvironmentError as e:
            self.stop_reason = self.stop_reason or f"the agent could not run: {e}"
            self._stop.set()
            return IssueResult(number, Outcome.SKIPPED, reason=str(e))
        except (GitHubError, WorktreeError) as e:
            result = IssueResult(number, Outcome.SKIPPED, reason=str(e))
        if result.outcome is Outcome.BASE_RED:
            self.stop_reason = self.stop_reason or f"{result.reason}. Fix the base branch first."
            self._stop.set()
        if self.board is not None:
            self.board.set(number, result.outcome.value, result.pr_url)
        return result

    def run(self, numbers: list[int], plan: Plan | None = None) -> list[IssueResult]:
        """Every issue, in parallel up to the limits and in the plan's order. Results come back in input order."""
        self.board = StatusBoard(self.config.features_path.parent / "state" / STATUS_FILENAME, numbers)
        self.emit(
            f"{len(numbers)} issue(s); agents start at {self.agents.limit} "
            f"({'auto, up to ' + str(self.agents.cap) if self.agents.adaptive else 'fixed'}), "
            f"gates at {self.gates.count}"
        )
        by_number: dict[int, IssueResult] = {}
        orders = order_issues(plan, numbers) if plan is not None else {}
        self._finished = {number: threading.Event() for number in numbers}
        self._results = {}
        # Fetched one at a time, up front: a burst of parallel API calls is
        # what GitHub's abuse limits catch, and a bad number fails fast.
        issues: list[Issue] = []
        for number in numbers:
            try:
                issues.append(self.fetch(number))
            except GitHubError as e:
                by_number[number] = IssueResult(number, Outcome.SKIPPED, reason=str(e))
                self._results[number] = by_number[number]
                self._finished[number].set()
                self.board.set(number, Outcome.SKIPPED.value)
        # One thread per issue; the agent limiter decides how many do work.
        with ThreadPoolExecutor(max_workers=max(1, len(issues)), thread_name_prefix="issue") as pool:
            futures = {pool.submit(self._one, issue, orders.get(issue.number)): issue.number for issue in issues}
            for future in as_completed(futures):
                result = future.result()
                by_number[result.number] = result
        self.unplanned_overlaps = find_unplanned_overlaps(by_number, orders)
        return [by_number[number] for number in numbers]


def find_unplanned_overlaps(
    results: dict[int, IssueResult], orders: dict[int, IssueOrder]
) -> list[tuple[int, int, list[str]]]:
    """PRs that changed the same files although nothing ordered them.

    `touches` is a prediction; this checks it against what was really changed,
    so a likely merge conflict is reported instead of found by the reviewer.
    """
    opened = sorted(n for n, r in results.items() if r.outcome is Outcome.PR_OPENED)
    overlaps = []
    for i, first in enumerate(opened):
        for second in opened[i + 1 :]:
            ordered = first in getattr(orders.get(second), "after", []) or second in getattr(
                orders.get(first), "after", []
            )
            shared = sorted(set(results[first].files) & set(results[second].files))
            if shared and not ordered:
                overlaps.append((first, second, shared))
    return overlaps
