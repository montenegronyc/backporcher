"""Rendering tasks as terminal tables.

Replaces the aiohttp dashboard's SSE-fed HTML. The badge vocabulary is the one
`backporcher fleet` already used and the README documents, so a muscle-memory
read of the output still works; only the painting is new.
"""

from __future__ import annotations

from rich.console import Console
from rich.table import Table

from .cli_theme import CONSOLE_THEME, style_for_status

#: Four-character badges, padded so columns line up without a fixed-width hack.
#: Holds take precedence over the underlying status, because "waiting for you"
#: is the more useful fact.
STATUS_BADGES: dict[str, str] = {
    "queued": "WAIT",
    "working": " RUN",
    "pr_created": "  PR",
    "reviewing": " REV",
    "reviewed": "RVWD",
    "ci_passed": "  OK",
    "retrying": " RTY",
    "completed": "DONE",
    "failed": "FAIL",
    "cancelled": " CXL",
}
HOLD_BADGES: dict[str, str] = {
    "merge_approval": "APRV",
    "dispatch_approval": "GATE",
    "user_hold": "HOLD",
    "conflict_hold": "CNFL",
    "circuit_breaker": "TRIP",
}

#: Statuses that mean work is still moving. Used to split the active table from
#: the recent one.
ACTIVE_STATUSES = frozenset({"queued", "working", "pr_created", "reviewing", "reviewed", "retrying", "ci_passed"})

#: Status → the word shown in the one-line fleet summary.
SUMMARY_LABELS: tuple[tuple[str, str], ...] = (
    ("working", "running"),
    ("queued", "queued"),
    ("pr_created", "awaiting review"),
    ("reviewing", "reviewing"),
    ("reviewed", "awaiting CI"),
    ("retrying", "retrying"),
    ("ci_passed", "CI passed"),
)

#: The default priority, which is noise rather than information when shown.
DEFAULT_PRIORITY = 100
#: The task summary is the column people actually read, so it takes whatever
#: width is left once the fixed columns have had their share. Showing the full
#: PR URL here instead collapsed it to nothing: the URL is `no_wrap` and 43
#: characters, and it won. `status <id>` is where the whole link belongs.
SUMMARY_MIN_WIDTH = 24
#: Enough for the longest repo name in play without truncating to "shipul…".
REPO_MAX_WIDTH = 18


def console() -> Console:
    """A console carrying the project's style tokens."""
    return Console(theme=CONSOLE_THEME)


def badge(status: str, hold: str | None = None) -> str:
    if hold:
        return HOLD_BADGES.get(hold, hold[:4].upper())
    return STATUS_BADGES.get(status, status[:4].upper())


def badge_markup(task: dict) -> str:
    """The badge, painted with its semantic style."""
    hold = task.get("hold")
    style = style_for_status(task["status"], hold)
    return f"[{style}]{badge(task['status'], hold)}[/{style}]"


def _annotations(task: dict) -> str:
    """The small facts that only matter when they are true."""
    parts = []
    if task.get("github_issue_number"):
        parts.append(f"#{task['github_issue_number']}")
    priority = task.get("priority")
    if priority is not None and priority != DEFAULT_PRIORITY:
        parts.append(f"P{priority}")
    if task.get("depends_on_task_id"):
        parts.append(f"after #{task['depends_on_task_id']}")
    if task.get("retry_count", 0):
        parts.append(f"retry {task['retry_count']}")
    return " ".join(parts)


def pr_ref(task: dict) -> str:
    """The PR as `#88`, falling back to parsing the URL when the number is unset.

    `pr_number` is backfilled by the coordinator and can lag behind `pr_url`.
    """
    number = task.get("pr_number")
    if not number:
        url = task.get("pr_url") or ""
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        number = tail if tail.isdigit() else None
    return f"#{number}" if number else ""


def task_table(tasks: list[dict], title: str | None = None) -> Table:
    """One row per task: id, badge, repo, annotations, prompt, PR ref."""
    table = Table(
        title=title,
        title_style="accent",
        title_justify="left",
        header_style="token.header",
        border_style="token.border",
        pad_edge=False,
    )
    table.add_column("ID", justify="right", style="token.id", no_wrap=True)
    table.add_column("", width=4, no_wrap=True)  # badge, already painted
    table.add_column("Repo", style="token.repo", no_wrap=True, max_width=REPO_MAX_WIDTH)
    table.add_column("Notes", style="token.label", no_wrap=True)
    table.add_column("Task", style="token.summary", ratio=1, min_width=SUMMARY_MIN_WIDTH)
    table.add_column("PR", style="token.link", no_wrap=True, justify="right")

    for task in tasks:
        table.add_row(
            str(task["id"]),
            badge_markup(task),
            str(task.get("repo_name") or ""),
            _annotations(task),
            task.get("prompt") or "",
            pr_ref(task),
        )
    return table


