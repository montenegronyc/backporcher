"""The adversarial evaluator: is a passing feature actually built?

The gate answers "do the tests pass". It cannot answer "do the tests test
anything" — a tautological assertion, a mock of the thing under test, or a
filter that matched zero tests all pass a gate cleanly. That gap is what this
closes, and it is why the harness ran one of these every few passing features.

Three constraints make it useful rather than decorative:

- It runs on `[agents].evaluator_model` (default: Fable), never on the coder
  ladder, and never escalated from below. A cheap model asked to find
  subtle vacuity finds none and reports everything fine, which is worse than
  not asking.
- It can only ever REOPEN a feature. It cannot mark anything passing, cannot
  fix code, cannot commit. The guard enforces that through the evaluator role.
- It must name the mutation that would survive the test. "This test looks weak"
  is not actionable and gets ignored; "deleting the encoder change keeps it
  green" is checkable.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from .constants import clean_agent_env
from .features import FeatureStore
from .gate import Gate
from .project_config import ProjectConfig
from .prompts import EVALUATOR_PROMPT_TEMPLATE
from .run_state import ROLE_CODER, ROLE_EVALUATOR, RunState

log = logging.getLogger("backporcher.evaluator")

#: Where reviews are written, beside the feature list.
REVIEWS_DIRNAME = "reviews"

#: The tag marking the end of the last evaluated range.
LAST_EVAL_TAG = "backporcher-last-eval"

#: An evaluator reads diffs and runs tests; it does not build for an hour.
EVALUATOR_TIMEOUT_SECONDS = 1800

#: The command the evaluator is told to run to reopen something. Presented as a
#: literal so the prompt and the parser cannot disagree about its shape.
REOPEN_COMMAND = "backporcher reopen"


@dataclass
class EvaluationOutcome:
    reopened: list[str] = field(default_factory=list)
    report_path: Path | None = None
    exit_code: int = 0
    output_tail: str = ""


def reviews_dir(config: ProjectConfig) -> Path:
    return config.features_path.parent / REVIEWS_DIRNAME


def _range_description(gate: Gate) -> tuple[str, str]:
    """(human description, git range) for the span to review."""
    has_tag = gate._git("rev-parse", "-q", "--verify", LAST_EVAL_TAG).returncode == 0
    start = LAST_EVAL_TAG if has_tag else gate.baseline_ref
    return (
        f"Commits in `{start}..HEAD`. Read them with `git log {start}..HEAD` and "
        f"`git show <sha>`; `git diff {start}..HEAD` gives the whole range at once.",
        f"{start}..HEAD",
    )


def _features_passed_in_range(gate: Gate, store: FeatureStore, start_ref: str) -> list[str]:
    """Which features flipped to passing since *start_ref*.

    Read from git rather than from the run's counters, so an evaluation after a
    crash reviews the right range instead of an empty one.
    """
    shown = gate._git("show", f"{start_ref}:{gate.config.features.file}")
    passing_now = store.passed_ids()
    if shown.returncode != 0:
        return sorted(passing_now)
    try:
        before = {f["id"] for f in json.loads(shown.stdout).get("features", []) if f.get("passes")}
    except (json.JSONDecodeError, TypeError, KeyError):
        return sorted(passing_now)
    return sorted(passing_now - before)


def build_evaluator_prompt(
    config: ProjectConfig,
    store: FeatureStore,
    gate: Gate,
    *,
    feature_ids: list[str],
    range_description: str,
    report_path: Path,
) -> str:
    features = {f.id: f for f in store.load()}
    details = []
    for feature_id in feature_ids:
        feature = features.get(feature_id)
        if feature is None:
            continue
        details.append(
            f"### {feature.id} — {feature.title}\n"
            f"- Behavior: {feature.behavior}\n"
            f"- Verify: {feature.verify or '(none; the project gate was its only check)'}\n"
            f"- Flagged for review: {'yes' if feature.review else 'no'}\n"
        )

    return EVALUATOR_PROMPT_TEMPLATE.format(
        project_name=config.name,
        range_description=range_description,
        passed_features="\n".join(f"- {fid}" for fid in feature_ids) or "- (none)",
        feature_details="\n".join(details) or "(no details available)",
        reopen_command=REOPEN_COMMAND,
        report_path=str(report_path.relative_to(config.root)),
    )


def _parse_reopened(output: str, candidates: list[str]) -> list[str]:
    """Which features the evaluator said to reopen.

    Parsed from the transcript as a cross-check on what actually changed, not as
    the mechanism — the evaluator reopens by running the command, and the store
    is the truth. Restricted to ids that were in range so a mention in prose
    cannot reopen something at random.
    """
    found = []
    pattern = re.compile(re.escape(REOPEN_COMMAND) + r"\s+([A-Za-z0-9][A-Za-z0-9_.-]*)")
    for match in pattern.finditer(output):
        feature_id = match.group(1)
        if feature_id in candidates and feature_id not in found:
            found.append(feature_id)
    return found


def run_evaluation(
    config: ProjectConfig,
    store: FeatureStore,
    state: RunState,
    gate: Gate,
    *,
    agent_name: str = "claude",
    build_command=None,
    timeout: int = EVALUATOR_TIMEOUT_SECONDS,
) -> EvaluationOutcome:
    """Review everything that has passed since the last evaluation."""
    description, git_range = _range_description(gate)
    start_ref = git_range.split("..", 1)[0]
    candidates = _features_passed_in_range(gate, store, start_ref)

    if not candidates:
        log.info("Nothing has passed since the last evaluation; skipping")
        state.clear_since_eval()
        return EvaluationOutcome()

    reviews = reviews_dir(config)
    reviews.mkdir(parents=True, exist_ok=True)
    report_path = reviews / f"review-{time.strftime('%Y%m%d-%H%M%S')}.md"

    prompt = build_evaluator_prompt(
        config,
        store,
        gate,
        feature_ids=candidates,
        range_description=description,
        report_path=report_path,
    )

    # The guard reads the role and refuses anything but a report and a reopen.
    state.role = ROLE_EVALUATOR
    state.eval_start = gate.head_sha()
    passing_before = store.passed_ids()

    try:
        result = _launch(config, state, prompt, agent_name, build_command, timeout)
    finally:
        # Always hand the role back, or the next coding shift inherits the
        # evaluator's restrictions and cannot write a line of code.
        state.role = ROLE_CODER

    reopened_now = sorted(passing_before - store.passed_ids())
    claimed = _parse_reopened(result.output, candidates)
    for feature_id in claimed:
        if feature_id not in reopened_now:
            log.warning("The evaluator's transcript mentions reopening %s but it is still passing", feature_id)

    _finish(gate, state, report_path)

    return EvaluationOutcome(
        reopened=reopened_now,
        report_path=report_path if report_path.exists() else None,
        exit_code=result.exit_code,
        output_tail=result.output[-2000:],
    )


@dataclass
class _LaunchResult:
    exit_code: int
    output: str


def _launch(config, state, prompt: str, agent_name: str, build_command, timeout: int) -> _LaunchResult:
    from .shift import write_agent_settings  # noqa: PLC0415

    settings_path = write_agent_settings(config, state.state_dir)
    model = config.agents.evaluator_model  # never on the coder ladder; see the module docstring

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
    env["BACKPORCHER_ROLE"] = ROLE_EVALUATOR
    env["CLAUDE_PROJECT_DIR"] = str(config.root)

    log.info("Launching the evaluator (%s on %s)", agent_name, model)
    try:
        result = subprocess.run(
            command,
            cwd=str(config.root),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return _LaunchResult(result.returncode, (result.stdout or "") + (result.stderr or ""))
    except subprocess.TimeoutExpired:
        return _LaunchResult(-1, f"the evaluator timed out after {timeout}s")
    except OSError as e:
        return _LaunchResult(-1, f"could not launch the evaluator: {e}")


def _finish(gate: Gate, state: RunState, report_path: Path) -> None:
    """Commit the report and any reopens, then move the evaluated-range tag.

    The evaluator cannot commit — the guard forbids it — so the harness commits
    on its behalf. Only the report and the feature list: anything else it
    touched is discarded, because it had no business touching it.
    """
    features_file = gate.config.features.file
    reviews_rel = str(report_path.parent.relative_to(gate.config.root))

    stray = gate._git("status", "--porcelain").stdout.splitlines()
    unexpected = [
        line[3:].strip()
        for line in stray
        if line[3:].strip() and not line[3:].strip().startswith((features_file, reviews_rel))
    ]
    if unexpected:
        log.warning("The evaluator touched files it should not have; discarding: %s", unexpected)
        for path in unexpected:
            gate._git("checkout", "--", path)
        gate._git("clean", "-fdq", "--", *unexpected)

    gate._git("add", features_file, reviews_rel)
    if gate._git("diff", "--cached", "--quiet").returncode != 0:
        gate._git("commit", "-q", "-m", "backporcher: evaluator review")

    gate._git("tag", "-f", LAST_EVAL_TAG)
    state.clear_since_eval()
