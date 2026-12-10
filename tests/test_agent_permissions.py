"""Tests for what an unattended agent may run, and which model judges it.

A shift with no allowlist cannot run its own tests headless and stalls on every
command interactively; a shift with no denylist can push. Both happened to the
harness this came from, so both are pinned here.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import evaluator
from src.agent_permissions import BASE_DENY, agent_permissions, gate_command_rule
from src.project_config import DEFAULT_EVALUATOR_MODEL, ProjectConfigError, parse_project_config
from src.shift import write_agent_settings


def config_from(data: dict, root: Path):
    return parse_project_config(data, root)


SWIFT_RUST_REPO = {
    "gate": {
        "build": ["cargo build", "xcodebuild -scheme App build"],
        "test": ["scripts/test-clean.sh"],
        "lint": ["swiftlint lint --strict"],
    }
}


def test_every_gate_command_can_be_run_by_the_agent(tmp_path):
    allow = agent_permissions(config_from(SWIFT_RUST_REPO, tmp_path))["allow"]
    for rule in ("Bash(cargo:*)", "Bash(xcodebuild:*)", "Bash(scripts/test-clean.sh:*)", "Bash(swiftlint:*)"):
        assert rule in allow


def test_the_inert_glue_between_commands_is_allowed(tmp_path):
    # `; echo "exit=$?"` after a test run was the single most common stall.
    allow = agent_permissions(config_from({}, tmp_path))["allow"]
    for rule in ("Bash(echo:*)", "Bash(date:*)", "Bash(sed -n:*)", "Bash(git commit:*)"):
        assert rule in allow


def test_history_moving_git_and_the_network_are_denied_in_every_repo(tmp_path):
    deny = agent_permissions(config_from({}, tmp_path))["deny"]
    for rule in ("Bash(git push:*)", "Bash(git reset:*)", "Bash(curl:*)", "WebFetch"):
        assert rule in deny


def test_a_repo_cannot_re_allow_a_denied_command(tmp_path):
    permissions = agent_permissions(config_from({"agents": {"allow": ["Bash(git push:*)"]}}, tmp_path))
    assert "Bash(git push:*)" in permissions["deny"]
    assert "Bash(git push:*)" not in permissions["allow"]


def test_a_gate_command_cannot_smuggle_in_a_denied_command(tmp_path):
    permissions = agent_permissions(config_from({"gate": {"test": ["curl -sf localhost:8080/health"]}}, tmp_path))
    assert "Bash(curl:*)" not in permissions["allow"]


def test_a_repo_can_add_its_own_tools_and_denials(tmp_path):
    data = {"agents": {"allow": ["Bash(ffprobe:*)"], "deny": ["Bash(xcrun simctl erase:*)"]}}
    permissions = agent_permissions(config_from(data, tmp_path))
    assert "Bash(ffprobe:*)" in permissions["allow"]
    assert "Bash(xcrun simctl erase:*)" in permissions["deny"]
    assert set(BASE_DENY) <= set(permissions["deny"])


def test_a_gate_command_run_through_a_shell_is_allowed_only_as_written():
    # Allowing `bash:*` would allow `bash -c "git push"`.
    assert gate_command_rule("bash scripts/ci.sh --fast") == "Bash(bash scripts/ci.sh --fast:*)"
    assert gate_command_rule("cargo test -q") == "Bash(cargo:*)"


def test_the_shift_settings_file_carries_the_permissions_and_the_guard(tmp_path):
    config = config_from(SWIFT_RUST_REPO, tmp_path)
    settings = json.loads(write_agent_settings(config, tmp_path / "state").read_text())
    assert "Bash(cargo:*)" in settings["permissions"]["allow"]
    assert "Bash(git push:*)" in settings["permissions"]["deny"]
    assert "guard_hook" in settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def test_the_evaluator_model_defaults_to_fable_and_can_be_set(tmp_path):
    assert config_from({}, tmp_path).agents.evaluator_model == DEFAULT_EVALUATOR_MODEL == "fable"
    assert config_from({"agents": {"evaluator_model": "opus"}}, tmp_path).agents.evaluator_model == "opus"


def test_an_empty_evaluator_model_is_refused(tmp_path):
    with pytest.raises(ProjectConfigError, match="evaluator_model"):
        config_from({"agents": {"evaluator_model": ""}}, tmp_path)


def test_the_evaluator_is_launched_on_its_own_model_not_the_coder_ceiling(tmp_path):
    config = config_from({"agents": {"model_ceil": "sonnet", "evaluator_model": "fable"}}, tmp_path)
    launched_with = {}

    def build_command(prompt, model, settings_path):
        launched_with["model"] = model
        launched_with["settings"] = settings_path
        return [sys.executable, "-c", "print('ok')"]

    state = SimpleNamespace(state_dir=tmp_path / "state")
    result = evaluator._launch(config, state, "review", "claude", build_command, timeout=30)

    assert result.exit_code == 0
    assert launched_with["model"] == "fable"
    assert "permissions" in json.loads(Path(launched_with["settings"]).read_text())