def fleet_summary(tasks: list[dict], paused: bool) -> str:
    """The one-line headline: what the fleet is doing right now."""
    counts: dict[str, int] = {}
    held = 0
    for task in tasks:
        counts[task["status"]] = counts.get(task["status"], 0) + 1
        if task.get("hold"):
            held += 1

    parts = []
    if paused:
        parts.append("[failure]PAUSED[/failure]")
    parts += [f"{counts[status]} {label}" for status, label in SUMMARY_LABELS if counts.get(status)]
    if held:
        parts.append(f"{held} awaiting approval")

    if not parts:
        return "[muted]Fleet: idle[/muted]"
    return "[accent]Fleet:[/accent] " + ", ".join(parts)


def detail_table(task: dict) -> Table:
    """A task's full record as a two-column label/value grid.

    Only fields that carry information are shown — an empty `Hold:` row teaches
    the reader nothing and pushes the useful rows off the screen.
    """
    table = Table(
        show_header=False,
        box=None,
        border_style="token.border",
        pad_edge=False,
    )
    table.add_column("Field", style="token.label", no_wrap=True)
    table.add_column("Value", style="token.value", overflow="fold")

    rows: tuple[tuple[str, object], ...] = (
        ("Repo", task.get("repo_name")),
        ("Agent", task.get("agent")),
        ("Model", task.get("model_used") or task.get("model")),
        ("Issue", f"#{task['github_issue_number']}" if task.get("github_issue_number") else None),
        ("Priority", task.get("priority") if task.get("priority") != DEFAULT_PRIORITY else None),
        ("Depends on", f"#{task['depends_on_task_id']}" if task.get("depends_on_task_id") else None),
        ("Hold", task.get("hold")),
        ("Branch", task.get("branch_name")),
        ("PR", task.get("pr_url")),
        ("Retries", task.get("retry_count") or None),
        ("Started", task.get("started_at")),
        ("Finished", task.get("completed_at")),
        ("Prompt", task.get("prompt")),
        ("Review", task.get("review_summary")),
        ("Error", task.get("error_message")),
    )
    for label, value in rows:
        if value in (None, "", 0):
            continue
        table.add_row(label, str(value))
    return table


def log_table(entries: list[dict]) -> Table:
    """Log lines oldest-first, with the date stripped off the timestamp."""
    table = Table(
        show_header=False,
        box=None,
        border_style="token.border",
        pad_edge=False,
    )
    table.add_column("Time", style="token.label", no_wrap=True)
    table.add_column("Level", no_wrap=True)
    table.add_column("Message", style="token.value", overflow="fold")

    level_styles = {"error": "failure", "warn": "accent", "info": "muted"}
    for entry in entries:
        raw = entry["created_at"]
        stamp = raw.split("T")[-1].split(".")[0] if "T" in raw else raw[-8:]
        level = entry["level"].lower()
        style = level_styles.get(level, "muted")
        table.add_row(stamp, f"[{style}]{level.upper()[:5]}[/{style}]", entry["message"])
    return table


#: Shift verdicts, styled like task statuses so one vocabulary covers both.
VERDICT_BADGES: dict[str, str] = {
    "accepted": "PASS",
    "rejected": "RJCT",
    "no-op": "NOOP",
    "blocked": "BLOK",
}
VERDICT_STYLES: dict[str, str] = {
    "accepted": "success",
    "rejected": "failure",
    "no-op": "muted",
    "blocked": "accent",
}


def format_duration(seconds: float | None) -> str:
    """A duration a human reads at a glance: 42s, 7m12s, 1h03m."""
    if not seconds or seconds < 0:
        return ""
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def shift_table(shifts: list[dict], title: str | None = None) -> Table:
    """One row per shift: feature, verdict, model, duration, why.

    This is the view a harness run is read through — `plan --show` says where
    the feature list stands, and this says what it cost to get there.
    """
    table = Table(
        title=title,
        title_style="accent",
        title_justify="left",
        header_style="token.header",
        border_style="token.border",
        pad_edge=False,
    )
    table.add_column("#", justify="right", style="token.id", no_wrap=True)
    table.add_column("Feature", style="token.repo", no_wrap=True)
    table.add_column("", width=4, no_wrap=True)
    table.add_column("Model", style="token.label", no_wrap=True)
    table.add_column("Try", justify="right", style="token.label", no_wrap=True)
    table.add_column("Took", justify="right", style="token.label", no_wrap=True)
    table.add_column("Note", style="token.summary", ratio=1, min_width=SUMMARY_MIN_WIDTH)

    for shift in shifts:
        verdict = (shift.get("verdict") or "").lower()
        style = VERDICT_STYLES.get(verdict, "text")
        badge_text = VERDICT_BADGES.get(verdict, verdict[:4].upper())
        reason = (shift.get("reason") or "").strip()
        note = reason.splitlines()[0] if reason else (shift.get("feature_title") or "")
        table.add_row(
            str(shift.get("iteration") or ""),
            str(shift.get("feature_id") or ""),
            f"[{style}]{badge_text}[/{style}]",
            str(shift.get("model") or ""),
            str(shift.get("attempt") or ""),
            format_duration(shift.get("duration_seconds")),
            note,
        )
    return table
