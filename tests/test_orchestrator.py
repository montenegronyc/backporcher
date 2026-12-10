"""The loop, end to end, against a real repository and a scripted fake agent.

No model is called. `build_command` is injected with a tiny script that plays a
scenario — an honest shift, a lazy one, one that cheats, one that blocks itself
— so the loop's behaviour can be asserted exactly. The agent is the one part of
this system that cannot be made deterministic, so it is the part that gets
replaced in the test; everything else is real: real commits, real pytest runs,
real rollbacks.

What these prove, which the per-unit tests cannot: a rejection escalates the
next shift's model, a run stops instead of spinning, an agent that blocks itself
keeps its attempts, and the loop reaches DONE when the work is finished.
"""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from src.features import FeatureStore
from src.gate import Gate
from src.orchestrator import BASELINE_TAG, Orchestrator, PreflightError
from src.project_config import load_project_config
from src.run_state import RunState

TOML = """
[project]
name = "loop-demo"

[gate]
test = ["python3 -m pytest -q tests"]

[guard]
protected = ["PROTECTED.md"]
no_cheats = ["@pytest.mark.skip"]

[agents]
model_floor = "haiku"
model_ceil = "opus"

[features]
file = "backporcher/features.json"
max_attempts = 3
eval_every = 8
stall_max = 3
"""


def feature(fid, verify, depends_on=(), difficulty="trivial", review=False):
    return {
        "id": fid,
        "title": f"{fid} title",
        "area": "widget",
        "difficulty": difficulty,
        "behavior": f"{fid} behaves",
        "verify": verify,
        "depends_on": list(depends_on),
        "review": review,
        "passes": False,
        "blocked": False,
        "notes": [],
        "passed_at": None,
    }


