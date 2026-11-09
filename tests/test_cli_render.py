"""Tests for the terminal rendering layer.

The point of these is not that rich draws boxes. It is that the information
hierarchy survives: the task summary is never squeezed out, a hold is reported
in preference to the status underneath it, and an empty field does not take a
row. The first version of `task_table` put the full PR URL in a `no_wrap`
column and the Task column collapsed to zero width — that is the regression
`test_task_summary_survives_a_narrow_terminal` exists for.
"""

import pytest
from rich.console import Console

from src.cli_render import (
    badge,
    detail_table,
    fleet_summary,
    format_duration,
    log_table,
    pr_ref,
    shift_table,
    task_table,
)
from src.cli_theme import CONSOLE_THEME, style_for_status


def render(renderable, width=100) -> str:
    console = Console(theme=CONSOLE_THEME, width=width, no_color=True, highlight=False)
    with console.capture() as capture:
        console.print(renderable)
    return capture.get()


def make_task(**fields) -> dict:
    task = {
        "id": 1,
        "status": "queued",
        "prompt": "do the thing",
        "repo_name": "demo",
        "model": "sonnet",
    }
    task.update(fields)
    return task


# MARK: - Badges


def test_badges_are_four_characters_so_columns_align():
    for status in ("queued", "working", "pr_created", "completed", "failed"):
        assert len(badge(status)) == 4


def test_a_hold_is_shown_in_preference_to_the_status():
    """ "Waiting for you" is the more useful fact than "CI passed"."""
    assert badge("ci_passed", hold="merge_approval") == "APRV"
    assert style_for_status("ci_passed", hold="merge_approval") == "accent"


def test_an_unknown_status_still_renders_something():
    assert badge("something_new") == "SOME"


# MARK: - PR references


def test_pr_ref_prefers_the_stored_number():
    assert pr_ref(make_task(pr_number=88, pr_url="https://example.com/pull/99")) == "#88"


def test_pr_ref_falls_back_to_parsing_the_url():
    """`pr_number` is backfilled by the coordinator and can lag behind the URL."""
    assert pr_ref(make_task(pr_url="https://github.com/example/demo/pull/88")) == "#88"


def test_pr_ref_is_empty_when_there_is_no_pr():
    assert pr_ref(make_task()) == ""


def test_pr_ref_ignores_a_url_with_no_number():
    assert pr_ref(make_task(pr_url="https://github.com/example/demo/pulls")) == ""


# MARK: - The task table


def test_task_summary_survives_a_narrow_terminal():
    """Regression: the PR column used to hold a 43-character no-wrap URL and win."""
    tasks = [
        make_task(
            id=2,
            status="pr_created",
            prompt="Fix timezone drift in the daily spend rollup",
            pr_url="https://github.com/example/demo/pull/88",
        )
    ]

    output = render(task_table(tasks), width=80)

    assert "Fix timezone drift" in output
    assert "#88" in output
    # The full URL would have cost the summary its column.
    assert "https://" not in output


def test_task_table_shows_the_annotations_that_are_true():
    tasks = [make_task(github_issue_number=41, retry_count=2, priority=3, depends_on_task_id=7)]

    output = render(task_table(tasks))

    assert "#41" in output
    assert "retry 2" in output
    assert "P3" in output
    assert "after #7" in output


def test_task_table_omits_the_default_priority():
    """Priority 100 is every task's default, so showing it teaches nothing."""
    output = render(task_table([make_task(priority=100)]))
    assert "P100" not in output


# MARK: - The fleet summary


def test_fleet_summary_counts_each_state():
    tasks = [
        make_task(id=1, status="working"),
        make_task(id=2, status="working"),
        make_task(id=3, status="queued"),
    ]

    summary = fleet_summary(tasks, paused=False)

    assert "2 running" in summary
    assert "1 queued" in summary


