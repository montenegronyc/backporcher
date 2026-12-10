"""Tests for telling "the agent could not run" apart from "the agent's work failed"."""

import os
import stat
from pathlib import Path

from src.agent_health import check_claude_signed_in, environment_failure

SIGNED_OUT = "Failed to authenticate: OAuth session expired and could not be refreshed"


def test_an_expired_sign_in_is_an_environment_failure():
    problem = environment_failure(1, f"{SIGNED_OUT}\nsome warning\n")
    assert problem is not None
    assert "claude auth login" in problem


def test_a_clean_exit_is_never_an_environment_failure_even_if_it_mentions_auth():
    # A feature about authentication will print these words while succeeding.
    assert environment_failure(0, SIGNED_OUT) is None


def test_an_ordinary_failed_shift_is_left_for_the_gate_to_judge():
    assert environment_failure(1, "AssertionError: expected 25 fps, got 23.976") is None


def fake_claude(tmp_path: Path, stdout: str, exit_code: int) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(f"#!/bin/sh\ncat <<'EOF'\n{stdout}\nEOF\nexit {exit_code}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}


def test_a_signed_out_cli_is_reported_with_the_fix(tmp_path):
    env = fake_claude(tmp_path, '{"loggedIn": false, "authMethod": "none"}', 1)
    problem = check_claude_signed_in(env)
    assert problem is not None
    assert "setup-token" in problem


def test_a_signed_in_cli_passes(tmp_path):
    env = fake_claude(tmp_path, '{"loggedIn": true, "authMethod": "claude.ai"}', 0)
    assert check_claude_signed_in(env) is None


def test_a_missing_cli_is_reported_rather_than_crashing(tmp_path):
    assert "not on PATH" in check_claude_signed_in({"PATH": str(tmp_path)})
