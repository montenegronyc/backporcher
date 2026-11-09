"""`backporcher run`, and the feature-level commands around it.

`run` is the orchestrator loop. `reopen` is what the adversarial evaluator calls
when it finds a vacuous pass — it is a real command and not an internal detail,
because the evaluator is an agent and reaches it through the shell. `unblock` is
what a human runs after clarifying a feature the agents could not do.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from . import notifications
from .cli_render import console
from .config import load_config
from .db_sync import SyncDatabase
from .feature_model import FeatureError
from .features import FeatureStore
from .mac import reexec_under_caffeinate
from .orchestrator import BASELINE_TAG, PreflightError, make_orchestrator
from .project_config import ProjectConfigError, find_project_root, load_project_config
from .run_lock import acquire_run_lock

#: The run prints a line per step, so logging is the output, not a side channel.
LOG_FORMAT = "%(asctime)s %(levelname)-5s %(message)s"
LOG_DATE_FORMAT = "%H:%M:%S"


def _resolve_config(args):
    out = console()
    root = Path(args.repo) if getattr(args, "repo", None) else find_project_root()
    if root is None:
        out.print(
            "[failure]Not inside a backporcher project.[/failure] "
            "Create a backporcher.toml in the repo, or pass --repo."
        )
        sys.exit(1)
    try:
        return load_project_config(root)
    except ProjectConfigError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)


def _store(config) -> FeatureStore:
    return FeatureStore(config.features_path, config.features.max_attempts, repo_root=config.root)


def cmd_run(args):
    """Run features until there are none left, or something says stop."""
    out = console()
    config = _resolve_config(args)

    if args.parallel and args.parallel > 1:
        out.print(
            f"[failure]--parallel {args.parallel} is not implemented yet.[/failure] "
            "Parallel worktree scheduling is Phase 3; see docs/harness-merge-plan.md. "
            "Running one feature at a time."
        )

    # A long unattended run on a laptop needs the lid to stop mattering. Does
    # nothing when already wrapped, off macOS, or without caffeinate.
    if not args.no_caffeinate:
        reexec_under_caffeinate()

    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    machine = load_config()
    # Webhooks are how an unattended run reaches a human who is not watching.
    notifications.init(machine)
    db = SyncDatabase(machine.db_path)
    db.connect()

    orchestrator = make_orchestrator(
        config,
        db=db,
        baseline_ref=BASELINE_TAG,
        agent_name=config.agents.default_backend,
        shift_timeout=machine.task_timeout_seconds,
    )

    # One writer per repo. Two runs here would roll back each other's shifts,
    # and the gate's clean-tree check would catch that chaotically.
    lock = acquire_run_lock(config.features_path.parent / "state")
    if lock is None:
        out.print(
            "[failure]Another backporcher run is already working in this repo.[/failure] "
            "Stop it first, or delete its lock if you are certain it is gone:\n"
            f"    {config.features_path.parent / 'state' / 'run.pid'}"
        )
        db.close()
        sys.exit(1)

    try:
        orchestrator.preflight(
            skip_baseline_gate=args.skip_baseline_gate,
            allow_any_branch=args.allow_any_branch,
        )
    except PreflightError as e:
        out.print(f"[failure]Preflight failed.[/failure]\n{e}")
        db.close()
        sys.exit(1)
    except FeatureError as e:
        out.print(f"[failure]{e}[/failure]")
        db.close()
        sys.exit(1)

    try:
        summary = orchestrator.run(max_iterations=args.max_iterations, once=args.once)
    finally:
        db.close()
        lock.unlink(missing_ok=True)

    out.print()
    out.print(
        f"[accent]{summary.iterations} shift(s):[/accent] "
        f"[success]{summary.accepted} accepted[/success], "
        f"[failure]{summary.rejected} rejected[/failure], "
        f"[muted]{summary.no_ops} no-op[/muted]"
        + (f", {summary.evaluations} evaluation(s)" if summary.evaluations else "")
    )
    if summary.blocked:
        out.print(f"[failure]Blocked, needing a decision from you:[/failure] {', '.join(summary.blocked)}")
        out.print('[muted]Clarify the feature, then: backporcher unblock <ID> "<what you decided>"[/muted]')
    if summary.stop_reason:
        style = "success" if summary.completed else "accent"
        out.print(f"[{style}]{summary.stop_reason}[/{style}]")

    # A run that stopped without finishing is a non-zero exit, so a wrapper
    # script or a cron job can tell.
    sys.exit(0 if summary.completed else 1)


def cmd_reopen(args):
    """Put a feature back on the list. The evaluator's only power."""
    out = console()
    config = _resolve_config(args)
    reason = " ".join(args.reason) if isinstance(args.reason, list) else args.reason
    try:
        _store(config).reopen(args.feature_id, reason or "(no reason given)")
    except FeatureError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)
    out.print(f"Reopened [accent]{args.feature_id}[/accent]: {reason}")


def cmd_unblock(args):
    """Put a blocked feature back in the queue, with its attempts refunded."""
    out = console()
    config = _resolve_config(args)
    reason = " ".join(args.reason) if isinstance(args.reason, list) else args.reason
    try:
        _store(config).unblock(args.feature_id, reason or "unblocked")
    except FeatureError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)
    out.print(f"Unblocked [accent]{args.feature_id}[/accent] and refunded its attempts: {reason}")


def cmd_block(args):
    """Set a feature aside by hand."""
    out = console()
    config = _resolve_config(args)
    reason = " ".join(args.reason) if isinstance(args.reason, list) else args.reason
    try:
        _store(config).block(args.feature_id, reason or "(no reason given)")
    except FeatureError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)
    out.print(f"Blocked [accent]{args.feature_id}[/accent]: {reason}")