def test_fleet_summary_reports_tasks_awaiting_a_human():
    summary = fleet_summary([make_task(status="ci_passed", hold="merge_approval")], paused=False)
    assert "1 awaiting approval" in summary


def test_fleet_summary_leads_with_the_pause():
    summary = fleet_summary([make_task(status="queued")], paused=True)
    assert summary.index("PAUSED") < summary.index("queued")


def test_fleet_summary_of_nothing_says_idle():
    assert "idle" in fleet_summary([], paused=False)


# MARK: - The detail view


def test_detail_table_omits_fields_with_nothing_in_them():
    """An empty `Hold:` row pushes the useful rows off the screen."""
    output = render(detail_table(make_task()))

    assert "demo" in output
    assert "Hold" not in output
    assert "Error" not in output


def test_detail_table_shows_the_full_pr_url():
    """The table shows `#88`; this is where the whole link belongs."""
    url = "https://github.com/example/demo/pull/88"
    output = render(detail_table(make_task(pr_url=url)), width=120)
    assert url in output


def test_detail_table_prefers_the_model_actually_used():
    output = render(detail_table(make_task(model="sonnet", model_used="gemini/auto")))
    assert "gemini/auto" in output


@pytest.mark.parametrize("field", ["error_message", "review_summary"])
def test_detail_table_surfaces_failure_context(field):
    output = render(detail_table(make_task(**{field: "something to read"})), width=120)
    assert "something to read" in output


# MARK: - Logs


def test_log_table_strips_the_date_from_the_timestamp():
    entries = [{"created_at": "2026-11-09T10:02:11.123Z", "level": "info", "message": "started"}]

    output = render(log_table(entries))

    assert "10:02:11" in output
    assert "2026-11-09" not in output


def test_log_table_marks_the_level():
    entries = [{"created_at": "2026-11-09T10:02:11Z", "level": "error", "message": "it broke"}]
    assert "ERROR" in render(log_table(entries))


# MARK: - Shift history


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (None, ""),
        (0, ""),
        (-1, ""),
        (18, "18s"),
        (59, "59s"),
        (60, "1m00s"),
        (612.8, "10m12s"),
        (3600, "1h00m"),
        (5404, "1h30m"),
    ],
)
def test_durations_read_at_a_glance(seconds, expected):
    assert format_duration(seconds) == expected


def make_shift(**fields) -> dict:
    shift = {
        "iteration": 1,
        "feature_id": "ENC-001",
        "feature_title": "23.976 to 25 preserves duration",
        "attempt": 1,
        "model": "sonnet",
        "verdict": "accepted",
        "reason": "",
        "duration_seconds": 612.8,
    }
    shift.update(fields)
    return shift


def test_shift_table_shows_what_a_feature_cost():
    output = render(shift_table([make_shift()]), width=110)

    assert "ENC-001" in output
    assert "PASS" in output
    assert "sonnet" in output
    assert "10m12s" in output


@pytest.mark.parametrize(
    "verdict,badge",
    [("accepted", "PASS"), ("rejected", "RJCT"), ("no-op", "NOOP"), ("blocked", "BLOK")],
)
def test_every_verdict_has_a_badge(verdict, badge):
    assert badge in render(shift_table([make_shift(verdict=verdict)]))


def test_an_unknown_verdict_still_renders():
    assert "WEIR" in render(shift_table([make_shift(verdict="weird")]))


def test_a_rejected_shift_shows_the_first_line_of_the_reason():
    """The reason can be a whole test suite's output; a row gets one line."""
    shift = make_shift(
        verdict="rejected",
        reason="integrity: protected path modified: CLAUDE.md\nand a great deal more detail\nand more",
    )

    output = render(shift_table([shift]), width=110)

    assert "protected path modified" in output
    assert "a great deal more detail" not in output


def test_an_accepted_shift_shows_the_feature_title_instead():
    output = render(shift_table([make_shift(verdict="accepted", reason="")]), width=110)
    assert "23.976 to 25" in output
