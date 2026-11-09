"""Task mutations: approve, hold, release, reject, edit, requeue, escalate.

This is the layer the CLI drives. It used to live inside aiohttp request
handlers in `dashboard_actions.py`, which meant the only way to edit a task's
prompt or escalate its model was over HTTP — and the CLI had its own partial,
drifting copy of the hold logic. The rules about which statuses accept which
mutation belong here, in one place, with no knowledge of how they were asked
for.

Every function takes a `SyncDatabase` and a task id, raises `ActionError` when
the task is in no state to accept the change, and returns a one-line
description of what it did for the caller to print.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from datetime import datetime, timezone

from .constants import TIMEOUT_GH_COMMAND, TRUNCATE_PROMPT_EDIT
from .db_sync import SyncDatabase

log = logging.getLogger("backporcher.task_actions")

#: Statuses past which nothing can be held or changed.
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
#: A task with work in flight that can still be pulled back.
REJECTABLE_STATUSES = frozenset({"working", "pr_created", "reviewing", "reviewed", "ci_passed"})
#: `cancel` stops a task on its way through the pipeline; `reject` also covers a
#: task that has already produced a PR. The two overlap deliberately.
CANCELLABLE_STATUSES = frozenset({"queued", "working", "reviewing", "retrying"})
#: Editing a task's definition is only meaningful before it runs, or after it lost.
EDITABLE_STATUSES = frozenset({"queued", "failed"})
#: A finished task can be sent round again.
REQUEUEABLE_STATUSES = frozenset({"failed", "completed", "cancelled"})
#: Escalating the model affects the next run, so the task must have one coming.
ESCALATABLE_STATUSES = frozenset({"queued", "working"})

#: Fields cleared when a task is sent back to the queue. Naming them once keeps
#: `edit` and `requeue` from drifting apart, which they had.
_RUN_STATE_FIELDS: tuple[str, ...] = (
    "error_message",
    "started_at",
    "completed_at",
    "branch_name",
    "worktree_path",
    "pr_url",
    "pr_number",
    "review_summary",
)
#: Also cleared on a full re-queue, where the previous run is being discarded
#: wholesale rather than corrected.
_AGENT_STATE_FIELDS: tuple[str, ...] = (
    "exit_code",
    "agent_pid",
    "output_summary",
    "hold",
    "agent_started_at",
    "agent_finished_at",
)


class ActionError(Exception):
    """The task is not in a state that accepts this action."""


def _require_task(db: SyncDatabase, task_id: int) -> dict:
    task = db.get_task(task_id)
    if not task:
        raise ActionError(f"Task #{task_id} not found")
    return task


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _kill_agent(pid: int | None) -> None:
    """Signal an agent's process group, tolerating one that is already gone."""
    if not pid:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
        return
    except (ProcessLookupError, PermissionError):
        pass
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def _restore_issue_label(db: SyncDatabase, task: dict) -> int | None:
    """Put the `backporcher` label back so the issue can be picked up again.

    Returns the issue number if a label was restored, else None. Best-effort:
    a `gh` failure must not leave the caller's own mutation half-applied.
    """
    issue_num = task.get("github_issue_number")
    if not issue_num:
        return None
    repo = db.get_repo_by_name(task["repo_name"]) if task.get("repo_name") else None
    if not repo:
        return None

    from .github import repo_full_name_from_url  # noqa: PLC0415

    try:
        subprocess.run(
            [
                "gh",
                "issue",
                "edit",
                "--repo",
                repo_full_name_from_url(repo["github_url"]),
                str(issue_num),
                "--add-label",
                "backporcher",
                "--remove-label",
                "backporcher-in-progress",
            ],
            capture_output=True,
            timeout=TIMEOUT_GH_COMMAND,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("Could not restore label on issue #%s: %s", issue_num, e)
        return None
    return issue_num


def _validated_model(model: str, allowed: tuple[str, ...]) -> str:
    if model not in allowed:
        raise ActionError(f"Invalid model {model!r} (expected one of: {', '.join(allowed)})")
    return model


# MARK: - Holds


def approve(db: SyncDatabase, task_id: int) -> str:
    """Clear whatever hold is on a task, letting the relevant loop pick it up."""
    task = _require_task(db, task_id)
    hold = task.get("hold")
    if not hold:
        raise ActionError(f"Task #{task_id} has no hold to clear")

    db.clear_hold(task_id)
    db.add_log(task_id, f"Hold '{hold}' cleared")
    return {
        "merge_approval": f"Approved task #{task_id} for merge.",
        "dispatch_approval": f"Approved task #{task_id} for dispatch.",
    }.get(hold, f"Cleared hold '{hold}' on task #{task_id}.")


def hold(db: SyncDatabase, task_id: int) -> str:
    """Set a user hold, freezing the task where it stands."""
    task = _require_task(db, task_id)
    if task["status"] in TERMINAL_STATUSES:
        raise ActionError(f"Cannot hold task #{task_id} (status={task['status']})")
    if task.get("hold"):
        raise ActionError(f"Task #{task_id} already has hold: {task['hold']}")

    db.set_hold(task_id, "user_hold")
    db.add_log(task_id, "User hold set")
    return f"Held task #{task_id}. Use 'backporcher approve {task_id}' to release."


def release(db: SyncDatabase, task_id: int) -> str:
    """Release a *user* hold specifically, so a system hold is not cleared by accident."""
    task = _require_task(db, task_id)
    if task.get("hold") != "user_hold":
        raise ActionError(
            f"Task #{task_id} does not have a user hold (hold={task.get('hold')}). "
            f"Use 'backporcher approve {task_id}' to clear any hold type."
        )

    db.clear_hold(task_id)
    db.add_log(task_id, "User hold released")
    return f"Released user hold on task #{task_id}."


# MARK: - Pulling work back


def cancel(db: SyncDatabase, task_id: int) -> str:
    """Stop a task on its way through the pipeline and hand the issue back."""
    task = _require_task(db, task_id)
    if task["status"] not in CANCELLABLE_STATUSES:
        raise ActionError(f"Cannot cancel task #{task_id} (status={task['status']})")

    was_queued = task["status"] == "queued"
    pid = task.get("agent_pid")
    if not was_queued:
        _kill_agent(pid)

    db.update_task(task_id, status="cancelled", completed_at=_now())
    db.add_log(
        task_id, "Cancelled (was queued)" if was_queued else "Cancelled by user", level="info" if was_queued else "warn"
    )

    if was_queued:
        lines = [f"Cancelled queued task #{task_id}"]
    else:
        lines = [f"Cancelled running task #{task_id} (pid={pid})"]
    cascaded = db.handle_dependency_failure(task_id)
    if cascaded:
        lines.append(f"  Cascaded failure to {len(cascaded)} dependent task(s): {cascaded}")
    issue_num = _restore_issue_label(db, task)
    if issue_num:
        lines.append(f"  Restored 'backporcher' label on issue #{issue_num}")
    return "\n".join(lines)


def reject(db: SyncDatabase, task_id: int) -> str:
    """Abandon in-flight work: kill the agent, cancel, cascade, restore the label."""
    task = _require_task(db, task_id)
    if task["status"] not in REJECTABLE_STATUSES:
        raise ActionError(f"Cannot reject task #{task_id} in status={task['status']}")

    if task["status"] == "working":
        _kill_agent(task.get("agent_pid"))

    db.update_task(task_id, status="cancelled", completed_at=_now(), hold=None)
    db.add_log(task_id, "Rejected", level="warn")

    lines = [f"Rejected task #{task_id}."]
    cascaded = db.handle_dependency_failure(task_id)
    if cascaded:
        lines.append(f"  Cascaded failure to {len(cascaded)} dependent task(s): {cascaded}")
    issue_num = _restore_issue_label(db, task)
    if issue_num:
        lines.append(f"  Restored 'backporcher' label on issue #{issue_num}")
    return "\n".join(lines)


# MARK: - Changing a task's definition


def edit(
    db: SyncDatabase,
    task_id: int,
    *,
    prompt: str | None = None,
    model: str | None = None,
    agent: str | None = None,
    priority: int | None = None,
    allowed_models: tuple[str, ...] = ("sonnet", "opus", "haiku"),
) -> str:
    """Rewrite a queued, failed or held task's prompt/model/agent/priority.

    A failed task is reset to queued, since editing it only makes sense as a
    prelude to running it again.
    """
    task = _require_task(db, task_id)
    if task["status"] not in EDITABLE_STATUSES and not task.get("hold"):
        raise ActionError(f"Cannot edit task #{task_id} in status={task['status']} (must be queued, failed, or held)")

    updates: dict[str, object] = {}
    if prompt:
        updates["prompt"] = prompt[:TRUNCATE_PROMPT_EDIT]
    if model:
        updates["model"] = _validated_model(model, allowed_models)
    if agent:
        updates["agent"] = agent.lower()
    if priority is not None:
        updates["priority"] = int(priority)

    if not updates:
        raise ActionError("Nothing to change — pass at least one of --prompt/--model/--agent/--priority")

    described = ", ".join(f"{k}={str(v)[:60]!r}" for k, v in updates.items())

    if task["status"] == "failed":
        updates["status"] = "queued"
        updates.update({f: None for f in _RUN_STATE_FIELDS})

    db.update_task(task_id, **updates)
    db.add_log(task_id, f"Edited: {described}")
    requeued = " and re-queued" if task["status"] == "failed" else ""
    return f"Edited task #{task_id}{requeued}: {described}"


def requeue(
    db: SyncDatabase,
    task_id: int,
    *,
    prompt: str | None = None,
    model: str | None = None,
    agent: str | None = None,
    allowed_models: tuple[str, ...] = ("sonnet", "opus", "haiku"),
) -> str:
    """Send a finished task round again from a clean slate."""
    task = _require_task(db, task_id)
    if task["status"] not in REQUEUEABLE_STATUSES:
        raise ActionError(
            f"Cannot requeue task #{task_id} in status={task['status']} (must be failed, completed, or cancelled)"
        )

    updates: dict[str, object] = {"status": "queued"}
    updates.update({f: None for f in _RUN_STATE_FIELDS})
    updates.update({f: None for f in _AGENT_STATE_FIELDS})

    if prompt:
        updates["prompt"] = prompt[:TRUNCATE_PROMPT_EDIT]
    if model:
        updates["model"] = _validated_model(model, allowed_models)
    if agent:
        updates["agent"] = agent.lower()

    db.update_task(task_id, **updates)
    effective_model = updates.get("model", task["model"])
    effective_agent = updates.get("agent", task.get("agent", "claude"))
    db.add_log(task_id, f"Re-queued (agent={effective_agent}, model={effective_model})")
    return f"Re-queued task #{task_id} (agent={effective_agent}, model={effective_model})"


def escalate(
    db: SyncDatabase,
    task_id: int,
    target_model: str = "opus",
    allowed_models: tuple[str, ...] = ("sonnet", "opus", "haiku"),
) -> str:
    """Move a task to a stronger model. For a working task this affects the next run."""
    task = _require_task(db, task_id)
    if task["status"] not in ESCALATABLE_STATUSES:
        raise ActionError(f"Cannot escalate task #{task_id} in status={task['status']} (must be queued or working)")

    _validated_model(target_model, allowed_models)
    if task["model"] == target_model:
        raise ActionError(f"Task #{task_id} already uses {target_model}")

    old_model = task["model"]
    db.update_task(task_id, model=target_model)
    db.add_log(task_id, f"Model escalated: {old_model} -> {target_model}")
    note = " (applies to the next run; the current one is not interrupted)" if task["status"] == "working" else ""
    return f"Escalated task #{task_id}: {old_model} -> {target_model}{note}"
