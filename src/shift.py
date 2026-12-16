"""Running one coding shift: build the prompt, launch the agent, settle up.

Separated from the orchestrator loop so the loop reads as a loop. Everything
about *what the agent is told* lives here, because that is the part worth
reviewing on its own.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .agent_health import environment_failure, is_rate_limited
from .agent_permissions import agent_permissions
from .constants import clean_agent_env
from .feature_model import Feature
from .project_config import ProjectConfig
from .prompts import SHIFT_PROMPT_TEMPLATE
from .run_state import ROLE_CODER

log = logging.getLogger("backporcher.shift")

#: The shift log each agent appends to, beside the feature list. The relay only
#: works because each shift tells the next one what it found.
PROGRESS_FILENAME = "progress.md"

#: How much of the previous failures to show. All of them, up to a point: the
#: harness found "do something different this time" only lands when the agent
#: can see what was already tried.
MAX_FAILURE_CHARS = 4000

#: A shift's own ceiling. Separate from the gate's, and from the whole run's.
DEFAULT_SHIFT_TIMEOUT_SECONDS = 3600


@dataclass
class ShiftResult:
    """What happened while the agent was running — not whether it was any good.

    The gate decides that. This only reports what the process did.
    """

    feature_id: str
    model: str
    agent: str
    exit_code: int
    duration_seconds: float
    blocked_reason: str = ""
    output_tail: str = ""
    #: Set when the agent could not run at all (sign-in, usage limit). Such a
    #: shift is never judged; see src/agent_health.py.
    environment_problem: str | None = None
    #: The environment problem is a usage or rate limit, which passes by itself.
    rate_limited: bool = False

    @property
    def ran_cleanly(self) -> bool:
        return self.exit_code == 0

    @property
    def self_reported_blocked(self) -> bool:
        return bool(self.blocked_reason)


def progress_path(config: ProjectConfig) -> Path:
    return config.features_path.parent / PROGRESS_FILENAME


def _gate_command_lines(config: ProjectConfig) -> str:
    if config.gate.is_empty:
        return (
            "   (This project has no gate commands configured, so nothing will\n"
            "   independently check your work beyond the feature's own verify\n"
            "   command. Be correspondingly careful.)"
        )
    return "\n".join(f"   - {command}" for _stage, command in config.gate.all_commands())


def _failure_section(previous_failures: str, attempt: int, max_attempts: int) -> str:
    """What earlier shifts on this feature got wrong.

    The harness put this in front of the agent deliberately and prominently: an
    agent that cannot see the previous attempt reliably repeats it.
    """
    if not previous_failures.strip():
        return ""
    return (
        f"## Previous attempts on this feature failed — read this before starting\n\n"
        f"This is attempt {attempt} of {max_attempts}. Earlier shifts were rejected for the\n"
        f"reasons below. Do something DIFFERENT; repeating the last approach wastes the\n"
        f"attempt and the feature gets blocked.\n\n"
        f"```\n{previous_failures.strip()[-MAX_FAILURE_CHARS:]}\n```\n\n"
    )


def build_shift_prompt(
    feature: Feature,
    config: ProjectConfig,
    *,
    attempt: int,
    previous_failures: str = "",
    project_context: str = "",
    learnings_section: str = "",
    navigation_section: str = "",
) -> str:
    """The whole of what one shift is told."""
    return SHIFT_PROMPT_TEMPLATE.format(
        project_name=config.name,
        project_context=f"## Project context\n\n{project_context}\n\n" if project_context else "",
        learnings_section=learnings_section or "",
        navigation_section=navigation_section or "",
        failure_section=_failure_section(previous_failures, attempt, config.features.max_attempts),
        feature_id=feature.id,
        feature_title=feature.title,
        feature_behavior=feature.behavior,
        feature_verify=(
            feature.verify
            if feature.verify
            else "(none — this feature has no verify of its own, so the project gate is the only check)"
        ),
        gate_commands=_gate_command_lines(config),
        progress_file=str(progress_path(config).relative_to(config.root)),
    )


def write_agent_settings(config: ProjectConfig, state_dir: Path) -> Path:
    """Write the Claude Code settings every agent of this repo runs under.

    The permission lists decide what runs without a prompt (src/agent_permissions.py);
    the hook installs the integrity guard.

    The hook runs as a module of this package, so it needs `backporcher` to be
    importable — which it is, because the orchestrator launching the agent was
    itself started from the installed package.
    """
    settings = {
        "permissions": agent_permissions(config),
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{_python_executable()} -m src.guard_hook",
                        }
                    ],
                }
            ]
        },
    }
    path = state_dir / "agent-settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings, indent=2) + "\n")
    return path


def _python_executable() -> str:
    import sys  # noqa: PLC0415

    return sys.executable


def _extract_blocked_reason(output: str) -> str:
    """The agent's own "I cannot do this" signal.

    A shift that blocks itself is a success of a kind — it noticed the spec was
    wrong instead of guessing — so it must not be confused with a crash.
    """
    for line in reversed(output.splitlines()):
        stripped = line.strip().strip("\"'` ")
        if stripped.upper().startswith("BLOCKED:"):
            return stripped[len("BLOCKED:") :].strip()
    return ""


def run_shift(
    feature: Feature,
    config: ProjectConfig,
    *,
    prompt: str,
    model: str,
    state_dir: Path,
    agent_name: str = "claude",
    build_command=None,
    timeout: int = DEFAULT_SHIFT_TIMEOUT_SECONDS,
    log_path: Path | None = None,
) -> ShiftResult:
    """Launch the agent for one feature and wait.

    *build_command* is injected so a backend (or a test) can decide the argv.
    Defaults to Claude Code with the integrity guard installed.
    """
    settings_path = write_agent_settings(config, state_dir)

    if build_command is None:
        command = [
            "claude",
            "-p",
            "--model",
            model,
            "--settings",
            str(settings_path),
            "--permission-mode",
            "acceptEdits",
            prompt,
        ]
    else:
        command = build_command(prompt, model, settings_path)

    env = clean_agent_env()
    # The guard reads this to decide what the agent is allowed to write, and
    # falls back to the state file if it is absent.
    env["BACKPORCHER_ROLE"] = ROLE_CODER
    env["CLAUDE_PROJECT_DIR"] = str(config.root)

    log.info("Shift %s: launching %s on %s", feature.id, agent_name, model)
    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            cwd=str(config.root),
            # Else the CLI waits 3s for piped input before every shift.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        exit_code = result.returncode
        output = (result.stdout or "") + (result.stderr or "")
    except subprocess.TimeoutExpired as e:
        exit_code = -1
        output = (e.stdout or "") if isinstance(e.stdout, str) else ""
        output += f"\nagent timed out after {timeout}s"
    except OSError as e:
        exit_code = -1
        output = f"could not launch {agent_name}: {e}"

    duration = time.monotonic() - started

    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        # 0o640: the log can hold whatever the agent printed.
        descriptor = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
        with os.fdopen(descriptor, "w") as handle:
            handle.write(output)

    return ShiftResult(
        feature_id=feature.id,
        model=model,
        agent=agent_name,
        exit_code=exit_code,
        duration_seconds=duration,
        blocked_reason=_extract_blocked_reason(output),
        output_tail=output[-2000:],
        environment_problem=environment_failure(exit_code, output)
        or ("The account hit a rate or usage limit." if is_rate_limited(exit_code, output) else None),
        rate_limited=is_rate_limited(exit_code, output),
    )
