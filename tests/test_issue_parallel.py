"""Many issues at once (build step 2): real overlap, limits that hold, back-off.

Uses test_issue_run.py's world: a bare origin, the user's clone and a fake gh.
Here the scripted agent also records when it starts and stops, so overlap is
measured from what actually ran, not inferred from the code.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from src.issue_github import Issue
from src.issue_limits import FIRST_BACKOFF_SECONDS, AgentLimiter, GateSlots
from src.issue_run import IssueRunner, Outcome
from src.issue_scheduler import IssueScheduler
from src.project_config import load_project_config
from tests.fake_reviewer import always_approve
from tests.test_issue_run import gh_calls, git, remote_branches, world  # noqa: F401 — world is a fixture

#: Each issue N adds its own module, so the branches are independent.
TIMED_AGENT = """
import os, subprocess, sys, time

scenario, number, timings = sys.argv[1], sys.argv[2], sys.argv[3]


def mark(what):
    with open(timings, "a") as handle:
        handle.write(f"{number} {what} {time.monotonic()}\\n")


def write(path, body):
    with open(path, "w") as handle:
        handle.write(body)


mark("start")
if scenario == "implement-together":
    # Hold until four agents have started, so overlap does not depend on how
    # busy the machine is. Run one at a time, they give up and never overlap.
    deadline = time.monotonic() + 30
    while open(timings).read().count(" start ") < 4 and time.monotonic() < deadline:
        time.sleep(0.05)
    scenario = "implement"
elif scenario == "implement":
    time.sleep(1.0)
if scenario == "implement":
    write(f"src/mod_{number}.py", f"def value():\\n    return {number}\\n")
    write(
        f"tests/test_mod_{number}.py",
        f"from src.mod_{number} import value\\n\\n\\ndef test_value():\\n    assert value() == {number}\\n",
    )
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", f"Add mod_{number}\\n\\nRefs #{number}"], check=True)
    mark("end")
elif scenario == "rate-limited":
    mark("end")
    print("API Error: 429 {\\"type\\":\\"error\\",\\"error\\":{\\"type\\":\\"rate_limit_error\\"}}")
    sys.exit(1)
elif scenario == "signed-out":
    time.sleep(0.3)
    mark("end")
    print("Failed to authenticate: OAuth session expired and could not be refreshed")
    sys.exit(1)
