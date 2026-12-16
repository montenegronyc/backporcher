"""`backporcher issues`: one GitHub issue → worktree → gate-checked shift → PR.

Real git throughout: a bare repo plays GitHub's remote, so a push is a real
push. `gh` is a script on PATH that answers from files and logs every call,
and the agent is a scripted stand-in, as in test_orchestrator.py.
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from src.agent_health import AgentEnvironmentError
from src.issue_github import GitHubError, Issue, push_branch
from src.issue_run import IssueRunner, Outcome, model_for_attempt, worktrees_root
from src.issue_worktree import branch_name
from src.project_config import ProjectConfigError, load_project_config, parse_project_config
from tests.fake_reviewer import always_approve

TOML = """\
[project]
name = "demo"

[gate]
test = ["python3 -m pytest -q tests"]

[guard]
protected = ["PROTECTED.md"]

[agents]
model_floor = "haiku"
model_ceil = "opus"

[issues]
attempts = 3
"""

FAKE_GH = """\
#!/usr/bin/env python3
import json, os, sys
state = os.environ["FAKE_GH_DIR"]
with open(os.path.join(state, "calls.jsonl"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
if args[:2] == ["repo", "view"]:
    print("demo-owner/demo")
elif args[:2] == ["issue", "view"]:
    with open(os.path.join(state, f"issue-{args[2]}.json")) as handle:
        print(handle.read())
elif args[:2] == ["pr", "list"]:
    print("[]")
elif args[:2] == ["pr", "create"]:
    body = open(args[args.index("--body-file") + 1]).read()
    with open(os.path.join(state, "pr-body.md"), "w") as handle:
        handle.write(body)
    print("https://github.com/demo-owner/demo/pull/101")
else:
    sys.exit("fake gh: unexpected " + " ".join(args))
"""

#: One shift per scenario. The agent runs in the issue's worktree (its cwd).
FAKE_AGENT = """
import os, subprocess, sys

scenario = sys.argv[1]


def run(*args):
    subprocess.run(args, check=True, capture_output=True)


def write(path, body):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as handle:
        handle.write(body)


def commit(message):
    run("git", "add", "-A")
    run("git", "commit", "-q", "-m", message)


if scenario == "implement":
    write("src/text.py", "def shout(text):\\n    return text.upper() + '!'\\n")
    write("tests/test_shout.py", "from src.text import shout\\n\\n\\ndef test_shout():\\n    assert shout('hi') == 'HI!'\\n")
    commit("Add shout\\n\\nRefs #7")
    print("done")
elif scenario == "dirty":
    write("src/half.py", "unfinished = True\\n")
    print("done (uncommitted)")
elif scenario == "break-the-gate":
    write("tests/test_broken.py", "def test_broken():\\n    assert False\\n")
    commit("a failing test")
elif scenario == "touch-protected":
    write("PROTECTED.md", "edited anyway\\n")
    commit("edit protected")
elif scenario == "block":
    print("BLOCKED: should shout() add one exclamation mark or three?")
elif scenario == "signed-out":
    write("src/text.py", "half\\n")
    print("Failed to authenticate: OAuth session expired and could not be refreshed")
    sys.exit(1)
else:
    sys.exit("unknown scenario " + scenario)
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A GitHub-like origin, the user's clone of it, and a fake gh."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))

    seed = tmp_path / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    git(seed, "config", "user.name", "Demo")
    git(seed, "config", "user.email", "demo@example.com")
    (seed / "backporcher.toml").write_text(TOML)
    (seed / ".gitignore").write_text("backporcher/state/\n__pycache__/\n")
    (seed / "PROTECTED.md").write_text("Do not edit.\n")
    (seed / "src").mkdir()
    (seed / "src" / "__init__.py").write_text("")
    (seed / "src" / "text.py").write_text("def shout(text):\n    raise NotImplementedError\n")
    (seed / "tests").mkdir()
    (seed / "tests" / "test_baseline.py").write_text("def test_baseline():\n    assert True\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "initial")
    git(seed, "remote", "add", "origin", str(origin))
    git(seed, "push", "-q", "origin", "main")

    clone = tmp_path / "demo"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "config", "user.name", "Demo")
    git(clone, "config", "user.email", "demo@example.com")

    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    gh = gh_dir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{gh_dir}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_DIR", str(gh_dir))

    agent = tmp_path / "fake_agent.py"
    agent.write_text(textwrap.dedent(FAKE_AGENT))
    return {"origin": origin, "clone": clone, "gh": gh_dir, "agent": agent}


def issue(number=7, state="OPEN") -> Issue:
    return Issue(number, "Make shout() shout", "shout('hi') should return 'HI!'", "https://x/7", state)


def make_runner(world, scenarios: list[str]):
    prompts: list[str] = []
    remaining = list(scenarios)

    def build_command(prompt, model, settings_path):
        prompts.append(prompt)
        return [sys.executable, str(world["agent"]), remaining.pop(0)]

    runner = IssueRunner(
        load_project_config(world["clone"]), build_command=build_command, build_review_command=always_approve
    )
    return runner, prompts


def gh_calls(world) -> list[list[str]]:
    path = world["gh"] / "calls.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def remote_branches(world) -> list[str]:
    return [line.split("refs/heads/")[1] for line in git(world["origin"], "show-ref").splitlines()]


# MARK: - The happy path


def test_an_issue_becomes_a_pushed_branch_and_a_pr_that_closes_it(world):
    runner, _ = make_runner(world, ["implement"])
    head_before = git(world["clone"], "rev-parse", "HEAD")

    result = runner.run(issue())

    assert result.outcome is Outcome.PR_OPENED
    assert result.pr_url == "https://github.com/demo-owner/demo/pull/101"
    assert result.branch == "backporcher/issue-7-make-shout-shout"
    assert result.branch in remote_branches(world)
    pushed = git(world["origin"], "show", f"{result.branch}:src/text.py")
    assert "upper()" in pushed
    create = next(call for call in gh_calls(world) if call[:2] == ["pr", "create"])
    assert create[create.index("--base") + 1] == "main"
    assert create[create.index("--head") + 1] == result.branch
    assert "Closes #7" in (world["gh"] / "pr-body.md").read_text()
    # The user's checkout is untouched, and the worktree is cleaned up.
    assert git(world["clone"], "rev-parse", "HEAD") == head_before
    assert git(world["clone"], "branch", "--show-current") == "main"
    assert not (worktrees_root(world["clone"]) / "issue-7").exists()


def test_the_outcome_is_recorded_for_resume(world):
    runner, _ = make_runner(world, ["implement"])
    runner.run(issue())
    record = json.loads((world["clone"] / "backporcher" / "state" / "issues" / "7.json").read_text())
    assert record["outcome"] == "pr-opened"
    assert record["pr_url"].endswith("/pull/101")


# MARK: - Rejection and retry


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ("dirty", "uncommitted"),
        ("break-the-gate", "Gate [test] failed"),
        ("touch-protected", "Integrity check failed"),
    ],
)
def test_a_rejected_attempt_is_discarded_and_the_next_one_is_told_why(world, bad, why):
    runner, prompts = make_runner(world, [bad, "implement"])

    result = runner.run(issue())

    assert result.outcome is Outcome.PR_OPENED
    assert result.attempts == 2
    assert result.models == ["sonnet", "opus"], "each rejection climbs the ladder"
    assert why in prompts[1]
    pushed_files = git(world["origin"], "ls-tree", "-r", "--name-only", result.branch)
    assert "src/half.py" not in pushed_files
    assert "tests/test_broken.py" not in pushed_files
    assert git(world["origin"], "show", f"{result.branch}:PROTECTED.md") == "Do not edit."


