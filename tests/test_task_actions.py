"""Tests for the task mutation layer.

These assert the *rules* — which statuses accept which mutation — because that
is what was duplicated between the CLI and the dashboard's HTTP handlers and
drifted. Behaviour, not implementation: each test says what a user asked for
and what the task looks like afterwards.
"""

from unittest.mock import patch

import pytest

from src.db_sync import SyncDatabase
from src.task_actions import (
    ActionError,
    approve,
    cancel,
    edit,
    escalate,
    hold,
    reject,
    release,
    requeue,
)


@pytest.fixture
def db(tmp_path):
    database = SyncDatabase(tmp_path / "tasks.db")
    database.connect()
    database.add_repo("demo", "https://github.com/example/demo", str(tmp_path / "demo"), "main")
    yield database
    database.close()


def make_task(db, status="queued", prompt="do the thing", model="sonnet", **fields):
    task_id = db.create_task(1, prompt, model=model)
    if status != "queued" or fields:
        db.update_task(task_id, status=status, **fields)
    return task_id


# MARK: - Holds


def test_approve_clears_a_merge_hold(db):
    task_id = make_task(db, status="ci_passed", hold="merge_approval")

    message = approve(db, task_id)

    assert db.get_task(task_id)["hold"] is None
    assert "merge" in message


def test_approve_without_a_hold_is_refused(db):
    task_id = make_task(db)
    with pytest.raises(ActionError, match="no hold"):
        approve(db, task_id)


def test_hold_freezes_a_queued_task(db):
    task_id = make_task(db)

    hold(db, task_id)

    assert db.get_task(task_id)["hold"] == "user_hold"


def test_hold_on_a_finished_task_is_refused(db):
    task_id = make_task(db, status="completed")
    with pytest.raises(ActionError, match="Cannot hold"):
        hold(db, task_id)


def test_hold_twice_is_refused(db):
    task_id = make_task(db, hold="user_hold")
    with pytest.raises(ActionError, match="already has hold"):
        hold(db, task_id)


def test_release_only_clears_a_user_hold(db):
    """A system hold must not be cleared by the command meant for user holds."""
    task_id = make_task(db, status="ci_passed", hold="merge_approval")

    with pytest.raises(ActionError, match="does not have a user hold"):
        release(db, task_id)

    assert db.get_task(task_id)["hold"] == "merge_approval"


def test_unknown_task_is_refused(db):
    with pytest.raises(ActionError, match="not found"):
        approve(db, 4242)


# MARK: - Pulling work back


def test_cancel_marks_a_queued_task_cancelled(db):
    task_id = make_task(db)

    cancel(db, task_id)

    task = db.get_task(task_id)
    assert task["status"] == "cancelled"
    assert task["completed_at"]


def test_cancel_kills_the_agent_of_a_running_task(db):
    task_id = make_task(db, status="working", agent_pid=424242)

    with patch("src.task_actions._kill_agent") as kill:
        cancel(db, task_id)

    kill.assert_called_once_with(424242)
    assert db.get_task(task_id)["status"] == "cancelled"


def test_cancel_cascades_to_dependents(db):
    blocker = make_task(db)
    dependent = make_task(db)
    db.update_task(dependent, depends_on_task_id=blocker)

    message = cancel(db, blocker)

    assert db.get_task(dependent)["status"] == "failed"
    assert "Cascaded" in message


def test_cancel_of_a_finished_task_is_refused(db):
    task_id = make_task(db, status="completed")
    with pytest.raises(ActionError, match="Cannot cancel"):
        cancel(db, task_id)


def test_reject_covers_a_task_that_already_has_a_pr(db):
    """The status `cancel` will not touch, which is why `reject` exists."""
    task_id = make_task(db, status="pr_created")

    with pytest.raises(ActionError):
        cancel(db, task_id)

    reject(db, task_id)
    assert db.get_task(task_id)["status"] == "cancelled"


# MARK: - Changing a task's definition


def test_edit_rewrites_the_prompt(db):
    task_id = make_task(db)

    edit(db, task_id, prompt="do a different thing")

    assert db.get_task(task_id)["prompt"] == "do a different thing"


def test_edit_requeues_a_failed_task_and_clears_its_run_state(db):
    task_id = make_task(
        db,
        status="failed",
        error_message="exit 1",
        pr_url="https://github.com/example/demo/pull/3",
        branch_name="backporcher/1-thing",
    )

    message = edit(db, task_id, model="opus")

    task = db.get_task(task_id)
    assert task["status"] == "queued"
    assert task["model"] == "opus"
    assert task["error_message"] is None
    assert task["pr_url"] is None
    assert task["branch_name"] is None
    assert "re-queued" in message


def test_edit_with_nothing_to_change_is_refused(db):
    task_id = make_task(db)
    with pytest.raises(ActionError, match="Nothing to change"):
        edit(db, task_id)


def test_edit_rejects_an_unknown_model(db):
    task_id = make_task(db)
    with pytest.raises(ActionError, match="Invalid model"):
        edit(db, task_id, model="gpt-9")


def test_edit_of_a_running_task_is_refused(db):
    task_id = make_task(db, status="working")
    with pytest.raises(ActionError, match="Cannot edit"):
        edit(db, task_id, prompt="too late")


def test_edit_of_a_held_task_is_allowed_whatever_its_status(db):
    """A hold is the signal that a human is about to intervene."""
    task_id = make_task(db, status="ci_passed", hold="merge_approval")

    edit(db, task_id, prompt="adjusted while held")

    assert db.get_task(task_id)["prompt"] == "adjusted while held"


def test_requeue_clears_agent_state_as_well_as_run_state(db):
    task_id = make_task(
        db,
        status="failed",
        exit_code=1,
        agent_pid=999,
        output_summary="it went badly",
        hold="user_hold",
        error_message="exit 1",
    )

    requeue(db, task_id)

    task = db.get_task(task_id)
    assert task["status"] == "queued"
    assert task["exit_code"] is None
    assert task["agent_pid"] is None
    assert task["output_summary"] is None
    assert task["hold"] is None
    assert task["error_message"] is None


def test_requeue_of_a_queued_task_is_refused(db):
    task_id = make_task(db)
    with pytest.raises(ActionError, match="Cannot requeue"):
        requeue(db, task_id)


def test_escalate_moves_the_model_up(db):
    task_id = make_task(db, model="sonnet")

    escalate(db, task_id, "opus")

    assert db.get_task(task_id)["model"] == "opus"


def test_escalate_of_a_working_task_says_it_applies_next_run(db):
    task_id = make_task(db, status="working", model="sonnet")

    message = escalate(db, task_id, "opus")

    assert "next run" in message


def test_escalate_to_the_current_model_is_refused(db):
    task_id = make_task(db, model="opus")
    with pytest.raises(ActionError, match="already uses opus"):
        escalate(db, task_id, "opus")


def test_escalate_of_a_finished_task_is_refused(db):
    task_id = make_task(db, status="completed")
    with pytest.raises(ActionError, match="Cannot escalate"):
        escalate(db, task_id, "opus")
