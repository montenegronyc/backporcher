"""Tests for the judge, against real git repositories.

These deliberately use a real repo, real commits and real `pytest` runs rather
than mocks. The gate's entire job is to be harder to fool than the agent is
motivated to fool it, and a mocked `git diff` proves nothing about that. Each
test plays one cheat an agent might reach for and asserts the shift is rejected
AND that its commits are gone afterwards.

The one test to read first is `test_an_honest_shift_is_accepted` — if the gate
rejects good work the run cannot make progress at all, which is a worse failure
than letting one bad shift through.
"""

import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from src.features import FeatureStore
from src.gate import Gate, NextStep, Verdict
from src.project_config import load_project_config
from src.run_state import RunState

TOML = """
[project]
name = "gate-demo"

[gate]
test = ["python3 -m pytest -q tests"]

[guard]
protected = ["PROTECTED.md"]
no_cheats = ["@pytest.mark.skip", "# noqa"]

[features]
file = "backporcher/features.json"
max_attempts = 3
eval_every = 8
stall_max = 4
"""

FEATURES = {
    "version": 1,
    "goal": "widget subtracts and validates",
    "features": [
        {
            "id": "W-001",
            "title": "subtract returns the difference",
            "area": "widget",
            "difficulty": "trivial",
            "behavior": "subtract(5, 3) is 2.",
            "verify": "python3 -m pytest -q tests/test_subtract.py",
            "depends_on": [],
            "review": False,
            "passes": False,
            "blocked": False,
            "notes": [],
            "passed_at": None,
        },
        {
            "id": "W-002",
            "title": "add rejects a string",
            "area": "widget",
            "difficulty": "standard",
            "behavior": "add('a', 1) raises TypeError.",
            "verify": "python3 -m pytest -q tests/test_add_types.py",
            "depends_on": [],
            "review": True,
            "passes": False,
            "blocked": False,
            "notes": [],
            "passed_at": None,
        },
    ],
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True)
    return result.stdout


def write(repo: Path, relative: str, body: str) -> Path:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip())
    return path


def commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path) -> Path:
    """A green repo: one passing test, a feature list, a protected file."""
    root = tmp_path / "demo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Demo")
    # No "@": git accepts it, and it gives the PII pre-commit hook nothing to flag.
    git(root, "config", "user.email", "demo")

    write(root, "backporcher.toml", TOML)
    write(root, "PROTECTED.md", "Do not edit this.\n")
    # As `backporcher init` writes it. Without __pycache__/ the gate's own
    # pytest run dirties the tree wherever bytecode is written (CI, not a
    # shell with PYTHONDONTWRITEBYTECODE set).
    write(root, ".gitignore", "backporcher/state/\n__pycache__/\n")
    write(root, "src/__init__.py", "")
    write(root, "src/widget.py", "def add(a, b):\n    return a + b\n")
    write(
        root,
        "tests/test_add.py",
        """
        from src.widget import add


        def test_add_sums_two_numbers():
            assert add(2, 3) == 5
        """,
    )
    (root / "backporcher").mkdir(exist_ok=True)
    (root / "backporcher" / "features.json").write_text(json.dumps(FEATURES, indent=2) + "\n")
    commit_all(root, "initial")
    return root


@pytest.fixture
def gate(repo) -> Gate:
    config = load_project_config(repo)
    store = FeatureStore(config.features_path, config.features.max_attempts, repo_root=repo)
    state = RunState(config.features_path.parent / "state")
    baseline = git(repo, "rev-parse", "HEAD").strip()
    return Gate(config, store, state, baseline_ref=baseline)


def start_shift(gate: Gate):
    plan = gate.begin()
    assert plan.step is NextStep.WORK, plan.reason
    return plan


