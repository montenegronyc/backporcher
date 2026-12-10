"""Planning (build step 3): the plan is validated, ordered, and obeyed.

The scheduler tests reuse test_issue_parallel.py's timed agent, so "waited"
and "stacked" are measured from what actually ran and what reached origin.
"""

from __future__ import annotations

import json
import sys

import pytest

from src.issue_github import Issue
from src.issue_order import order_issues
from src.issue_plan import (
    PLANNER_DENY,
    Plan,
    PlanEntry,
    PlanError,
    PlanMismatch,
    extract_plan_json,
    load_plan,
    plan_from_dict,
    run_planner,
    save_plan,
)
from src.issue_run import Outcome
from src.project_config import load_project_config
from tests.test_issue_parallel import scheduler_for, timed  # noqa: F401 — timed is a fixture
from tests.test_issue_run import gh_calls, git, world  # noqa: F401 — world is a fixture


def plan_of(*entries: PlanEntry) -> Plan:
    return Plan(entries=list(entries))


def spans(timings) -> dict[int, tuple[float, float]]:
    found: dict[int, dict[str, float]] = {}
    for line in timings.read_text().splitlines():
        number, what, when = line.split()
        found.setdefault(int(number), {})[what] = float(when)
    return {n: (marks["start"], marks["end"]) for n, marks in found.items()}


# MARK: - Validation


def test_a_plan_for_other_issues_is_a_mismatch_so_the_run_plans_again():
    data = {"issues": [{"number": 1}, {"number": 2}]}
    with pytest.raises(PlanMismatch):
        plan_from_dict(data, [1, 2, 3])


def test_a_dependency_cycle_is_refused_and_named():
    data = {
        "issues": [{"number": 1, "depends_on": [2]}, {"number": 2, "depends_on": [3]}, {"number": 3, "depends_on": [1]}]
    }
    with pytest.raises(PlanError, match="cycle: #1 → #2 → #3 → #1"):
        plan_from_dict(data, [1, 2, 3])


def test_dependencies_outside_the_run_and_unknown_difficulties_are_refused():
    with pytest.raises(PlanError, match="not in this run"):
        plan_from_dict({"issues": [{"number": 1, "depends_on": [9]}]}, [1])
    with pytest.raises(PlanError, match="difficulty"):
        plan_from_dict({"issues": [{"number": 1, "difficulty": "epic"}]}, [1])
    with pytest.raises(PlanError, match="list of paths"):
        plan_from_dict({"issues": [{"number": 1, "touches": "src/a.py"}]}, [1])


def test_a_saved_plan_round_trips(tmp_path):
    plan = plan_of(
        PlanEntry(4, touches=["src/a.py"], depends_on=[], difficulty="hard", why="w"), PlanEntry(5, depends_on=[4])
    )
    path = tmp_path / "plan.json"
    save_plan(plan, path)
    loaded = load_plan(path, [5, 4])
    assert loaded.entry(4).difficulty == "hard"
    assert loaded.entry(5).depends_on == [4]


def test_the_last_json_block_in_the_reply_is_the_plan():
    reply = 'Thinking about ```json\n{"issues": []}\n``` first.\n\nFinal:\n```json\n{"issues": [{"number": 3}]}\n```\n'
    assert extract_plan_json(reply) == {"issues": [{"number": 3}]}
    with pytest.raises(PlanError, match="no ```json"):
        extract_plan_json("I could not decide.")


# MARK: - Ordering


def test_overlapping_issues_wait_for_the_earlier_one_and_say_so():
    plan = plan_of(
        PlanEntry(1, touches=["src/app/"]),
        PlanEntry(2, touches=["src/app/config.py"]),
        PlanEntry(3, touches=["docs/x.md"]),
    )
    orders = order_issues(plan, [1, 2, 3])
    assert orders[1].after == []
    assert orders[2].after == [1], "a directory overlaps the files inside it"
    assert orders[3].after == []
    assert "Likely to conflict with #1" in orders[2].notes[0]


def test_one_dependency_stacks_and_several_only_wait():
    plan = plan_of(PlanEntry(1), PlanEntry(2), PlanEntry(3, depends_on=[1]), PlanEntry(4, depends_on=[1, 2]))
    orders = order_issues(plan, [1, 2, 3, 4])
    assert orders[3].stack_on == 1
    assert orders[4].stack_on is None
    assert sorted(orders[4].after) == [1, 2]


def test_depending_on_a_later_listed_issue_cannot_deadlock():
    """Both overlap AND #1 depends on #2: #1 must wait for #2, never the reverse."""
    plan = plan_of(PlanEntry(1, touches=["a.py"], depends_on=[2]), PlanEntry(2, touches=["a.py"]))
    orders = order_issues(plan, [1, 2])
    assert orders[1].after == [2]
    assert orders[2].after == [], "the earlier one must not also wait on the later one"


