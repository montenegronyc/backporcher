"""CLI task commands: fleet, status, cancel, cleanup."""

from __future__ import annotations

import sys

from .cli_render import (
    ACTIVE_STATUSES,
    console,
    detail_table,
    fleet_summary,
    log_table,
    shift_table,
    task_table,
)
from .cli_repo import cleanup_single_task
from .config import load_config
from .db_sync import SyncDatabase
from .task_actions import ActionError, cancel

#: How many rows each view pulls. Tuned for a screenful, not for completeness —
#: `status <id>` is the way to look at one thing closely.
FLEET_LIMIT = 50
RECENT_LIMIT = 10
STATUS_LIMIT = 20
LOG_LIMIT = 20
#: Terminal statuses whose worktrees and branches `cleanup` sweeps.
CLEANABLE_STATUSES = ("reviewed", "ci_passed", "completed", "failed", "cancelled")
CLEANUP_SCAN_LIMIT = 500

NO_TASKS_HINT = (
    "[muted]Nothing has run yet. Create a feature list with `backporcher plan`, then `backporcher run`.[/muted]"
)


def _get_db() -> SyncDatabase:
    config = load_config()
    db = SyncDatabase(config.db_path)
    db.connect()
    return db


def cmd_fleet(args):
    """Everything in flight, plus what finished recently."""
    out = console()
    db = _get_db()
    try:
        tasks = db.list_tasks(limit=FLEET_LIMIT)
        if not tasks:
            out.print(NO_TASKS_HINT)
            return

        out.print(fleet_summary(tasks, paused=db.is_queue_paused()))
        out.print()

        active = [t for t in tasks if t["status"] in ACTIVE_STATUSES]
        if active:
            out.print(task_table(active, title="Active"))
            out.print()

        recent = [t for t in tasks if t["status"] not in ACTIVE_STATUSES][:RECENT_LIMIT]
        if recent:
            out.print(task_table(recent, title="Recent"))
    finally:
        db.close()


def cmd_status(args):
    """A table of recent tasks, or one task in full with its log."""
    out = console()
    db = _get_db()
    try:
        if args.task_id:
            task = db.get_task(int(args.task_id))
            if not task:
                out.print(f"[failure]Task #{args.task_id} not found[/failure]")
                sys.exit(1)

            from .cli_render import badge_markup  # noqa: PLC0415

            out.print(f"[accent]Task #{task['id']}[/accent]  {badge_markup(task)} [muted]{task['status']}[/muted]")
            out.print(detail_table(task))

            logs = db.get_logs(task["id"], limit=LOG_LIMIT)
            if logs:
                out.print()
                out.print(f"[accent]Last {len(logs)} log entries[/accent]")
                out.print(log_table(logs))
            return

        # A harness run's shifts come first: that is the pipeline now, and the
        # tasks table only has rows if the retired issue daemon put them there.
        shifts = db.list_shifts(limit=STATUS_LIMIT)
        if shifts:
            out.print(shift_table(shifts, title="Recent shifts"))

        tasks = db.list_tasks(limit=STATUS_LIMIT)
        if tasks:
            if shifts:
                out.print()
            out.print(f"[accent]Tasks:[/accent] {db.count_active()} active, {db.count_queued()} queued")
            out.print(task_table(tasks))

        if not shifts and not tasks:
            out.print(NO_TASKS_HINT)
            return

        out.print()
        out.print("[muted]`backporcher plan --show` shows where the feature list stands.[/muted]")
    finally:
        db.close()


def cmd_cancel(args):
    out = console()
    db = _get_db()
    try:
        out.print(cancel(db, int(args.task_id)))
    except ActionError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)
    finally:
        db.close()


def cmd_cleanup(args):
    out = console()
    db = _get_db()
    try:
        if args.task_id:
            task = db.get_task(int(args.task_id))
            if not task:
                out.print(f"[failure]Task #{args.task_id} not found[/failure]")
                sys.exit(1)

            worktree_removed, branch_deleted = cleanup_single_task(task, db)
            removed = [
                name for name, done in (("worktree", worktree_removed), ("remote branch", branch_deleted)) if done
            ]
            if removed:
                out.print(f"Cleaned task #{task['id']}: removed {', '.join(removed)}")
            else:
                out.print(f"[muted]Nothing to clean for task #{task['id']}[/muted]")
            return

        worktrees = branches = 0
        for status in CLEANABLE_STATUSES:
            for task in db.list_tasks(status=status, limit=CLEANUP_SCAN_LIMIT):
                if not task.get("worktree_path") and not task.get("branch_name"):
                    continue
                worktree_removed, branch_deleted = cleanup_single_task(task, db)
                worktrees += bool(worktree_removed)
                branches += bool(branch_deleted)
        out.print(f"Cleaned up {worktrees} worktrees, {branches} remote branches")
    finally:
        db.close()
