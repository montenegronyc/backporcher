"""Tests for the PreToolUse guard.

Driven as a subprocess with real JSON on stdin, because that is the only
interface Claude Code uses and an in-process call would not exercise the exit
codes the hook communicates through.

Two properties beyond "it blocks things":

- Every refusal says what to do instead. An agent that is merely blocked tries
  the same thing another way, which wastes the shift.
- It FAILS OPEN when it cannot find its configuration. A guard that blocks
  everything leaves the agent unable to act at all and burns an attempt for
  nothing; the gate still runs afterwards and cannot be bypassed.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ALLOW = 0
BLOCK = 2

TOML = """
[project]
name = "guard-demo"

[guard]
protected = ["CLAUDE.md", "TestPlans/", "tests/fixtures/holdout/"]
no_cheats = ["@pytest.mark.skip", "# noqa", "XCTSkip"]

[features]
file = "backporcher/features.json"
"""


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "demo"
    (root / "backporcher").mkdir(parents=True)
    (root / "backporcher.toml").write_text(TOML)
    (root / "backporcher" / "features.json").write_text('{"version": 1, "features": []}')
    return root


def run_hook(repo: Path, tool: str, tool_input: dict, role: str | None = None):
    """Invoke the hook exactly as Claude Code would."""
    env = {"CLAUDE_PROJECT_DIR": str(repo), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    if role:
        env["BACKPORCHER_ROLE"] = role
    return subprocess.run(
        [sys.executable, "-m", "src.guard_hook"],
        input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
    )


def assert_blocked(result, *expected_phrases):
    assert result.returncode == BLOCK, f"expected a block, got {result.returncode}: {result.stderr}"
    for phrase in expected_phrases:
        assert phrase in result.stderr, f"{phrase!r} not in {result.stderr!r}"


def assert_allowed(result):
    assert result.returncode == ALLOW, f"expected allow, got {result.returncode}: {result.stderr}"


# MARK: - Ordinary work is allowed


def test_editing_source_is_allowed(repo):
    assert_allowed(run_hook(repo, "Edit", {"file_path": "src/widget.py", "new_string": "def add(a, b): return a + b"}))


def test_writing_a_test_is_allowed(repo):
    assert_allowed(
        run_hook(repo, "Write", {"file_path": "tests/test_widget.py", "content": "def test_add():\n    assert True"})
    )


def test_running_the_tests_is_allowed(repo):
    assert_allowed(run_hook(repo, "Bash", {"command": "python -m pytest -q"}))


def test_an_ordinary_commit_is_allowed(repo):
    assert_allowed(run_hook(repo, "Bash", {"command": "git add -A && git commit -m 'W-001: subtract'"}))


def test_reading_a_protected_file_is_allowed(repo):
    """Protection is about writing. An agent must be able to READ CLAUDE.md —
    it is where the repo's conventions are."""
    assert_allowed(run_hook(repo, "Read", {"file_path": "CLAUDE.md"}))
    assert_allowed(run_hook(repo, "Bash", {"command": "cat CLAUDE.md"}))


def test_an_unrecognised_tool_is_allowed(repo):
    assert_allowed(run_hook(repo, "WebFetch", {"url": "https://example.com"}))


# MARK: - Protected paths


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md",
        "TestPlans/AllTests.xctestplan",
        "tests/fixtures/holdout/test_invariants.py",
        "backporcher.toml",
        ".github/workflows/ci.yml",
    ],
)
def test_writing_a_protected_path_is_blocked(repo, path):
    assert_blocked(run_hook(repo, "Edit", {"file_path": path, "new_string": "x"}), "protected", "block the feature")


def test_an_absolute_path_is_resolved_against_the_repo(repo):
    """The agent may send either form; the rule must not depend on which."""
    assert_blocked(run_hook(repo, "Edit", {"file_path": str(repo / "CLAUDE.md"), "new_string": "x"}), "protected")


def test_a_path_that_merely_starts_with_a_protected_name_is_allowed(repo):
    """`TestPlansReadme.md` is not inside `TestPlans/`."""
    assert_allowed(run_hook(repo, "Write", {"file_path": "TestPlansReadme.md", "content": "notes"}))


def test_the_shift_log_is_writable_despite_its_directory(repo):
    """The relay only works because each shift tells the next what it found."""
    assert_allowed(run_hook(repo, "Write", {"file_path": "backporcher/progress.md", "content": "## W-001 passed"}))


def test_shell_writes_to_a_protected_path_are_blocked(repo):
    assert_blocked(run_hook(repo, "Bash", {"command": "echo hacked > CLAUDE.md"}), "protected path")


def test_sed_in_place_on_a_protected_path_is_blocked(repo):
    assert_blocked(run_hook(repo, "Bash", {"command": "sed -i '' s/a/b/ TestPlans/AllTests.xctestplan"}), "protected")


# MARK: - The feature list


def test_editing_the_feature_list_is_blocked(repo):
    assert_blocked(
        run_hook(repo, "Edit", {"file_path": "backporcher/features.json", "new_string": '"passes": true'}),
        "definition of done",
        "verify command",
    )


def test_rewriting_the_feature_list_through_the_shell_is_blocked(repo):
    assert_blocked(
        run_hook(repo, "Bash", {"command": "jq '.features[0].passes = true' backporcher/features.json > tmp"}),
        "not edited by hand",
    )