# MARK: - The planning agent


PLANNER_SCRIPT = """
import json, sys
print("I read the code.")
print("```json")
print(json.dumps({"issues": [
    {"number": 4, "touches": ["src/a.py"], "difficulty": "trivial", "why": "small"},
    {"number": 5, "touches": ["src/b.py"], "depends_on": [4], "why": "uses a"},
]}))
print("```")
"""


def test_the_planner_is_read_only_and_its_answer_is_validated(world, tmp_path):  # noqa: F811
    script = tmp_path / "planner.py"
    script.write_text(PLANNER_SCRIPT)
    seen = {}

    def build_command(prompt, model, settings):
        seen["prompt"], seen["model"] = prompt, model
        seen["settings"] = json.loads(settings.read_text())
        return [sys.executable, str(script)]

    config = load_project_config(world["clone"])
    issues = [Issue(4, "Add a", "body a", "u", "OPEN"), Issue(5, "Use a in b", "body b", "u", "OPEN")]
    plan = run_planner(config, issues, model="opus", build_command=build_command)

    assert plan.entry(5).depends_on == [4]
    assert plan.entry(4).difficulty == "trivial"
    assert plan.model == "opus" and plan.created_at
    for tool in ("Bash", "Edit", "Write"):
        assert tool in seen["settings"]["permissions"]["deny"]
    assert set(PLANNER_DENY) <= set(seen["settings"]["permissions"]["deny"])
    assert "#5: Use a in b" in seen["prompt"]
    assert "src/text.py" in seen["prompt"], "the planner is shown the repository's files"


# MARK: - The scheduler obeys the plan


def test_overlapping_issues_never_run_at_the_same_time(timed):  # noqa: F811
    numbers = [41, 42, 43]
    plan = plan_of(PlanEntry(41, touches=["src/shared.py"]), PlanEntry(42, touches=["src/shared.py"]), PlanEntry(43))
    scheduler = scheduler_for(timed, {n: ["implement"] for n in numbers})

    results = scheduler.run(numbers, plan)

    assert [r.outcome for r in results] == [Outcome.PR_OPENED] * 3
    ran = spans(timed["timings"])
    assert ran[42][0] >= ran[41][1], "#42 started only after #41 finished"
    assert ran[43][0] < ran[41][1], "#43 overlaps nothing, so it ran alongside #41"


def test_a_dependent_issue_is_stacked_on_its_parents_branch(timed):  # noqa: F811
    numbers = [51, 52]
    plan = plan_of(PlanEntry(51), PlanEntry(52, depends_on=[51]))
    scheduler = scheduler_for(timed, {n: ["implement"] for n in numbers})

    parent, child = scheduler.run(numbers, plan)

    assert parent.outcome is child.outcome is Outcome.PR_OPENED
    files = git(timed["origin"], "ls-tree", "-r", "--name-only", child.branch).splitlines()
    assert "src/mod_51.py" in files and "src/mod_52.py" in files, "the child's branch carries the parent's work"
    creates = [call for call in gh_calls(timed) if call[:2] == ["pr", "create"]]
    child_create = next(call for call in creates if call[call.index("--head") + 1] == child.branch)
    assert child_create[child_create.index("--base") + 1] == parent.branch, "the PR targets the parent branch"
    assert child.base == parent.branch


def test_a_dependent_is_skipped_when_its_parent_gets_no_pr(timed):  # noqa: F811
    numbers = [61, 62]
    plan = plan_of(PlanEntry(61), PlanEntry(62, depends_on=[61]))
    scheduler = scheduler_for(timed, {61: ["nothing"] * 5, 62: ["implement"]}, attempts=1)

    parent, child = scheduler.run(numbers, plan)

    assert parent.outcome is not Outcome.PR_OPENED
    assert child.outcome is Outcome.SKIPPED and "#61" in child.reason
    assert "62 start" not in timed["timings"].read_text(), "no agent time spent on it"


def test_an_unclear_issue_is_skipped_with_its_question_before_any_agent_runs(timed):  # noqa: F811
    plan = plan_of(PlanEntry(71, unclear="Truncate to characters or words?"))
    scheduler = scheduler_for(timed, {71: ["implement"]})

    (result,) = scheduler.run([71], plan)

    assert result.outcome is Outcome.SKIPPED
    assert "characters or words" in result.reason
    assert not timed["timings"].exists()


def test_the_plan_picks_the_first_model(timed):  # noqa: F811
    plan = plan_of(PlanEntry(81, difficulty="hard"))
    scheduler = scheduler_for(timed, {81: ["implement"]})

    (result,) = scheduler.run([81], plan)

    assert result.models == ["opus"]
