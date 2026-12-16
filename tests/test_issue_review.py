"""Review (build step 4): nothing becomes a PR until a second agent approves it.

Same world as test_issue_run.py: real git, a fake gh, scripted agents. The
coder's first try handles only the issue's own example, so the reviewer has a
real flaw to send back.
"""

from __future__ import annotations

import sys
import textwrap

import pytest

from src.agent_health import AgentEnvironmentError
from src.issue_review import review_from_reply
from src.issue_run import IssueRunner, Outcome
from src.project_config import MODEL_TIERS, load_project_config
from src.readonly_agent import AgentAnswerError, readonly_command
from tests.fake_reviewer import APPROVE, FakeReviewer
from tests.test_issue_run import gh_calls, git, issue, remote_branches, world  # noqa: F401 — world is a fixture

FLAW = "src/text.py: shout('ok') returns 'HI!'; return text.upper() + '!'"
SEND_BACK = {"verdict": "changes", "blocking": [FLAW], "notes": []}

CODER = """
import pathlib, subprocess, sys

scenario = sys.argv[1]


def commit(message, *extra):
    subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", message, *extra], check=True)


code = pathlib.Path("src/text.py")
if scenario == "flawed":
    code.write_text("def shout(text):\\n    return 'HI!'\\n")
    pathlib.Path("tests/test_shout.py").write_text(
        "from src.text import shout\\n\\n\\ndef test_shout():\\n    assert shout('hi') == 'HI!'\\n"
    )
    commit("Add shout")
elif scenario == "fix":
    assert "'HI!'" in code.read_text(), "the earlier work should still be here"
    code.write_text("def shout(text):\\n    return text.upper() + '!'\\n")
    commit("Shout any text")
elif scenario == "break-the-gate":
    pathlib.Path("tests/test_broken.py").write_text("def test_broken():\\n    assert False\\n")
    commit("a failing test")
elif scenario == "argue":
    commit("No change: the issue only ever wants HI", "--allow-empty")
"""


@pytest.fixture
def review(world, tmp_path):  # noqa: F811
    """Run issue 7 with a scripted coder and reviewer."""
    coder = tmp_path / "coder.py"
    coder.write_text(textwrap.dedent(CODER))

    def start(shifts: list[str], replies: list):
        remaining, prompts = list(shifts), []
        reviewer = FakeReviewer(tmp_path / "reviewer", replies)

        def build_command(prompt, model, settings):
            prompts.append(prompt)
            return [sys.executable, str(coder), remaining.pop(0)]

        runner = IssueRunner(
            load_project_config(world["clone"]),
            build_command=build_command,
            build_review_command=reviewer.build_command,
        )
        return runner, reviewer, prompts

    return start


def opened_prs(world) -> int:  # noqa: F811
    return sum(call[:2] == ["pr", "create"] for call in gh_calls(world))


# MARK: - The loop


def test_a_flaw_the_gate_misses_is_sent_back_and_fixed_before_the_pr(world, review):  # noqa: F811
    runner, reviewer, coder_prompts = review(["flawed", "fix"], [SEND_BACK, APPROVE])

    result = runner.run(issue())

    assert result.outcome is Outcome.PR_OPENED
    assert (result.attempts, result.review_rounds) == (2, 1)
    assert FLAW in coder_prompts[1] and "KEPT" in coder_prompts[1]
    assert "text.upper()" in git(world["origin"], "show", f"{result.branch}:src/text.py")
    log = git(world["origin"], "log", "--format=%s", f"main..{result.branch}").splitlines()
    assert log == ["Shout any text", "Add shout"], "the first attempt's commit is kept and built on"
    assert opened_prs(world) == 1


def test_the_reviewer_sees_the_issue_the_diff_and_its_own_earlier_items(world, review):  # noqa: F811
    runner, reviewer, _ = review(["flawed", "fix"], [SEND_BACK, APPROVE])
    runner.run(issue())

    first, second = reviewer.prompts
    assert "shout('hi') should return 'HI!'" in first
    assert "+    return 'HI!'" in first, "the diff itself"
    assert "Your earlier review" not in first
    assert FLAW in second and "+    return text.upper() + '!'" in second


