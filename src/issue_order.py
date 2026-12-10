"""Turn a plan into what each issue must wait for, and what it starts from.

Pure: no git, no threads. src/issue_scheduler.py does the waiting.

The rules (docs/issue-to-pr-design.md, "Planning"):

- An issue with exactly one dependency is **stacked** on it: its branch is cut
  from the parent's branch and its PR targets that branch.
- An issue with several dependencies waits for all of them, starts from the
  base branch, and says in its PR which ones must merge first.
- Issues whose `touches` overlap do not run at the same time. Each waits for
  the overlapping issues *earlier in dependency order*. Waiting only on
  earlier ones is what makes deadlock impossible: an issue that depends on a
  later-listed one is simply ordered after it.
- An issue the plan calls unclear is not started at all.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .issue_plan import Plan, overlapping_paths


@dataclass
class IssueOrder:
    number: int
    #: Issues that must finish (PR or not) before this one starts.
    after: list[int] = field(default_factory=list)
    #: The parent issue this one's branch and PR are stacked on.
    stack_on: int | None = None
    #: Issues that must have a PR for this one to make sense at all.
    needs_pr_from: list[int] = field(default_factory=list)
    difficulty: str = ""
    unclear: str = ""
    #: Shown at the top of the PR body.
    notes: list[str] = field(default_factory=list)


def dependency_order(plan: Plan, numbers: list[int]) -> list[int]:
    """Every issue after its dependencies; otherwise the order the user gave."""
    placed: list[int] = []
    remaining = list(numbers)
    while remaining:
        for number in remaining:
            if all(dep in placed for dep in plan.entry(number).depends_on):
                placed.append(number)
                remaining.remove(number)
                break
        else:  # pragma: no cover — plan validation refuses cycles first
            raise ValueError("dependency cycle")
    return placed


def order_issues(plan: Plan, numbers: list[int]) -> dict[int, IssueOrder]:
    sequence = dependency_order(plan, numbers)
    orders: dict[int, IssueOrder] = {}
    for position, number in enumerate(sequence):
        entry = plan.entry(number)
        order = IssueOrder(number, difficulty=entry.difficulty, unclear=entry.unclear)
        deps = list(entry.depends_on)
        order.after.extend(deps)
        order.needs_pr_from.extend(deps)
        if len(deps) == 1:
            order.stack_on = deps[0]
            order.notes.append(f"Stacked on #{deps[0]}: merge that PR first.")
        elif deps:
            listed = ", ".join(f"#{d}" for d in deps)
            order.notes.append(f"Builds on {listed}: merge those first.")
        for earlier in sequence[:position]:
            if earlier in order.after:
                continue
            shared = overlapping_paths(plan.entry(earlier), entry)
            if shared:
                order.after.append(earlier)
                order.notes.append(
                    f"Likely to conflict with #{earlier} (both change {', '.join(shared)}); "
                    f"it ran after #{earlier} so they never edited at once."
                )
        orders[number] = order
    _refuse_wait_cycles(orders, sequence)
    return orders


def _refuse_wait_cycles(orders: dict[int, IssueOrder], sequence: list[int]) -> None:
    """Every wait must point at an issue placed earlier, or threads would wait forever.

    The rules above guarantee it; this check makes a future mistake in them a
    loud error at the start of a run instead of a run that silently hangs.
    """
    position = {number: index for index, number in enumerate(sequence)}
    for number, order in orders.items():
        for earlier in order.after:
            if position[earlier] >= position[number]:
                raise ValueError(f"internal ordering error: #{number} would wait on #{earlier}, which waits on it")
