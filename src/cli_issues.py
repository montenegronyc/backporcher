"""`backporcher issues 12 15 18`: each named issue becomes its own pull request.

Steps 1-4 of docs/issue-to-pr-design.md: planned, gate-checked and reviewed by
a second model, many issues at once under adaptive limits. No CI watching yet.
"""

from __future__ import annotations

import logging
import sys

from rich.markup import escape

from .agent_health import AgentEnvironmentError, check_claude_answers, check_claude_ready
from .cli_render import console
from .cli_run import LOG_DATE_FORMAT, LOG_FORMAT, _resolve_config
from .constants import clean_agent_env
from .issue_github import GitHubError, check_gh_signed_in, fetch_issue
from .issue_order import order_issues
from .issue_plan import Plan, PlanError, PlanMismatch, load_plan, plan_path, run_planner, save_plan
from .issue_run import IssueResult, Outcome
from .issue_scheduler import IssueScheduler, free_disk_problem

OUTCOME_STYLE = {
    Outcome.PR_OPENED: "success",
    Outcome.BLOCKED: "accent",
    Outcome.GAVE_UP: "failure",
    Outcome.SKIPPED: "muted",
    Outcome.BASE_RED: "failure",
}


def _preflight(config) -> list[str]:
    problems = []
    if config.gate.is_empty:
        problems.append("[gate] in backporcher.toml is empty, so nothing would check the work.")
    gh_problem = check_gh_signed_in(config.root)
    if gh_problem:
        problems.append(gh_problem)
    disk_problem = free_disk_problem(config)
    if disk_problem:
        problems.append(disk_problem)
    agent_problem = check_claude_ready(clean_agent_env())
    if agent_problem:
        problems.append(agent_problem)
    else:
        # Not every account has every model: find out before any coding is paid for.
        reviewer_problem = check_claude_answers(clean_agent_env(), config.agents.evaluator_model)
        if reviewer_problem:
            problems.append(f"{reviewer_problem} Set `evaluator_model` under [agents] to a model you have.")
    return problems


def _summary(out, results: list[IssueResult]) -> None:
    out.print()
    for result in results:
        style = OUTCOME_STYLE[result.outcome]
        reason_line = result.reason.splitlines()[0] if result.reason else ""
        detail = result.pr_url or reason_line
        out.print(f"  #{result.number:<6} [{style}]{result.outcome.value:<10}[/{style}] {detail}")


def _get_plan(out, config, numbers: list[int], replan: bool) -> Plan:
    """The saved plan for exactly these issues, or a new one from the planner."""
    path = plan_path(config)
    if not replan:
        try:
            plan = load_plan(path, numbers)
            out.print(f"Using the saved plan at {path} (--replan to plan again).")
            return plan
        except PlanMismatch:
            pass
    issues = [fetch_issue(config.root, number) for number in numbers]
    model = config.issues.planner_model
    out.print(f"Planning {len(numbers)} issue(s) with {model}; it reads the code, so this takes a few minutes…")
    plan = run_planner(config, issues, model=model)
    save_plan(plan, path)
    out.print(f"Plan written to {path}")
    return plan


def _show_plan(out, plan: Plan, numbers: list[int]) -> None:
    orders = order_issues(plan, numbers)
    out.print()
    for number in numbers:
        order, entry = orders[number], plan.entry(number)
        if order.unclear:
            how = f"[accent]skipped, needs an answer:[/accent] {escape(order.unclear)}"
        else:
            parts = [f"stacked on #{order.stack_on}"] if order.stack_on is not None else []
            waits = [n for n in order.after if n != order.stack_on]
            if waits:
                parts.append("after " + ", ".join(f"#{n}" for n in waits))
            how = ", ".join(parts) or "starts at once"
        out.print(f"  #{number:<6} {entry.difficulty:<9} {how}")
    out.print()


def cmd_issues(args):
    out = console()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    config = _resolve_config(args)

    problems = _preflight(config)
    if problems:
        for problem in problems:
            out.print(f"[failure]Preflight:[/failure] {escape(problem)}")
        sys.exit(1)

    plan = None
    if not args.no_plan:
        try:
            plan = _get_plan(out, config, args.numbers, args.replan)
        except (PlanError, GitHubError, AgentEnvironmentError) as e:
            out.print(f"[failure]Planning failed:[/failure] {escape(str(e))}")
            out.print("Fix the plan file, run again with --replan, or skip planning with --no-plan.")
            sys.exit(1)
        _show_plan(out, plan, args.numbers)
        if args.plan_only:
            out.print(f"Stopped before any coding (--plan-only). Edit {plan_path(config)} if you disagree.")
            sys.exit(0)

    scheduler = IssueScheduler(
        config,
        fetch=lambda number: fetch_issue(config.root, number),
        emit=lambda message: logging.getLogger("backporcher.issues").info(message),
    )
    results = scheduler.run(args.numbers, plan)
    stop_reason = scheduler.stop_reason

    _summary(out, results)
    if stop_reason:
        out.print(f"\n[failure]Stopped:[/failure] {stop_reason}")
    for first, second, shared in scheduler.unplanned_overlaps:
        out.print(
            f"[accent]Unplanned overlap:[/accent] #{first} and #{second} both changed "
            f"{', '.join(shared)}; whichever merges second may need a rebase."
        )
    opened = sum(r.outcome is Outcome.PR_OPENED for r in results)
    out.print(
        f"\n{opened} of {len(args.numbers)} issue(s) became a PR. "
        f"Peak agents at once: {scheduler.agents.peak}. Status: {scheduler.board.path}"
    )
    sys.exit(0 if opened == len(args.numbers) else 1)