"""


def make_issue(number: int) -> Issue:
    return Issue(number, f"Add module {number}", f"Add src/mod_{number}.py", f"https://x/{number}", "OPEN")


@pytest.fixture
def timed(world, tmp_path):  # noqa: F811
    agent = tmp_path / "timed_agent.py"
    agent.write_text(textwrap.dedent(TIMED_AGENT))
    return {**world, "timed": agent, "timings": tmp_path / "timings.txt"}


def scheduler_for(timed, scenarios: dict[int, list[str]], **issue_settings) -> IssueScheduler:
    """A scheduler whose agent plays *scenarios[issue]*, one per shift of that issue."""
    config = load_project_config(timed["clone"])
    if issue_settings:
        config = dataclasses.replace(config, issues=dataclasses.replace(config.issues, **issue_settings))
    lock = threading.Lock()
    remaining = {number: list(plays) for number, plays in scenarios.items()}

    def build_command(prompt, model, settings_path):
        number = int(prompt.split("## The issue\n\n#", 1)[1].split(":", 1)[0])
        with lock:
            scenario = remaining[number].pop(0)
        return [sys.executable, str(timed["timed"]), scenario, str(number), str(timed["timings"])]

    def factory(config, **kwargs):
        return IssueRunner(config, build_command=build_command, build_review_command=always_approve, **kwargs)

    return IssueScheduler(config, fetch=make_issue, runner_factory=factory)


def peak_overlap(timings: Path) -> int:
    events = []
    for line in timings.read_text().splitlines():
        _, what, when = line.split()
        events.append((float(when), 1 if what == "start" else -1))
    running = peak = 0
    for _, change in sorted(events, key=lambda event: (event[0], event[1])):
        running += change
        peak = max(peak, running)
    return peak


# MARK: - Real parallelism


def test_five_independent_issues_run_at_once_and_each_gets_its_own_pr(timed):
    numbers = [11, 12, 13, 14, 15]
    scheduler = scheduler_for(timed, {n: ["implement-together"] for n in numbers})

    results = scheduler.run(numbers)

    assert [r.outcome for r in results] == [Outcome.PR_OPENED] * 5
    assert peak_overlap(timed["timings"]) >= 4, "auto starts at 4 agents at once"
    branches = [r.branch for r in results]
    assert sorted(set(branches)) == sorted(branches), "one branch per issue"
    assert set(branches) <= set(remote_branches(timed))
    for number, branch in zip(numbers, branches, strict=True):
        files = git(timed["origin"], "ls-tree", "-r", "--name-only", branch).splitlines()
        own = [f for f in files if f.startswith("src/mod_")]
        assert own == [f"src/mod_{number}.py"], "each PR carries only its own issue's work"
    assert sum(call[:2] == ["pr", "create"] for call in gh_calls(timed)) == 5


def test_a_fixed_agent_limit_is_never_exceeded(timed):
    numbers = [21, 22, 23, 24]
    scheduler = scheduler_for(timed, {n: ["implement"] for n in numbers}, max_agents=2)

    results = scheduler.run(numbers)

    assert all(r.outcome is Outcome.PR_OPENED for r in results)
    assert peak_overlap(timed["timings"]) == 2
    assert scheduler.agents.peak == 2


def test_the_status_file_shows_every_issue_and_its_pr(timed):
    scheduler = scheduler_for(timed, {31: ["implement"], 32: ["implement"]})
    scheduler.run([31, 32])

    status = scheduler.board.path.read_text()
    assert "| #31 | pr-opened | https://github.com/demo-owner/demo/pull/101 |" in status
    assert "| #32 | pr-opened |" in status


# MARK: - Rate limits and stopping


def test_a_rate_limited_shift_backs_off_and_retries_without_spending_an_attempt(timed, monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("src.issue_limits.time.sleep", slept.append)
    clock = {"now": 1000.0}

    def fake_now():
        clock["now"] += 30.0  # each look at the clock moves time on, so pauses end
        return clock["now"]

    monkeypatch.setattr("src.issue_limits.time.monotonic", fake_now)
    scheduler = scheduler_for(timed, {41: ["rate-limited", "implement"]})
    # The limiter captured the real clock at construction; rebuild it on the fake one.
    scheduler.agents.__init__(4, 16, adaptive=True, now=fake_now, sleep=slept.append)

    [result] = scheduler.run([41])

    assert result.outcome is Outcome.PR_OPENED
    assert result.attempts == 1, "the rate-limited shift was refunded"
    assert result.models == ["sonnet"], "and did not climb the ladder"
    assert scheduler.agents.limit == 2, "the limit halved"
    assert slept and slept[0] <= FIRST_BACKOFF_SECONDS


def test_losing_the_sign_in_stops_the_run_and_queued_issues_never_start(timed):
    numbers = [51, 52, 53]
    scheduler = scheduler_for(timed, {51: ["signed-out"], 52: ["implement"], 53: ["implement"]}, max_agents=1)

    results = scheduler.run(numbers)

    assert "could not run" in scheduler.stop_reason
    assert all(r.outcome is not Outcome.PR_OPENED for r in results)
    started = {line.split()[0] for line in timed["timings"].read_text().splitlines()}
    assert started == {"51"}, "with one agent slot, nothing else had started; nothing else may"
    assert remote_branches(timed) == ["main"]


# MARK: - The limits on their own


def test_the_agent_limit_climbs_after_a_clean_streak_and_halves_on_a_rate_limit():
    clock = {"now": 0.0}
    limiter = AgentLimiter(4, 6, adaptive=True, now=lambda: clock["now"], sleep=lambda s: None)

    for _ in range(4):
        limiter.shift_succeeded()
    assert limiter.limit == 5, "four clean shifts at a limit of four raise it by one"

    first = limiter.rate_limited()
    second = limiter.rate_limited()
    assert limiter.limit == 1, "5 → 2 → 1"
    assert first == FIRST_BACKOFF_SECONDS
    assert second == 2 * FIRST_BACKOFF_SECONDS, "each further limit doubles the pause"

    for _ in range(20):
        limiter.shift_succeeded()
    assert limiter.limit <= 6, "never past the cap"


def test_a_fixed_agent_limit_does_not_adapt():
    limiter = AgentLimiter(3, 3, adaptive=False, sleep=lambda s: None)
    for _ in range(10):
        limiter.shift_succeeded()
    limiter.rate_limited()
    assert limiter.limit == 3


def test_gate_slots_never_admit_more_than_their_count():
    slots = GateSlots(2)
    inside = {"now": 0, "peak": 0}
    lock = threading.Lock()
    barrier = threading.Event()

    def worker():
        with slots.slot():
            with lock:
                inside["now"] += 1
                inside["peak"] = max(inside["peak"], inside["now"])
            barrier.wait(0.2)
            with lock:
                inside["now"] -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert inside["peak"] == 2


def test_the_issue_limits_are_read_from_config(tmp_path):
    from src.project_config import ProjectConfigError, parse_project_config  # noqa: PLC0415

    assert parse_project_config({}, tmp_path).issues.max_agents is None, '"auto" by default'
    assert parse_project_config({"issues": {"max_agents": 6}}, tmp_path).issues.max_agents == 6
    with pytest.raises(ProjectConfigError, match="max_agents"):
        parse_project_config({"issues": {"max_agents": 0}}, tmp_path)
    with pytest.raises(ProjectConfigError, match="max_agents"):
        parse_project_config({"issues": {"max_agents": "lots"}}, tmp_path)


def test_results_come_back_in_the_order_the_issues_were_given(timed):
    numbers = [63, 61, 62]
    scheduler = scheduler_for(timed, {n: ["implement"] for n in numbers})
    assert [r.number for r in scheduler.run(numbers)] == numbers


def test_an_unknown_issue_is_skipped_without_stopping_the_others(timed):
    scheduler = scheduler_for(timed, {71: ["implement"]})

    def fetch(number):
        if number == 999:
            from src.issue_github import GitHubError  # noqa: PLC0415

            raise GitHubError("`gh issue view` failed: Could not resolve to an issue")
        return make_issue(number)

    scheduler.fetch = fetch
    results = scheduler.run([999, 71])
    assert [r.outcome for r in results] == [Outcome.SKIPPED, Outcome.PR_OPENED]
    assert json.loads((timed["clone"] / "backporcher" / "state" / "issues" / "71.json").read_text())["pr_url"]
