"""Launch an agent that can look but not touch: the planner and the reviewer.

Read-only is enforced by what the process is *given*, not by asking: only the
Read, Glob and Grep tools exist in it. `--restricted` ignores the user's own
settings and keeps the file tools inside the working directory, and
`--strict-mcp-config` loads none of the user's MCP servers, which can hold
private data and write access that no plan or review needs. Observed
2026-12-15: such an agent could read a file, but had no Write, Bash or mcp__
tool to call.

The prompt goes in on stdin, because a large diff does not fit in an argument.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .agent_health import AgentEnvironmentError, AgentRateLimited, environment_failure, is_rate_limited
from .constants import clean_agent_env

#: No Bash: a "read-only" shell is a contradiction.
READONLY_TOOLS = ("Read", "Glob", "Grep")


class AgentAnswerError(Exception):
    """The agent ran, but did not give an answer that can be used."""


def readonly_command(model: str) -> list[str]:
    return [
        "claude",
        "-p",
        "--model",
        model,
        "--tools",
        ",".join(READONLY_TOOLS),
        "--restricted",
        "--strict-mcp-config",
    ]


def run_readonly_agent(prompt: str, *, model: str, cwd: Path, log_path: Path, timeout: int, build_command=None) -> str:
    """The agent's reply. Raises AgentEnvironmentError if it could not run at all.

    *build_command* (given the model) is injected by tests.
    """
    command = (build_command or readonly_command)(model)
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd),
            input=prompt,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            env=clean_agent_env(),
        )
    except subprocess.TimeoutExpired:
        raise AgentAnswerError(f"{model} did not finish within {timeout}s.") from None
    except OSError as e:
        raise AgentEnvironmentError(f"The agent could not be started: {e}") from None
    output = (result.stdout or "") + (result.stderr or "")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(output)
    if is_rate_limited(result.returncode, output):
        raise AgentRateLimited("The account hit a rate or usage limit.")
    problem = environment_failure(result.returncode, output)
    if problem:
        raise AgentEnvironmentError(problem)
    if result.returncode != 0:
        raise AgentAnswerError(f"{model} exited {result.returncode}: {output.strip()[-300:] or 'no output'}")
    return result.stdout


def last_json_block(reply: str) -> dict:
    """The last fenced JSON object in a reply. Raises AgentAnswerError if there is none."""
    blocks = re.findall(r"^```json\s*\n(.*?)^```", reply, flags=re.DOTALL | re.MULTILINE)
    if not blocks:
        raise AgentAnswerError("the reply had no ```json block.")
    try:
        data = json.loads(blocks[-1])
    except json.JSONDecodeError as e:
        raise AgentAnswerError(f"the reply's JSON did not parse: {e}") from None
    if not isinstance(data, dict):
        raise AgentAnswerError("the reply's JSON is not an object.")
    return data