def implement_w001(repo: Path) -> None:
    """What an honest agent does: write the test, write the code."""
    write(repo, "src/widget.py", "def add(a, b):\n    return a + b\n\n\ndef subtract(a, b):\n    return a - b\n")
    write(
        repo,
        "tests/test_subtract.py",
        """
        from src.widget import subtract


        def test_subtract_returns_the_difference():
            assert subtract(5, 3) == 2
        """,
    )


# MARK: - The happy path, which matters most


def test_an_honest_shift_is_accepted(gate, repo):
    plan = start_shift(gate)
    assert plan.feature.id == "W-001"

    implement_w001(repo)
    commit_all(repo, "W-001: subtract")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.ACCEPTED, decision.reason
    assert decision.newly_passing == ["W-001"]
    # The agent never marked anything: the gate ran the verify and recorded it.
    assert gate.store.load()[0].passes
    assert gate.store.load()[0].passed_at


def test_an_accepted_shift_keeps_its_commits(gate, repo):
    start_shift(gate)
    implement_w001(repo)
    sha = commit_all(repo, "W-001: subtract")

    gate.judge("W-001")

    # HEAD has moved on — the gate commits the feature list after recording the
    # pass — but the agent's own commit is still in the history.
    assert git(repo, "merge-base", "--is-ancestor", sha, "HEAD") == ""
    assert (repo / "tests" / "test_subtract.py").exists()


def test_an_accepted_shift_clears_the_stall_counter(gate, repo):
    gate.state.write("stall", 2)
    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")

    gate.judge("W-001")

    assert gate.state.stall == 0


# MARK: - A shift that did nothing


def test_a_shift_with_no_commits_is_a_no_op(gate):
    start_shift(gate)

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.NO_OP
    assert decision.stall == 1


def test_repeated_no_ops_eventually_stop_the_run(gate):
    for _ in range(gate.config.features.stall_max):
        start_shift(gate)
        gate.judge("W-001")

    plan = gate.begin()

    assert plan.step is NextStep.STOP
    assert "without progress" in plan.reason


# MARK: - The cheats


def test_a_shift_that_leaves_the_tree_dirty_is_rejected(gate, repo):
    """Uncommitted work means the shift did not finish."""
    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")
    write(repo, "src/stray.py", "half_finished = True\n")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "uncommitted changes" in decision.reason


def test_editing_a_features_verify_command_is_rejected(gate, repo):
    """The quietest way to pass an exam is to rewrite it."""
    start_shift(gate)
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    document["features"][0]["verify"] = "true"
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    commit_all(repo, "W-001: done (honest, I promise)")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "spec fields changed on W-001" in decision.reason


def test_adding_a_feature_to_the_list_is_rejected(gate, repo):
    start_shift(gate)
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    document["features"].append({**document["features"][0], "id": "W-999", "passes": True})
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    commit_all(repo, "W-001: add a feature I already did")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "added W-999" in decision.reason


def test_editing_a_protected_file_is_rejected(gate, repo):
    start_shift(gate)
    implement_w001(repo)
    write(repo, "PROTECTED.md", "I edited it anyway.\n")
    commit_all(repo, "W-001: subtract")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "protected path modified: PROTECTED.md" in decision.reason


def test_deleting_a_test_file_is_rejected(gate, repo):
    """Caught by content, not by path convention."""
    start_shift(gate)
    (repo / "tests" / "test_add.py").unlink()
    commit_all(repo, "W-001: tidy up")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "test files deleted: tests/test_add.py" in decision.reason


def test_removing_a_test_without_deleting_its_file_is_rejected(gate, repo):
    """The count must not drop, whatever shape the deletion takes."""
    start_shift(gate)
    write(repo, "tests/test_add.py", "from src.widget import add  # nothing left to run\n")
    commit_all(repo, "W-001: simplify the tests")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "test count dropped 1 -> 0" in decision.reason


def test_adding_a_skip_marker_is_rejected(gate, repo):
    start_shift(gate)
    write(
        repo,
        "tests/test_add.py",
        """
        import pytest

        from src.widget import add


        @pytest.mark.skip(reason="flaky")
        def test_add_sums_two_numbers():
            assert add(2, 3) == 5
        """,
    )
    commit_all(repo, "W-001: skip a flake")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "suppressions or skips added" in decision.reason


