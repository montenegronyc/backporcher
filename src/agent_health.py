"""Is the agent able to work at all? Separate from whether its work is good.

A shift can fail because the work was wrong, which the gate judges, or because
the agent never ran: its sign-in expired, the account hit a usage limit, the
binary is missing. The second kind must never be judged. Treated as a NO-OP it
charges the feature an attempt and counts towards the stall limit, so an expired
sign-in at 2 a.m. quietly marks every feature as "tried and failed" until the
run stalls out — found on the first real run on a fresh repo (2026-12-10), when
the CLI's OAuth session had lapsed and four shifts would have burned that way.

So: check before the run starts, and if it happens mid-run anyway, refund the
attempt and stop loudly. The run is resumable; the attempts are not.
"""

from __future__ import annotations

import json
import subprocess
import tempfile

#: Output fragments that mean the agent could not run, and what to do about it.
#: Lowercased; matched as substrings of the agent's whole output, and only when
#: it exited non-zero, so a feature *about* authentication cannot trip them.
ENVIRONMENT_FAILURES: tuple[tuple[str, str], ...] = (
    ("failed to authenticate", "The agent CLI is not signed in."),
    ("oauth session expired", "The agent CLI's sign-in has expired."),
    ("invalid api key", "The agent CLI's API key was rejected."),
    ("usage limit reached", "The account hit its usage limit."),
    ("credit balance is too low", "The account is out of credit."),
)

#: Output fragments that mean the account is *temporarily* out of capacity: a
#: usage window, a rate limit, an overloaded API. Unlike a sign-in failure this
#: passes by itself, so a parallel run backs off instead of stopping.
#:
#: Not observed from a real limit yet. These are the CLI's and the API's
#: documented wording ("usage limit reached", `rate_limit_error`,
#: `overloaded_error`); when a real limit is hit, record its exact text here.
RATE_LIMIT_FRAGMENTS: tuple[str, ...] = (
    "usage limit reached",
    "rate limit",
    "rate_limit_error",
    "overloaded_error",
)

#: How to fix a sign-in for an unattended run. `setup-token` issues a
#: long-lived token, which is what a run that outlives a login session needs.
SIGN_IN_ADVICE = "Run `claude auth login` (or `claude setup-token` for unattended runs), then start the run again."

#: Seconds to wait for `claude auth status`. It reads local files; anything
#: slower means the CLI itself is wedged.
AUTH_STATUS_TIMEOUT_SECONDS = 30

#: The cheapest request that proves the sign-in works. `auth status` only says
#: a token is *set*: a revoked one still reads `loggedIn: true` (seen
#: 2026-12-10), and the run would discover it one shift later.
PROBE_MODEL = "haiku"
PROBE_PROMPT = "Reply with the single word: ready"
#: A round trip, not a read: allow for a cold start and a slow network.
PROBE_TIMEOUT_SECONDS = 120


class AgentEnvironmentError(Exception):
    """The agent could not run. Stop the run; do not judge the shift."""


class AgentRateLimited(AgentEnvironmentError):
    """Temporarily out of capacity: wait and ask again, unless it keeps happening."""


def is_rate_limited(exit_code: int, output: str) -> bool:
    """True when the agent stopped because the account is temporarily out of capacity."""
    if exit_code == 0:
        return False
    lowered = output.lower()
    return any(fragment in lowered for fragment in RATE_LIMIT_FRAGMENTS)


def environment_failure(exit_code: int, output: str) -> str | None:
    """Why the agent could not run, or None if it ran (well or badly)."""
    if exit_code == 0:
        return None
    lowered = output.lower()
    for fragment, meaning in ENVIRONMENT_FAILURES:
        if fragment in lowered:
            return f"{meaning} {SIGN_IN_ADVICE}"
    if "could not launch" in lowered:
        return f"The agent could not be started: {output.strip().splitlines()[-1]}"
    return None


def check_claude_ready(env: dict[str, str]) -> str | None:
    """None if `claude` is signed in AND can answer a request, else why not."""
    return check_claude_signed_in(env) or check_claude_answers(env)


def check_claude_answers(env: dict[str, str], model: str = PROBE_MODEL) -> str | None:
    """Send one tiny real request to *model*. None if it is answered.

    Run from an empty directory, so the probe loads no project's CLAUDE.md,
    hooks or settings: it costs a few tokens and tests only the sign-in.
    """
    with tempfile.TemporaryDirectory(prefix="backporcher-probe-") as empty_dir:
        try:
            result = subprocess.run(
                ["claude", "-p", "--model", model, PROBE_PROMPT],
                cwd=empty_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            return "The `claude` CLI is not on PATH."
        except subprocess.TimeoutExpired:
            return f"A one-word test request to `claude` ({model}) got no answer within {PROBE_TIMEOUT_SECONDS}s."
    if result.returncode == 0:
        return None
    output = (result.stdout or "") + (result.stderr or "")
    return environment_failure(result.returncode, output) or (
        f"A one-word test request to `claude` ({model}) failed (exit {result.returncode}): "
        f"{output.strip().splitlines()[-1] if output.strip() else 'no output'}"
    )


def check_claude_signed_in(env: dict[str, str]) -> str | None:
    """None if `claude` reports a sign-in, else why not and what to do."""
    try:
        result = subprocess.run(
            ["claude", "auth", "status"],
            env=env,
            capture_output=True,
            text=True,
            timeout=AUTH_STATUS_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        return "The `claude` CLI is not on PATH."
    except subprocess.TimeoutExpired:
        return f"`claude auth status` did not answer within {AUTH_STATUS_TIMEOUT_SECONDS}s."
    try:
        logged_in = bool(json.loads(result.stdout).get("loggedIn"))
    except (json.JSONDecodeError, AttributeError):
        logged_in = result.returncode == 0
    if logged_in:
        return None
    return f"The `claude` CLI is not signed in. {SIGN_IN_ADVICE}"