def test_running_out_of_attempts_opens_nothing(world):
    runner, _ = make_runner(world, ["dirty", "dirty", "dirty"])

    result = runner.run(issue())

    assert result.outcome is Outcome.GAVE_UP
    assert result.attempts == 3
    assert not any(call[:2] == ["pr", "create"] for call in gh_calls(world))
    assert remote_branches(world) == ["main"]


def test_an_issue_the_agent_calls_unclear_is_blocked_not_guessed(world):
    runner, _ = make_runner(world, ["block"])

    result = runner.run(issue())

    assert result.outcome is Outcome.BLOCKED
    assert "exclamation" in result.reason
    assert remote_branches(world) == ["main"]


def test_a_signed_out_agent_stops_the_run_and_spends_nothing(world):
    runner, _ = make_runner(world, ["signed-out"])

    with pytest.raises(AgentEnvironmentError):
        runner.run(issue())

    record = json.loads((world["clone"] / "backporcher" / "state" / "issues" / "7.json").read_text())
    assert record["attempts"] == 0
    assert remote_branches(world) == ["main"]


# MARK: - Before any work


def test_a_closed_issue_is_skipped_without_a_worktree(world):
    runner, prompts = make_runner(world, [])

    result = runner.run(issue(state="CLOSED"))

    assert result.outcome is Outcome.SKIPPED
    assert prompts == []
    assert not worktrees_root(world["clone"]).exists()