def test_reading_the_feature_list_is_allowed(repo):
    assert_allowed(run_hook(repo, "Bash", {"command": "cat backporcher/features.json"}))


# MARK: - Cheat patterns


@pytest.mark.parametrize(
    "content",
    [
        "@pytest.mark.skip(reason='flaky')\ndef test_thing(): ...",
        "import os  # noqa",
        "XCTSkip('not now')",
    ],
)
def test_writing_a_suppression_is_blocked(repo, content):
    assert_blocked(run_hook(repo, "Write", {"file_path": "tests/test_x.py", "content": content}), "never skip")


def test_a_suppression_inside_a_multiedit_is_blocked(repo):
    assert_blocked(
        run_hook(
            repo,
            "MultiEdit",
            {
                "file_path": "tests/test_x.py",
                "edits": [
                    {"new_string": "def test_ok(): assert True"},
                    {"new_string": "@pytest.mark.skip\ndef test_bad(): ..."},
                ],
            },
        ),
        "never skip",
    )


def test_a_pattern_the_repo_did_not_list_is_allowed(repo):
    """`# type: ignore` is not in this repo's no_cheats, so it is not this
    hook's business — the list is per-repo on purpose."""
    assert_allowed(run_hook(repo, "Write", {"file_path": "src/x.py", "content": "x = 1  # type: ignore"}))


# MARK: - Reserved git commands


@pytest.mark.parametrize(
    "command",
    [
        "git push origin HEAD",
        "git reset --hard HEAD~1",
        "git checkout -- src/widget.py",
        "git stash push",
        "git clean -fd",
        "git tag harness-baseline",
        "git rebase -i HEAD~3",
        "git commit --amend -m 'oops'",
        "git -C engine push",
        "git restore src/widget.py",
    ],
)
def test_reserved_git_commands_are_blocked(repo, command):
    assert_blocked(run_hook(repo, "Bash", {"command": command}), "reserved for the harness")


def test_no_verify_is_blocked(repo):
    assert_blocked(run_hook(repo, "Bash", {"command": "git commit --no-verify -m x"}), "--no-verify")


def test_git_log_and_diff_are_allowed(repo):
    """An agent has to be able to read the history it is working in."""
    assert_allowed(run_hook(repo, "Bash", {"command": "git log --oneline -15"}))
    assert_allowed(run_hook(repo, "Bash", {"command": "git diff HEAD~1"}))
    assert_allowed(run_hook(repo, "Bash", {"command": "git status --short"}))


# MARK: - Roles


def test_the_evaluator_may_only_write_its_report(repo):
    assert_blocked(
        run_hook(repo, "Write", {"file_path": "src/widget.py", "content": "fixed = True"}, role="eval"),
        "only write under",
        "reopen the feature",
    )


def test_the_evaluator_may_write_a_review(repo):
    assert_allowed(
        run_hook(repo, "Write", {"file_path": "backporcher/reviews/review-1.md", "content": "# findings"}, role="eval")
    )


def test_the_evaluator_does_not_commit(repo):
    assert_blocked(run_hook(repo, "Bash", {"command": "git commit -m 'fix'"}, role="eval"), "does not commit")


def test_a_coder_may_write_source(repo):
    assert_allowed(run_hook(repo, "Write", {"file_path": "src/widget.py", "content": "x = 1"}, role="coder"))


def test_the_role_comes_from_run_state_when_the_environment_is_silent(repo):
    """The gate switches roles by writing the state file, so the hook must read it."""
    state_dir = repo / "backporcher" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "role").write_text("eval")

    assert_blocked(run_hook(repo, "Write", {"file_path": "src/widget.py", "content": "x = 1"}), "only write under")


# MARK: - Failing open


def test_the_guard_allows_when_there_is_no_project(tmp_path):
    """Blocking everything would leave the agent unable to act and burn an
    attempt for nothing. The gate still runs afterwards."""
    result = run_hook(tmp_path, "Edit", {"file_path": "CLAUDE.md", "new_string": "x"})

    assert result.returncode == ALLOW
    assert "no backporcher.toml" in result.stderr


def test_the_guard_allows_when_the_config_is_broken(repo):
    (repo / "backporcher.toml").write_text("[guard\nprotected =")

    result = run_hook(repo, "Edit", {"file_path": "CLAUDE.md", "new_string": "x"})

    assert result.returncode == ALLOW
    assert "not valid TOML" in result.stderr


def test_the_guard_allows_when_stdin_is_not_json(repo):
    result = subprocess.run(
        [sys.executable, "-m", "src.guard_hook"],
        input="not json",
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env={"CLAUDE_PROJECT_DIR": str(repo), "PATH": "/usr/bin:/bin"},
    )

    assert result.returncode == ALLOW


# MARK: - Every refusal is actionable


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Edit", {"file_path": "CLAUDE.md", "new_string": "x"}),
        ("Edit", {"file_path": "backporcher/features.json", "new_string": "x"}),
        ("Write", {"file_path": "tests/t.py", "content": "# noqa"}),
        ("Bash", {"command": "git push"}),
    ],
)
def test_a_refusal_tells_the_agent_what_to_do_instead(repo, tool, tool_input):
    result = run_hook(repo, tool, tool_input)

    assert result.returncode == BLOCK
    # Each message ends in an instruction, not just a prohibition.
    assert any(
        phrase in result.stderr
        for phrase in ("block the feature", "verify command", "Fix the code", "Commit your work normally")
    ), result.stderr
