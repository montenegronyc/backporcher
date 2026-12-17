"""Tests for telling "the agent could not run" apart from "the agent's work failed"."""

import os
import stat
from pathlib import Path

from src.agent_health import check_claude_ready, check_claude_signed_in, environment_failure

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


def fake_cli(tmp_path: Path, status_json: str, probe_output: str, probe_exit: int) -> dict[str, str]:
    """A `claude` that answers `auth status` and `-p` separately."""
    bin_dir = tmp_path / "cli"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "auth" ]; then\n'
        f"  echo '{status_json}'\n"
        "  exit 0\n"
        "fi\n"
        f"echo '{probe_output}'\n"
        f"exit {probe_exit}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin"}


def test_a_revoked_token_that_still_reads_signed_in_is_caught_by_the_probe(tmp_path):
    # Exactly 2026-12-10: `auth status` said loggedIn true; the request failed.
    env = fake_cli(tmp_path, '{"loggedIn": true, "authMethod": "oauth_token"}', SIGNED_OUT, 1)
    assert check_claude_signed_in(env) is None
    problem = check_claude_ready(env)
    assert problem is not None
    assert "setup-token" in problem


def test_a_working_sign_in_passes_the_probe(tmp_path):
    env = fake_cli(tmp_path, '{"loggedIn": true}', "ready", 0)
    assert check_claude_ready(env) is None


def test_an_unrecognised_probe_failure_still_stops_the_run_with_what_it_said(tmp_path):
    env = fake_cli(tmp_path, '{"loggedIn": true}', "something new went wrong", 2)
    problem = check_claude_ready(env)
    assert problem is not None
    assert "something new went wrong" in problem