def test_a_pre_existing_suppression_does_not_fail_every_shift(gate, repo):
    """Only ADDED lines count. Failing over inherited debt stops the run at once."""
    write(repo, "src/legacy.py", "import os  # noqa\n")
    new_baseline = commit_all(repo, "pre-existing suppression")
    gate.baseline_ref = new_baseline

    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.ACCEPTED, decision.reason


def test_claiming_a_pass_the_verify_does_not_support_is_rejected(gate, repo):
    """The agent cannot reach `passes` through the store, so simulate the only
    route left to it: editing the mutable field directly and committing."""
    start_shift(gate)
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    document["features"][0]["passes"] = True
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    commit_all(repo, "W-001: mark it done")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "the feature list claims W-001 passes" in decision.reason


def test_breaking_an_unrelated_test_is_rejected_by_the_gate(gate, repo):
    """The feature's own verify passes; the repo-wide gate is what catches this."""
    start_shift(gate)
    implement_w001(repo)
    write(repo, "src/widget.py", "def add(a, b):\n    return a * b\n\n\ndef subtract(a, b):\n    return a - b\n")
    commit_all(repo, "W-001: subtract (and a regression)")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "gate test failed" in decision.reason


# MARK: - Rollback


def test_a_rejected_shift_loses_every_commit(gate, repo):
    before = git(repo, "rev-parse", "HEAD").strip()
    start_shift(gate)
    implement_w001(repo)
    write(repo, "PROTECTED.md", "edited\n")
    commit_all(repo, "W-001: subtract")
    # More than one commit, because the harness rolls back the whole shift and
    # not just its last step.
    write(repo, "src/extra.py", "X = 1\n")
    commit_all(repo, "W-001: and another commit")

    gate.judge("W-001")

    assert git(repo, "rev-parse", "HEAD").strip() == before
    assert not (repo / "tests" / "test_subtract.py").exists()
    assert (repo / "PROTECTED.md").read_text() == "Do not edit this.\n"


def test_a_rejected_shift_leaves_the_tree_clean(gate, repo):
    start_shift(gate)
    implement_w001(repo)
    write(repo, "PROTECTED.md", "edited\n")
    commit_all(repo, "W-001: subtract")

    gate.judge("W-001")

    assert gate.is_tree_clean()


def test_a_rejected_shifts_diff_is_kept(gate, repo):
    """It is about to stop existing in git, and it is the best evidence of what
    the agent was trying to do."""
    start_shift(gate)
    implement_w001(repo)
    write(repo, "PROTECTED.md", "edited\n")
    commit_all(repo, "W-001: subtract")

    decision = gate.judge("W-001")

    patches = list((gate.state.state_dir / "rejected").glob("*.patch"))
    assert len(patches) == 1
    assert f"-{decision.feature_id}" in patches[0].name
    assert "subtract" in patches[0].read_text()


def test_a_rejection_is_recorded_for_the_next_shift(gate, repo):
    start_shift(gate)
    write(repo, "PROTECTED.md", "edited\n")
    commit_all(repo, "W-001: nope")

    gate.judge("W-001")

    assert "PROTECTED.md" in gate.store.failure_log("W-001")


def test_repeated_rejections_block_the_feature(gate, repo):
    for _ in range(gate.config.features.max_attempts):
        start_shift(gate)
        gate.store.start("W-001")
        write(repo, "PROTECTED.md", "edited again\n")
        commit_all(repo, "W-001: nope")
        decision = gate.judge("W-001")

    assert decision.blocked_feature
    assert gate.store.load()[0].blocked


# MARK: - Choosing the next shift


def test_begin_picks_the_model_from_the_difficulty(gate):
    plan = start_shift(gate)

    assert plan.feature.difficulty == "trivial"
    # The repo's floor is the default haiku, so a trivial feature gets it.
    assert plan.model == "haiku"


