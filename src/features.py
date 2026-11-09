"""The feature list: the definition of done, and the record of what passed.

Ported from `harness/features.py`, which was the only sanctioned way to touch
`features.json` during a sixty-hour unattended run. Two properties are the
reason it worked, and both are load-bearing:

1. **Marking a feature passing runs its verify command first.** An agent cannot
   claim a pass. `mark_pass` executes the feature's own `verify` and flips the
   flag only on exit 0. "Claiming done does not make it done" is enforced here,
   not asked for in a prompt.

2. **Attempt history lives outside git.** `features.json` is committed, so a
   rejected shift's `git reset --hard` would erase the record of the attempt
   that just failed — and the next shift would repeat it. Attempts and failure
   logs live in a gitignored state directory beside the feature list, so they
   survive a rollback.

`features.json` owns `passes` and `blocked`; SQLite owns timings, logs and
metrics. See docs/harness-merge-plan.md for why that split, and do not add a
second copy of either fact.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from .feature_model import (
    ATTEMPTS_FILENAME,
    CURRENT_FILENAME,
    DIFFICULTY_TIERS,
    FAILURES_DIRNAME,
    FEATURES_VERSION,
    REVIEW_TIER,
    STATE_DIRNAME,
    VERIFY_TIMEOUT_SECONDS,
    Feature,
    FeatureError,
    StatusCounts,
)
from .project_config import MODEL_TIERS


class FeatureStore:
    """Read and mutate a repo's `features.json`, plus its out-of-git run state."""

    def __init__(self, path: Path, max_attempts: int, repo_root: Path | None = None):
        self.path = Path(path)
        self.max_attempts = max_attempts
        self.repo_root = Path(repo_root) if repo_root else self.path.parent.parent
        self.state_dir = self.path.parent / STATE_DIRNAME

    # MARK: - Loading and saving

    def load(self) -> list[Feature]:
        try:
            raw = json.loads(self.path.read_text())
        except FileNotFoundError:
            raise FeatureError(f"No feature list at {self.path}. Run `backporcher plan` to create one.") from None
        except json.JSONDecodeError as e:
            raise FeatureError(f"{self.path} is not valid JSON: {e}") from None

        if not isinstance(raw, dict) or not isinstance(raw.get("features"), list):
            raise FeatureError(f"{self.path} must be an object with a 'features' array")

        features = [Feature.from_dict(f) for f in raw["features"]]
        self._validate(features)
        return features

    def _validate(self, features: list[Feature]) -> None:
        ids = [f.id for f in features]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise FeatureError(f"Duplicate feature ids: {', '.join(sorted(duplicates))}")
        known = set(ids)
        for feature in features:
            unknown = [d for d in feature.depends_on if d not in known]
            if unknown:
                raise FeatureError(f"{feature.id} depends on unknown feature(s): {', '.join(unknown)}")
            if feature.id in feature.depends_on:
                raise FeatureError(f"{feature.id} depends on itself")
        self._check_for_cycles(features)

    @staticmethod
    def _check_for_cycles(features: list[Feature]) -> None:
        """A dependency cycle makes every feature in it permanently unworkable.

        The serial harness would simply have run out of workable features and
        reported DONE with work left over. Worth naming before it confuses
        somebody at 3am, and mandatory once Phase 3 schedules the DAG.
        """
        edges = {f.id: list(f.depends_on) for f in features}
        state: dict[str, int] = {}  # 0 = visiting, 1 = done

        def visit(node: str, trail: list[str]) -> None:
            if state.get(node) == 1:
                return
            if state.get(node) == 0:
                cycle = trail[trail.index(node) :] + [node]
                raise FeatureError(f"Dependency cycle: {' -> '.join(cycle)}")
            state[node] = 0
            for dep in edges.get(node, ()):
                visit(dep, [*trail, node])
            state[node] = 1

        for feature in features:
            visit(feature.id, [])

    def save(self, features: list[Feature], goal: str | None = None) -> None:
        """Write the list back, preserving the document's `goal` when present."""
        existing: dict[str, Any] = {}
        if self.path.exists():
            try:
                existing = json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError):
                existing = {}
        document = {
            "version": existing.get("version", FEATURES_VERSION),
            "goal": goal if goal is not None else existing.get("goal", ""),
            "features": [f.to_dict() for f in features],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(document, indent=2) + "\n")

    def find(self, features: list[Feature], feature_id: str) -> Feature:
        for feature in features:
            if feature.id == feature_id:
                return feature
        raise FeatureError(f"Unknown feature {feature_id!r}")

    # MARK: - Scheduling

    def next_workable(self, features: list[Feature] | None = None) -> Feature | None:
        """The first feature whose dependencies have all passed.

        Array order is execution order, so this is deliberately "first", not
        "best": the plan's author chose the sequence.
        """
        features = features if features is not None else self.load()
        passing = {f.id for f in features if f.passes}
        for feature in features:
            if feature.is_workable and all(d in passing for d in feature.depends_on):
                return feature
        return None

    def all_workable(self, features: list[Feature] | None = None) -> list[Feature]:
        """Every feature that could start right now. Phase 3 dispatches from this."""
        features = features if features is not None else self.load()
        passing = {f.id for f in features if f.passes}
        return [f for f in features if f.is_workable and all(d in passing for d in f.depends_on)]

    def status(self, features: list[Feature] | None = None) -> StatusCounts:
        features = features if features is not None else self.load()
        return StatusCounts(
            passing=sum(f.passes for f in features),
            blocked=sum(f.blocked for f in features),
            total=len(features),
        )

    def passed_ids(self, features: list[Feature] | None = None) -> set[str]:
        features = features if features is not None else self.load()
        return {f.id for f in features if f.passes}

    # MARK: - Model escalation

    def pick_model(self, feature: Feature, floor: str, ceil: str) -> str:
        """The cheapest model that fits, escalated one tier per failed attempt.

        trivial→haiku, standard→sonnet, hard→opus; `review: true` is always the
        top tier. `floor`/`ceil` clamp the range, which is how a repo whose
        haiku acceptance rate is poor opts out of haiku entirely.
        """
        tier = REVIEW_TIER if feature.review else DIFFICULTY_TIERS.get(feature.difficulty, 1)
        tier += self.attempt_count(feature.id)
        low, high = MODEL_TIERS.index(floor), MODEL_TIERS.index(ceil)
        return MODEL_TIERS[max(low, min(high, tier))]

    # MARK: - Run state, outside git

    def _state_path(self, *parts: str) -> Path:
        path = self.state_dir.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _attempts(self) -> dict[str, int]:
        path = self.state_dir / ATTEMPTS_FILENAME
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_attempts(self, attempts: dict[str, int]) -> None:
        self._state_path(ATTEMPTS_FILENAME).write_text(json.dumps(attempts, indent=2) + "\n")

    def attempt_count(self, feature_id: str) -> int:
        return int(self._attempts().get(feature_id, 0))

    @property
    def current_feature_id(self) -> str | None:
        path = self.state_dir / CURRENT_FILENAME
        try:
            return path.read_text().strip() or None
        except OSError:
            return None

    def failure_log(self, feature_id: str) -> str:
        path = self.state_dir / FAILURES_DIRNAME / f"{feature_id}.md"
        try:
            return path.read_text()
        except OSError:
            return ""

    # MARK: - Transitions

    def start(self, feature_id: str) -> tuple[int, str]:
        """Record an attempt. Returns (attempt number, previous failures).

        Auto-blocks at `max_attempts` rather than looping forever on a feature
        the models cannot do, and raises so the caller picks something else.
        """
        features = self.load()
        feature = self.find(features, feature_id)

        attempts = self._attempts()
        already = int(attempts.get(feature_id, 0))
        if already >= self.max_attempts:
            feature.blocked = True
            self._note(feature, f"auto-blocked after {already} failed sessions")
            self.save(features)
            raise FeatureError(f"{feature_id} auto-blocked after {already} attempts; pick the next feature")

        attempts[feature_id] = already + 1
        self._write_attempts(attempts)
        self._state_path(CURRENT_FILENAME).write_text(feature_id)
        return already + 1, self.failure_log(feature_id)

    def mark_pass(self, feature_id: str, timeout: int = VERIFY_TIMEOUT_SECONDS) -> tuple[bool, str]:
        """Run the feature's verify command and flip `passes` only if it exits 0.

        This is the single most important method in the module: it is why an
        agent saying "done" is not the same as done.
        """
        features = self.load()
        feature = self.find(features, feature_id)

        passed, output = self.run_verify(feature, timeout=timeout)
        if not passed:
            return False, output

        feature.passes = True
        feature.passed_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        self.save(features)
        return True, output

    def run_verify(self, feature: Feature, timeout: int = VERIFY_TIMEOUT_SECONDS) -> tuple[bool, str]:
        """Execute a feature's verify command from the repo root.

        Exit 0 means the behavior is proven. Note the verify runs with the
        caller's environment: the gate is a build system, not a sandbox.
        """
        try:
            result = subprocess.run(
                feature.verify,
                shell=True,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=timeout,
                env={**os.environ},
            )
        except subprocess.TimeoutExpired:
            return False, f"verify timed out after {timeout}s: {feature.verify}"
        except OSError as e:
            return False, f"could not run verify ({e}): {feature.verify}"

        output = (result.stdout or "") + (result.stderr or "")
        return result.returncode == 0, output

    def block(self, feature_id: str, reason: str) -> None:
        """Set aside a feature that needs a human decision."""
        features = self.load()
        feature = self.find(features, feature_id)
        feature.blocked = True
        self._note(feature, f"BLOCKED: {reason}")
        self.save(features)

    def unblock(self, feature_id: str, reason: str = "unblocked") -> None:
        """Put a blocked feature back in the queue, and give it fresh attempts.

        Unblocking without refunding attempts puts the feature straight back
        into auto-block on its next `start`, which looks exactly like the
        unblock not working.
        """
        features = self.load()
        feature = self.find(features, feature_id)
        feature.blocked = False
        self._note(feature, f"UNBLOCKED: {reason}")
        self.save(features)
        attempts = self._attempts()
        attempts.pop(feature_id, None)
        self._write_attempts(attempts)

    def reopen(self, feature_id: str, reason: str) -> None:
        """Evaluator only: a feature that passed vacuously goes back on the list."""
        features = self.load()
        feature = self.find(features, feature_id)
        feature.passes = False
        feature.passed_at = None
        self._note(feature, f"REOPENED by evaluator: {reason}")
        self.save(features)

    def record_failure(self, feature_id: str, reason: str) -> bool:
        """Append a rejected shift's reason for the next shift to read.

        Returns True if this exhausted the attempt budget and blocked the
        feature. Writes to the state directory, not the feature list, so the
        reason survives the rollback that put it there.
        """
        path = self._state_path(FAILURES_DIRNAME, f"{feature_id}.md")
        with path.open("a") as handle:
            handle.write(f"\n## {time.strftime('%Y-%m-%d %H:%M')} session rejected\n{reason}\n")

        if self.attempt_count(feature_id) < self.max_attempts:
            return False
        features = self.load()
        feature = self.find(features, feature_id)
        feature.blocked = True
        self._note(feature, f"auto-blocked after {self.max_attempts} rejected sessions")
        self.save(features)
        return True

    def refund_attempt(self, feature_id: str) -> None:
        """Give back an attempt the agent did not waste — a rate limit or a crash."""
        attempts = self._attempts()
        attempts[feature_id] = max(0, int(attempts.get(feature_id, 0)) - 1)
        self._write_attempts(attempts)

    @staticmethod
    def _note(feature: Feature, text: str) -> None:
        feature.notes.append(f"{time.strftime('%Y-%m-%d %H:%M')} {text}")