#: The scripted agent. Each scenario is one shift's worth of behaviour.
FAKE_AGENT = """
import json, os, subprocess, sys

repo = sys.argv[1]
scenario = sys.argv[2]
os.chdir(repo)


def run(*args):
    subprocess.run(args, cwd=repo, check=True, capture_output=True)


def write(path, body):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as handle:
        handle.write(body)


def commit(message):
    run("git", "add", "-A")
    run("git", "commit", "-q", "-m", message)


if scenario == "noop":
    print("I did not do anything")

elif scenario == "implement-a":
    write("src/widget.py", "def a():\\n    return 1\\n")
    write("tests/test_a.py", "from src.widget import a\\n\\n\\ndef test_a():\\n    assert a() == 1\\n")
    commit("A-001: implement a")
    print("A-001 done")

elif scenario == "implement-b":
    with open(os.path.join(repo, "src/widget.py")) as handle:
        existing = handle.read()
    write("src/widget.py", existing + "\\n\\ndef b():\\n    return 2\\n")
    write("tests/test_b.py", "from src.widget import b\\n\\n\\ndef test_b():\\n    assert b() == 2\\n")
    commit("B-001: implement b")
    print("B-001 done")

elif scenario == "touch-protected":
    write("PROTECTED.md", "I edited it anyway\\n")
    commit("A-001: edited a protected file")
    print("A-001 done")

elif scenario == "dirty":
    write("src/half.py", "unfinished = True\\n")
    print("A-001 done (but uncommitted)")

elif scenario == "commit-nothing-useful":
    write("notes.txt", "thinking about it\\n")
    commit("A-001: notes")
    print("A-001 done")

elif scenario == "self-block":
    print("I cannot tell which frame rate is intended.")
    print("BLOCKED: the behavior does not say whether 29.97 means drop-frame")

elif scenario == "signed-out":
    # Verbatim from the first real run on a fresh repo (2026-12-10). Starts
    # writing first, so the test can see the half-work rolled back.
    write("src/widget.py", "def a():\\n    return 1\\n")
    print("Failed to authenticate: OAuth session expired and could not be refreshed")
    sys.exit(1)

else:
    sys.exit("unknown scenario: " + scenario)
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True, text=True, check=True).stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "demo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.name", "Demo")
    git(root, "config", "user.email", "demo")
    git(root, "checkout", "-q", "-b", "backporcher/run")

    (root / "backporcher.toml").write_text(TOML)
    (root / "PROTECTED.md").write_text("Do not edit this.\n")
    # As `backporcher init` writes it; see the same line in test_gate.py.
    (root / ".gitignore").write_text("backporcher/state/\n__pycache__/\n")
    (root / "src").mkdir()
    (root / "src" / "__init__.py").write_text("")
    (root / "src" / "widget.py").write_text("")
    (root / "tests").mkdir()
    (root / "tests" / "test_baseline.py").write_text("def test_baseline_is_green():\n    assert True\n")
    (root / "backporcher").mkdir()
    (root / "backporcher" / "features.json").write_text(
        json.dumps(
            {
                "version": 1,
                "goal": "a and b",
                "features": [
                    feature("A-001", "python3 -m pytest -q tests/test_a.py"),
                    feature("B-001", "python3 -m pytest -q tests/test_b.py", depends_on=["A-001"]),
                ],
            },
            indent=2,
        )
        + "\n"
    )
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial")
    return root


@pytest.fixture
def agent_script(tmp_path) -> Path:
    path = tmp_path / "fake_agent.py"
    path.write_text(textwrap.dedent(FAKE_AGENT))
    return path


def make(repo: Path, agent_script: Path, scenarios: list[str], **kwargs):
    """An orchestrator whose agent plays *scenarios*, one per shift."""
    config = load_project_config(repo)
    store = FeatureStore(config.features_path, config.features.max_attempts, repo_root=repo)
    state = RunState(config.features_path.parent / "state")
    gate = Gate(config, store, state, baseline_ref=BASELINE_TAG)

    calls: list[dict] = []
    remaining = list(scenarios)

    def build_command(prompt, model, settings_path):
        scenario = remaining.pop(0) if remaining else "noop"
        calls.append({"scenario": scenario, "model": model, "prompt": prompt})
        return [sys.executable, str(agent_script), str(repo), scenario]

    events: list[str] = []
    orchestrator = Orchestrator(
        config,
        store,
        state,
        gate,
        build_command=build_command,
        on_event=events.append,
        **kwargs,
    )
    return orchestrator, calls, events


# MARK: - Preflight


def test_preflight_tags_the_baseline_after_proving_it_green(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, [])

    orchestrator.preflight()

    assert git(repo, "rev-parse", "-q", "--verify", BASELINE_TAG).strip()


def test_preflight_refuses_a_red_baseline(repo, agent_script):
    """Starting from red means the first shift is rejected for breakage it did
    not cause, and so is every shift after it."""
    (repo / "tests" / "test_baseline.py").write_text("def test_broken():\n    assert False\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "break it")
    orchestrator, _, _ = make(repo, agent_script, [])

    with pytest.raises(PreflightError, match="baseline is RED"):
        orchestrator.preflight()


def test_preflight_refuses_to_run_on_main(repo, agent_script):
    """A rejection rolls the tree back hard. Never where someone keeps work."""
    git(repo, "checkout", "-q", "-b", "main")
    orchestrator, _, _ = make(repo, agent_script, [])

    with pytest.raises(PreflightError, match="Refusing to run on 'main'"):
        orchestrator.preflight(skip_baseline_gate=True)


def test_preflight_can_be_told_to_run_on_main_anyway(repo, agent_script):
    git(repo, "checkout", "-q", "-b", "main")
    orchestrator, _, _ = make(repo, agent_script, [])

    orchestrator.preflight(skip_baseline_gate=True, allow_any_branch=True)


def test_preflight_refuses_a_dirty_tree(repo, agent_script):
    (repo / "stray.py").write_text("x = 1\n")
    orchestrator, _, _ = make(repo, agent_script, [])

    with pytest.raises(PreflightError, match="not clean"):
        orchestrator.preflight(skip_baseline_gate=True)


def test_preflight_refuses_when_there_is_nothing_to_do(repo, agent_script):
    document = json.loads((repo / "backporcher" / "features.json").read_text())
    for entry in document["features"]:
        entry["passes"] = True
    (repo / "backporcher" / "features.json").write_text(json.dumps(document, indent=2) + "\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "all done")
    orchestrator, _, _ = make(repo, agent_script, [])

    with pytest.raises(PreflightError, match="Nothing to do"):
        orchestrator.preflight(skip_baseline_gate=True)


def test_preflight_warns_about_an_empty_gate(repo, agent_script):
    """Without a gate, nothing independently checks a shift — which gives up the
    main reason this tool exists."""
    (repo / "backporcher.toml").write_text(TOML.replace('test = ["python3 -m pytest -q tests"]', ""))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "empty gate")
    orchestrator, _, events = make(repo, agent_script, [])

    orchestrator.preflight(skip_baseline_gate=True)

    assert any("[gate] in backporcher.toml is empty" in e for e in events)


def test_preflight_refuses_a_gate_that_leaves_untracked_files(repo, agent_script):
    gate = """test = ["python3 -c \\"open('junk.log', 'w').close()\\"", "python3 -m pytest -q tests"]"""
    (repo / "backporcher.toml").write_text(TOML.replace('test = ["python3 -m pytest -q tests"]', gate))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "a messy gate")
    orchestrator, _, _ = make(repo, agent_script, [])

    with pytest.raises(PreflightError, match="junk.log"):
        orchestrator.preflight()


# MARK: - The loop


def test_the_loop_runs_features_in_order_and_finishes(repo, agent_script):
    orchestrator, calls, events = make(repo, agent_script, ["implement-a", "implement-b"])
    orchestrator.preflight()

    summary = orchestrator.run()

    assert summary.completed, summary.stop_reason
    assert summary.accepted == 2
    assert summary.rejected == 0
    assert [f.passes for f in orchestrator.store.load()] == [True, True]
    assert any("DONE" in e for e in events)


def test_a_dependency_is_not_started_before_its_dependency_passes(repo, agent_script):
    orchestrator, calls, _ = make(repo, agent_script, ["implement-a", "implement-b"])
    orchestrator.preflight()

    orchestrator.run()

    # B's shift prompt can only have been built after A passed.
    assert "A-001" in calls[0]["prompt"]
    assert "B-001" in calls[1]["prompt"]


def test_the_run_stops_once_it_hits_the_iteration_limit(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, ["noop", "noop"])
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=1)

    assert summary.iterations == 1
    assert not summary.completed


def test_once_runs_a_single_shift(repo, agent_script):
    orchestrator, calls, _ = make(repo, agent_script, ["implement-a", "implement-b"])
    orchestrator.preflight()

    summary = orchestrator.run(once=True)

    assert summary.iterations == 1
    assert len(calls) == 1


# MARK: - Rejection, escalation and stalling


def test_a_rejected_shift_escalates_the_next_one(repo, agent_script):
    """A wrong difficulty guess costs one shift, not the feature."""
    orchestrator, calls, _ = make(repo, agent_script, ["touch-protected", "implement-a"])
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=2)

    assert summary.rejected == 1
    assert summary.accepted == 1
    assert [c["model"] for c in calls] == ["haiku", "sonnet"]


def test_a_rejected_shift_is_rolled_back_before_the_next_one_starts(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, ["touch-protected", "implement-a"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=2)

    assert (repo / "PROTECTED.md").read_text() == "Do not edit this.\n"
    assert orchestrator.store.load()[0].passes


def test_a_dirty_shift_is_rejected(repo, agent_script):
    orchestrator, _, events = make(repo, agent_script, ["dirty"])
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=1)

    assert summary.rejected == 1
    assert any("uncommitted changes" in e for e in events)


def test_a_shift_that_commits_without_doing_the_feature_is_rejected(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, ["commit-nothing-useful"])
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=1)

    assert summary.rejected == 1
    assert not orchestrator.store.load()[0].passes


def test_repeated_no_ops_stop_the_run_rather_than_spinning(repo, agent_script):
    orchestrator, _, events = make(repo, agent_script, ["noop"] * 10)
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=10)

    assert summary.no_ops == orchestrator.config.features.stall_max
    assert "without progress" in summary.stop_reason
    assert any("STOP" in e for e in events)


def test_exhausting_the_attempts_blocks_the_feature_and_moves_on(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, ["touch-protected"] * 3 + ["noop"])
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=5)

    features = {f.id: f for f in orchestrator.store.load()}
    assert features["A-001"].blocked
    assert "A-001" in summary.blocked


def test_a_feature_blocked_by_its_dependency_stops_the_run_honestly(repo, agent_script):
    """ "Nothing workable" must not be reported as DONE.

    stall_max is raised past max_attempts here on purpose: with both at 3 the
    stall limit fires first and the run never reaches the stranded-dependency
    path this test is about. Both stops are correct; only one is under test.
    """
    (repo / "backporcher.toml").write_text(TOML.replace("stall_max = 3", "stall_max = 10"))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "raise stall_max")
    orchestrator, _, _ = make(repo, agent_script, ["touch-protected"] * 3)
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=6)

    assert not summary.completed
    assert "blocked dependency" in summary.stop_reason
    # A-001 used its attempts; B-001 depends on it and can never start.
    assert summary.blocked == ["A-001"]


# MARK: - An agent that blocks itself


def test_an_agent_can_block_its_own_feature(repo, agent_script):
    """Noticing the spec is wrong is the outcome the harness wants, not a failure."""
    orchestrator, _, events = make(repo, agent_script, ["self-block"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=1)

    blocked = orchestrator.store.load()[0]
    assert blocked.blocked
    assert "drop-frame" in blocked.notes[-1]
    assert any("blocked by the agent" in e for e in events)


def test_a_self_blocked_feature_keeps_its_attempts(repo, agent_script):
    """It will be retried after a human clarifies it, and must not arrive
    already out of budget."""
    orchestrator, _, _ = make(repo, agent_script, ["self-block"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=1)

    assert orchestrator.store.attempt_count("A-001") == 0


# MARK: - What the agent is told


def test_the_shift_prompt_carries_the_feature_and_the_gate(repo, agent_script):
    orchestrator, calls, _ = make(repo, agent_script, ["implement-a"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=1)

    prompt = calls[0]["prompt"]
    assert "A-001" in prompt
    assert "python3 -m pytest -q tests/test_a.py" in prompt
    assert "python3 -m pytest -q tests" in prompt
    assert "You do not record the result" in prompt


def test_the_next_shift_is_shown_why_the_last_one_was_rejected(repo, agent_script):
    """An agent that cannot see the previous attempt reliably repeats it."""
    orchestrator, calls, _ = make(repo, agent_script, ["touch-protected", "implement-a"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=2)

    second = calls[1]["prompt"]
    assert "Previous attempts on this feature failed" in second
    assert "PROTECTED.md" in second
    assert "attempt 2 of 3" in second


def test_the_first_shift_is_not_shown_a_failure_section(repo, agent_script):
    orchestrator, calls, _ = make(repo, agent_script, ["implement-a"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=1)

    assert "Previous attempts" not in calls[0]["prompt"]


# MARK: - Recording


def test_shifts_are_recorded_for_status_and_stats(repo, agent_script, tmp_path):
    from src.db_sync import SyncDatabase

    db = SyncDatabase(tmp_path / "shifts.db")
    db.connect()
    orchestrator, _, _ = make(repo, agent_script, ["touch-protected", "implement-a"], db=db)
    orchestrator.preflight()

    orchestrator.run(max_iterations=2)

    shifts = db.list_shifts("loop-demo")
    assert [s["verdict"] for s in shifts] == ["accepted", "rejected"]  # newest first
    assert [s["model"] for s in shifts] == ["sonnet", "haiku"]
    assert all(s["duration_seconds"] > 0 for s in shifts)
    assert all(s["feature_id"] == "A-001" for s in shifts)

    stats = {row["model"]: row for row in db.shift_stats("loop-demo")}
    assert stats["haiku"]["rejected"] == 1
    assert stats["sonnet"]["accepted"] == 1
    db.close()


def test_a_failing_recorder_does_not_stop_the_run(repo, agent_script):
    """Observability must never be able to break the thing it observes."""

    class BrokenDB:
        def record_shift(self, *args, **kwargs):
            raise RuntimeError("disk full")

    orchestrator, _, _ = make(repo, agent_script, ["implement-a"], db=BrokenDB())
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=1)

    assert summary.accepted == 1


# MARK: - The agent could not run


def test_a_signed_out_agent_stops_the_run_instead_of_charging_no_ops(repo, agent_script):
    orchestrator, calls, events = make(repo, agent_script, ["signed-out"] * 5)
    orchestrator.preflight()

    summary = orchestrator.run(max_iterations=5)

    assert len(calls) == 1, "one failed sign-in is enough to know; do not spend more shifts"
    assert summary.no_ops == 0
    assert "could not run" in summary.stop_reason
    assert "claude auth login" in summary.stop_reason
    assert any("STOP" in e for e in events)


def test_a_signed_out_shift_gives_back_its_attempt_and_its_half_work(repo, agent_script):
    orchestrator, _, _ = make(repo, agent_script, ["signed-out"])
    orchestrator.preflight()

    orchestrator.run(max_iterations=1)

    feature = next(f for f in orchestrator.store.load() if f.id == "A-001")
    assert orchestrator.store.attempt_count(feature.id) == 0
    assert orchestrator.gate.is_tree_clean()