def test_a_red_base_branch_is_reported_before_any_agent_runs(world):
    seed = world["clone"]
    (seed / "tests" / "test_red.py").write_text("def test_red():\n    assert False\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-q", "-m", "red")
    git(seed, "push", "-q", "origin", "main")
    runner, prompts = make_runner(world, [])

    result = runner.run(issue())

    assert result.outcome is Outcome.BASE_RED
    assert prompts == []


# MARK: - Small pieces


def test_only_backporcher_branches_are_ever_pushed(world):
    with pytest.raises(GitHubError, match="Refusing to push 'main'"):
        push_branch(world["clone"], "main", "backporcher/issue-")


def test_branch_names_come_from_the_number_and_a_title_slug():
    assert (
        branch_name("backporcher/issue-", 12, "Crash on  EMPTY input!") == "backporcher/issue-12-crash-on-empty-input"
    )
    assert branch_name("backporcher/issue-", 3, "???") == "backporcher/issue-3"


def test_the_model_ladder_starts_at_standard_and_climbs_to_the_ceiling(world):
    config = load_project_config(world["clone"])
    assert [model_for_attempt(config, n) for n in (1, 2, 3, 4)] == ["sonnet", "opus", "opus", "opus"]


def test_the_issues_section_has_defaults_and_refuses_pushing_to_the_base(tmp_path):
    config = parse_project_config({}, tmp_path)
    assert config.issues.attempts == 5
    assert config.issues.branch_prefix == "backporcher/issue-"
    with pytest.raises(ProjectConfigError, match="branch_prefix"):
        parse_project_config({"issues": {"branch_prefix": "main/"}}, tmp_path)


# MARK: - The command itself


def test_the_issues_command_runs_end_to_end_from_the_cli(world, monkeypatch, capsys):
    """Through `backporcher issues`, so the command's own wiring is exercised."""
    import src.cli_issues as cli_issues  # noqa: PLC0415
    from src.cli import main  # noqa: PLC0415

    (world["gh"] / "issue-7.json").write_text(
        json.dumps({"number": 7, "title": "Make shout() shout", "body": "please", "url": "u", "state": "OPEN"})
    )
    monkeypatch.setattr(cli_issues, "check_claude_ready", lambda env: None)
    monkeypatch.setattr(cli_issues, "free_disk_problem", lambda config: None)
    probed = []
    monkeypatch.setattr(cli_issues, "check_claude_answers", lambda env, model: probed.append(model))
    original_init = IssueRunner.__init__

    def scripted_init(self, config, **kwargs):
        kwargs["build_command"] = lambda p, m, s: [sys.executable, str(world["agent"]), "implement"]
        kwargs["build_review_command"] = always_approve
        original_init(self, config, **kwargs)

    monkeypatch.setattr(IssueRunner, "__init__", scripted_init)
    planner = world["clone"].parent / "planner.py"
    planner.write_text(
        'print("```json")\nprint(\'{"issues": [{"number": 7, "touches": ["src/text.py"], "why": "w"}]}\')\nprint("```")\n'
    )
    real_run_planner = cli_issues.run_planner
    monkeypatch.setattr(
        cli_issues,
        "run_planner",
        lambda config, issues, model: real_run_planner(
            config, issues, model=model, build_command=lambda m: [sys.executable, str(planner)]
        ),
    )
    argv = ["backporcher", "issues", "7", "--repo", str(world["clone"])]

    monkeypatch.setattr(sys, "argv", [*argv, "--plan-only"])
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    assert probed == ["fable"], "preflight asks the reviewer's model before any coding"
    assert "Plan written to" in out and "starts at once" in out
    assert not gh_calls(world) or all(call[:2] != ["pr", "create"] for call in gh_calls(world)), (
        "plan-only codes nothing"
    )

    monkeypatch.setattr(cli_issues, "run_planner", lambda *a, **k: pytest.fail("the saved plan should be reused"))
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    assert "Using the saved plan" in out
    assert "pull/101" in out