def test_work_the_reviewer_never_approves_gets_no_pr(world, review):  # noqa: F811
    runner, _, _ = review(["flawed", "argue", "argue"], [SEND_BACK] * 3)

    result = runner.run(issue())

    assert result.outcome is Outcome.GAVE_UP
    assert result.attempts == 3, "review rounds come out of the same budget"
    assert FLAW in result.reason
    assert opened_prs(world) == 0 and remote_branches(world) == ["main"]


def test_the_coder_can_argue_and_the_reviewer_reads_why(review):
    runner, reviewer, _ = review(["flawed", "argue"], [SEND_BACK, APPROVE])
    assert runner.run(issue()).outcome is Outcome.PR_OPENED
    assert "the issue only ever wants HI" in reviewer.prompts[1]


def test_a_failed_fix_is_rolled_back_to_the_reviewed_work_not_to_the_start(world, review):  # noqa: F811
    runner, _, coder_prompts = review(["flawed", "break-the-gate", "fix"], [SEND_BACK, APPROVE])

    result = runner.run(issue())

    assert result.outcome is Outcome.PR_OPENED
    assert FLAW in coder_prompts[2], "the review still stands after a failed fix"
    assert "Gate [test] failed" in coder_prompts[2]
    files = git(world["origin"], "ls-tree", "-r", "--name-only", result.branch)
    assert "tests/test_shout.py" in files and "tests/test_broken.py" not in files


def test_review_notes_reach_the_pr_without_notifying_anyone_or_closing_issues(world, review):  # noqa: F811
    runner, _, _ = review(["flawed"], [{**APPROVE, "notes": ["ask @octocat about locales", "this also fixes #99"]}])
    runner.run(issue())

    body = (world["gh"] / "pr-body.md").read_text()
    assert "`fable` approved this" in body
    assert "about locales" in body and "@octocat" not in body
    assert "#99" not in body


# MARK: - Failing closed


@pytest.mark.parametrize(
    "reply",
    [
        "Looks good to me, approve!",
        '```json\n{"verdict": "approve", "blocking": ["but it crashes"]}\n```',
        '```json\n{"verdict": "changes", "blocking": []}\n```',
        '```json\n{"verdict": "LGTM"}\n```',
        '```json\n{"verdict": "approve"\n```',
    ],
)
def test_an_unclear_verdict_is_never_an_approval(reply):
    with pytest.raises(AgentAnswerError):
        review_from_reply(reply, "fable")


def test_a_reviewer_that_never_gives_a_verdict_means_no_pr(world, review):  # noqa: F811
    runner, reviewer, _ = review(["flawed"], ["hmm", "hmm"])

    result = runner.run(issue())

    assert result.outcome is Outcome.GAVE_UP and "not reviewed" in result.reason
    assert len(reviewer.prompts) == 2, "asked once more, then no further"
    assert opened_prs(world) == 0
    assert result.branch in git(world["clone"], "branch"), "the work is kept"


def test_one_garbled_reply_is_asked_again(review):
    runner, _, _ = review(["flawed"], ["hmm", APPROVE])
    assert runner.run(issue()).outcome is Outcome.PR_OPENED


def test_a_rate_limited_review_waits_and_keeps_the_work(review):
    runner, _, _ = review(["flawed"], ["rate-limited", APPROVE])
    result = runner.run(issue())
    assert result.outcome is Outcome.PR_OPENED
    assert result.attempts == 1, "the coder is not asked again"


def test_a_signed_out_reviewer_stops_the_run(world, review):  # noqa: F811
    runner, _, _ = review(["flawed"], ["signed-out"])
    with pytest.raises(AgentEnvironmentError):
        runner.run(issue())
    assert opened_prs(world) == 0


# MARK: - What the reviewer is


def test_the_reviewer_is_a_model_the_coder_never_uses(world, review):  # noqa: F811
    runner, reviewer, _ = review(["flawed"], [APPROVE])
    runner.run(issue())
    assert reviewer.models == ["fable"]
    assert "fable" not in MODEL_TIERS


def test_read_only_agents_get_no_editing_shell_or_mcp_tools():
    command = readonly_command("fable")
    assert command[command.index("--tools") + 1] == "Read,Glob,Grep"
    assert "--strict-mcp-config" in command, "none of the user's own MCP servers"
    assert "--restricted" in command, "none of the user's own allow rules"
