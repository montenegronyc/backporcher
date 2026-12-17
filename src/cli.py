"""CLI entry point: backporcher {status,cancel,cleanup,fleet,repo,worker}."""

import argparse

from .cli_control import (
    cmd_approve,
    cmd_edit,
    cmd_escalate,
    cmd_hold,
    cmd_pause,
    cmd_reject,
    cmd_release,
    cmd_requeue,
    cmd_resume,
)
from .cli_init import cmd_init
from .cli_issues import cmd_issues
from .cli_plan import cmd_plan
from .cli_repo import cmd_repo_add, cmd_repo_learnings, cmd_repo_list, cmd_repo_verify
from .cli_run import cmd_block, cmd_reopen, cmd_run, cmd_unblock
from .cli_stats import cmd_stats
from .cli_tasks import cmd_cancel, cmd_cleanup, cmd_fleet, cmd_status


def main():
    parser = argparse.ArgumentParser(
        prog="backporcher",
        description="Parallel Claude Code agent dispatcher — GitHub Issues as task queue",
    )
    sub = parser.add_subparsers(dest="command")

    # repo
    repo_parser = sub.add_parser("repo", help="Manage repos")
    repo_sub = repo_parser.add_subparsers(dest="repo_command")

    repo_add = repo_sub.add_parser("add", help="Add a repo")
    repo_add.add_argument("url", help="GitHub repo URL")
    repo_add.add_argument("--branch", default="main", help="Default branch")

    repo_sub.add_parser("list", help="List repos")

    repo_verify = repo_sub.add_parser("verify", help="Set build/test verify command")
    repo_verify.add_argument("name", help="Repo name")
    repo_verify.add_argument("verify_cmd", nargs="*", help="Verify command (omit to clear)")

    repo_learnings = repo_sub.add_parser("learnings", help="Show recorded learnings for a repo")
    repo_learnings.add_argument("name", help="Repo name")

    # init
    init_parser = sub.add_parser("init", help="Write a backporcher.toml for this repo, detecting its gate")
    init_parser.add_argument("--repo", help="Repo root (default: the current directory)")
    init_parser.add_argument("--force", action="store_true", help="Overwrite an existing backporcher.toml")

    # plan
    plan_parser = sub.add_parser("plan", help="Create or inspect the repo's feature list")
    plan_parser.add_argument("--repo", help="Repo root (default: search upward for backporcher.toml)")
    plan_parser.add_argument("--show", action="store_true", help="Show the current list instead of writing one")
    plan_parser.add_argument("--from-issues", metavar="OWNER/REPO", help="Populate from labelled GitHub issues")
    plan_parser.add_argument("--force", action="store_true", help="Overwrite an existing feature list")

    # issues
    issues_parser = sub.add_parser("issues", help="Turn each named GitHub issue into its own pull request")
    issues_parser.add_argument("numbers", type=int, nargs="+", help="Issue numbers, worked in this order")
    issues_parser.add_argument("--repo", help="Repo root (default: search upward for backporcher.toml)")
    planning = issues_parser.add_mutually_exclusive_group()
    planning.add_argument(
        "--plan-only",
        action="store_true",
        help="Write backporcher/state/plan.json and stop, so you can read or edit it",
    )
    planning.add_argument("--replan", action="store_true", help="Ignore a saved plan for these issues and plan again")
    planning.add_argument(
        "--no-plan", action="store_true", help="Skip planning: every issue runs at once, each from the base branch"
    )

    # run
    run_parser = sub.add_parser("run", help="Run the orchestrator loop over the feature list")
    run_parser.add_argument("--repo", help="Repo root (default: search upward for backporcher.toml)")
    run_parser.add_argument("--once", action="store_true", help="Run a single shift and stop")
    run_parser.add_argument("--max-iterations", type=int, help="Stop after this many shifts")
    run_parser.add_argument("--parallel", type=int, help="Concurrent agents (not implemented yet)")
    run_parser.add_argument(
        "--skip-baseline-gate",
        action="store_true",
        help="Do not run the gate on the baseline first (only if you know HEAD is green)",
    )
    run_parser.add_argument(
        "--allow-any-branch",
        action="store_true",
        help="Permit running on main/master, where a rollback would discard your own work",
    )
    run_parser.add_argument("--no-caffeinate", action="store_true", help="Do not keep the machine awake for the run")

    # feature-level commands
    for name, help_text in (
        ("reopen", "Put a passing feature back on the list (the evaluator uses this)"),
        ("unblock", "Return a blocked feature to the queue and refund its attempts"),
        ("block", "Set a feature aside until a human decides something"),
    ):
        feature_parser = sub.add_parser(name, help=help_text)
        feature_parser.add_argument("feature_id", help="Feature ID, e.g. WIDGET-001")
        feature_parser.add_argument("reason", nargs="*", help="Why")
        feature_parser.add_argument("--repo", help="Repo root")

    # fleet
    sub.add_parser("fleet", help="Active work overview")

    # status
    status_parser = sub.add_parser("status", help="Check task status")
    status_parser.add_argument("task_id", nargs="?", help="Task ID for detail view")

    # cancel
    cancel_parser = sub.add_parser("cancel", help="Cancel a task")
    cancel_parser.add_argument("task_id", help="Task ID")

    # cleanup
    cleanup_parser = sub.add_parser("cleanup", help="Remove worktrees")
    cleanup_parser.add_argument("task_id", nargs="?", help="Task ID (or all)")

    # approve / hold / release / pause / resume
    approve_parser = sub.add_parser("approve", help="Approve a held task (merge or dispatch)")
    approve_parser.add_argument("task_id", help="Task ID")

    hold_parser = sub.add_parser("hold", help="Set user hold on a task")
    hold_parser.add_argument("task_id", help="Task ID")

    release_parser = sub.add_parser("release", help="Release a user hold")
    release_parser.add_argument("task_id", help="Task ID")

    reject_parser = sub.add_parser("reject", help="Abandon in-flight work on a task")
    reject_parser.add_argument("task_id", help="Task ID")

    edit_parser = sub.add_parser("edit", help="Rewrite a queued, failed or held task")
    edit_parser.add_argument("task_id", help="Task ID")
    edit_parser.add_argument("--prompt", help="Replacement task prompt")
    edit_parser.add_argument("--model", help="Model to use")
    edit_parser.add_argument("--agent", help="Agent backend to use")
    edit_parser.add_argument("--priority", type=int, help="Dispatch priority (lower runs first)")

    requeue_parser = sub.add_parser("requeue", help="Run a finished task again from a clean slate")
    requeue_parser.add_argument("task_id", help="Task ID")
    requeue_parser.add_argument("--prompt", help="Replacement task prompt")
    requeue_parser.add_argument("--model", help="Model to use")
    requeue_parser.add_argument("--agent", help="Agent backend to use")

    escalate_parser = sub.add_parser("escalate", help="Move a task to a stronger model")
    escalate_parser.add_argument("task_id", help="Task ID")
    escalate_parser.add_argument("--model", default="opus", help="Target model (default: opus)")

    sub.add_parser("pause", help="Pause the dispatch queue")
    sub.add_parser("resume", help="Resume the dispatch queue")

    # stats
    sub.add_parser("stats", help="Pipeline performance stats")

    args = parser.parse_args()

    if args.command == "repo":
        if args.repo_command == "add":
            cmd_repo_add(args)
        elif args.repo_command == "list":
            cmd_repo_list(args)
        elif args.repo_command == "verify":
            cmd_repo_verify(args)
        elif args.repo_command == "learnings":
            cmd_repo_learnings(args)
        else:
            repo_parser.print_help()
    elif args.command == "init":
        cmd_init(args)
    elif args.command == "issues":
        cmd_issues(args)
    elif args.command == "plan":
        cmd_plan(args)
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "reopen":
        cmd_reopen(args)
    elif args.command == "unblock":
        cmd_unblock(args)
    elif args.command == "block":
        cmd_block(args)
    elif args.command == "fleet":
        cmd_fleet(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "cancel":
        cmd_cancel(args)
    elif args.command == "cleanup":
        cmd_cleanup(args)
    elif args.command == "approve":
        cmd_approve(args)
    elif args.command == "hold":
        cmd_hold(args)
    elif args.command == "release":
        cmd_release(args)
    elif args.command == "reject":
        cmd_reject(args)
    elif args.command == "edit":
        cmd_edit(args)
    elif args.command == "requeue":
        cmd_requeue(args)
    elif args.command == "escalate":
        cmd_escalate(args)
    elif args.command == "pause":
        cmd_pause(args)
    elif args.command == "resume":
        cmd_resume(args)
    elif args.command == "stats":
        cmd_stats(args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
