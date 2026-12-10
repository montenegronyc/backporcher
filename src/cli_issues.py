"""`backporcher issues 12 15 18`: each named issue becomes its own pull request.

Build step 1 of docs/issue-to-pr-design.md: one issue at a time, gate-checked,
no review agent or CI watching yet.
"""

from __future__ import annotations

import logging
import sys

from .agent_health import AgentEnvironmentError, check_claude_ready
from .cli_render import console
from .cli_run import LOG_DATE_FORMAT, LOG_FORMAT, _resolve_config
from .constants import clean_agent_env
from .issue_github import GitHubError, check_gh_signed_in, fetch_issue
from .issue_run import IssueResult, IssueRunner, Outcome
from .issue_worktree import WorktreeError

OUTCOME_STYLE = {
    Outcome.PR_OPENED: "success",
    Outcome.BLOCKED: "accent",
    Outcome.GAVE_UP: "failure",
    Outcome.SKIPPED: "muted",
    Outcome.BASE_RED: "failure",
}


def _preflight(config) -> list[str]:
    problems = []
    if config.gate.is_empty():
        problems.append("[gate] in backporcher.toml is empty, so nothing would check the work.")
    gh_problem = check_gh_signed_in(config.root)
    if gh_problem:
        problems.append(gh_problem)
    agent_problem = check_claude_ready(clean_agent_env())
    if agent_problem:
        problems.append(agent_problem)
    return problems


def _summary(out, results: list[IssueResult]) -> None:
    out.print()
    for result in results:
        style = OUTCOME_STYLE[result.outcome]
        reason_line = result.reason.splitlines()[0] if result.reason else ""
        detail = result.pr_url or reason_line
        out.print(f"  #{result.number:<6} [{style}]{result.outcome.value:<10}[/{style}] {detail}")


def cmd_issues(args):
    out = console()
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
    config = _resolve_config(args)

    problems = _preflight(config)
    if problems:
        for problem in problems:
            out.print(f"[failure]Preflight:[/failure] {problem}")
        sys.exit(1)

    runner = IssueRunner(config, emit=lambda message: logging.getLogger("backporcher.issues").info(message))
    results: list[IssueResult] = []
    stop_reason = ""
    for number in args.numbers:
        try:
            issue = fetch_issue(config.root, number)
            result = runner.run(issue)
        except AgentEnvironmentError as e:
            stop_reason = f"the agent could not run: {e}"
            break
        except (GitHubError, WorktreeError) as e:
            result = IssueResult(number, Outcome.SKIPPED, reason=str(e))
        results.append(result)
        if result.outcome is Outcome.BASE_RED:
            stop_reason = f"{result.reason}. Fix the base branch first; no issue on it can be judged."
            break

    _summary(out, results)
    if stop_reason:
        out.print(f"\n[failure]Stopped:[/failure] {stop_reason}")
    opened = sum(r.outcome is Outcome.PR_OPENED for r in results)
    out.print(f"\n{opened} of {len(args.numbers)} issue(s) became a PR.")
    sys.exit(0 if opened == len(args.numbers) else 1)