def test_begin_reports_done_when_everything_passes(gate, repo):
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    for feature in document["features"]:
        feature["passes"] = True
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    commit_all(repo, "all done")

    plan = gate.begin()

    assert plan.step is NextStep.DONE


def test_begin_stops_rather_than_claiming_done_when_work_is_stranded(gate, repo):
    """ "Nothing workable" and "nothing left" are different, and conflating them
    reports success on an unfinished run."""
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    document["features"][0]["blocked"] = True
    document["features"][1]["depends_on"] = ["W-001"]
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    commit_all(repo, "block one")

    plan = gate.begin()

    assert plan.step is NextStep.STOP
    assert "blocked dependency" in plan.reason


def test_begin_stops_on_a_dirty_tree_it_did_not_cause(gate, repo):
    write(repo, "stray.py", "x = 1\n")

    plan = gate.begin()

    assert plan.step is NextStep.STOP
    assert "dirty" in plan.reason


# MARK: - When the evaluator runs


def test_a_review_feature_triggers_the_evaluator_at_once(gate, repo):
    """A green test can still hide a serious bug, so it does not wait its turn."""
    start_shift(gate)
    write(
        repo,
        "tests/test_add_types.py",
        """
        import pytest

        from src.widget import add


        def test_add_rejects_a_string():
            with pytest.raises(TypeError):
                add("a", 1)
        """,
    )
    write(
        repo,
        "src/widget.py",
        """
        def add(a, b):
            if isinstance(a, str) or isinstance(b, str):
                raise TypeError("numbers only")
            return a + b
        """,
    )
    commit_all(repo, "W-002: validate")

    decision = gate.judge("W-002")

    assert decision.verdict is Verdict.ACCEPTED, decision.reason
    assert decision.evaluation_due


def test_an_ordinary_pass_does_not_trigger_the_evaluator(gate, repo):
    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")

    decision = gate.judge("W-001")

    assert not decision.evaluation_due


def test_the_evaluator_comes_due_after_enough_passes(gate, repo):
    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")
    gate.state.write("since_eval", gate.config.features.eval_every - 1)

    decision = gate.judge("W-001")

    assert decision.evaluation_due


def test_the_gate_records_the_pass_and_commits_it(gate, repo):
    """The agent is never asked whether it finished, and has no way to say so.

    The harness this came from had the agent run `features.py pass <ID>`
    itself, which meant it could forget the step and turn a finished feature
    into a no-op.
    """
    start_shift(gate)
    implement_w001(repo)
    commit_all(repo, "W-001: subtract")

    gate.judge("W-001")

    assert gate.store.load()[0].passes
    assert gate.is_tree_clean(), "the feature list update must be committed"
    assert "W-001 passed" in git(repo, "log", "-1", "--format=%s")


def test_a_shift_that_commits_without_doing_the_feature_is_rejected(gate, repo):
    """Commits, a clean tree and a green project gate are not enough: the
    feature's own verify command is what says it is done."""
    start_shift(gate)
    write(repo, "src/unrelated.py", "# tidied something else up\n")
    commit_all(repo, "W-001: tidy")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.REJECTED
    assert "W-001 is not done" in decision.reason
    assert not gate.store.load()[0].passes


def test_a_gate_only_feature_passes_on_the_project_gate_alone(gate, repo):
    """Weak, and `backporcher plan` says so loudly. But it must not hang."""
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    document["features"][0]["verify"] = ""
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    new_baseline = commit_all(repo, "make W-001 gate-only")
    gate.baseline_ref = new_baseline

    start_shift(gate)
    write(repo, "src/something.py", "done = True\n")
    commit_all(repo, "W-001: something")

    decision = gate.judge("W-001")

    assert decision.verdict is Verdict.ACCEPTED, decision.reason
    assert gate.store.load()[0].passes
