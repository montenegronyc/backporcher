"""CLI control commands: thin wrappers over src/task_actions.py.

Each command's job is to parse arguments, hand them to the action, and print the
result. The rules about which statuses accept which mutation live in
task_actions, not here — they were duplicated once and drifted.
"""

from __future__ import annotations

import sys

from .config import load_config
from .db_sync import SyncDatabase
from .task_actions import ActionError, approve, edit, escalate, hold, release, requeue


def _get_db() -> SyncDatabase:
    config = load_config()
    db = SyncDatabase(config.db_path)
    db.connect()
    return db


def _run(action, *args, **kwargs) -> None:
    """Apply an action and print its line, exiting 1 on a refusal."""
    db = _get_db()
    try:
        print(action(db, *args, **kwargs))
    except ActionError as e:
        print(e)
        sys.exit(1)
    finally:
        db.close()


def cmd_approve(args):
    _run(approve, int(args.task_id))


def cmd_hold(args):
    _run(hold, int(args.task_id))


def cmd_release(args):
    _run(release, int(args.task_id))


def cmd_reject(args):
    from .task_actions import reject  # noqa: PLC0415

    _run(reject, int(args.task_id))


def cmd_edit(args):
    config = load_config()
    _run(
        edit,
        int(args.task_id),
        prompt=args.prompt,
        model=args.model,
        agent=args.agent,
        priority=args.priority,
        allowed_models=config.allowed_models,
    )


def cmd_requeue(args):
    config = load_config()
    _run(
        requeue,
        int(args.task_id),
        prompt=args.prompt,
        model=args.model,
        agent=args.agent,
        allowed_models=config.allowed_models,
    )


def cmd_escalate(args):
    config = load_config()
    _run(escalate, int(args.task_id), args.model, allowed_models=config.allowed_models)


def cmd_pause(args):
    db = _get_db()
    db.set_queue_paused(True)
    active = db.count_active()
    queued = db.count_queued()
    print(f"Queue paused. {active} task(s) still in-flight (will finish). {queued} queued task(s) on hold.")
    db.close()


def cmd_resume(args):
    db = _get_db()
    db.set_queue_paused(False)
    queued = db.count_queued()
    print(f"Queue resumed. {queued} queued task(s) now eligible for dispatch.")
    db.close()
