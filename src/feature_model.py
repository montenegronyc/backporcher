"""The feature data model: one unit of work, and the counts over a list of them.

Split from `features.py` so the store has room to breathe — the two have
different jobs, and the repo caps a module at 450 lines. `FeatureStore` is the
only thing that should read or write these from disk.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .project_config import MODEL_TIERS

#: Feature fields a running agent may change. Everything else — the id, the
#: behavior, the verify command, the dependency order — is the spec, and the
#: integrity check rejects a shift that edited it.
MUTABLE_FIELDS = frozenset({"passes", "blocked", "notes", "passed_at"})

#: Difficulty → index into MODEL_TIERS. Be honest, not generous: a wrong guess
#: costs one shift, because each rejection escalates a tier.
DIFFICULTY_TIERS: dict[str, int] = {"trivial": 0, "standard": 1, "hard": 2}
DEFAULT_DIFFICULTY = "standard"

#: A feature marked `review: true` can hide a serious bug behind a green test
#: (FFI boundaries, crash recovery), so it always runs on the strongest model
#: and always triggers the adversarial evaluator.
REVIEW_TIER = len(MODEL_TIERS) - 1

#: How long a single feature's verify command may run. Generous because a Swift
#: test plan builds first; the orchestrator's own timeout is separate.
VERIFY_TIMEOUT_SECONDS = 3600

#: The schema version written into a new feature list.
FEATURES_VERSION = 1

#: Subdirectory of the feature list's folder holding run state. Gitignored, so
#: it survives the `git reset --hard` that a rejected shift triggers.
STATE_DIRNAME = "state"
ATTEMPTS_FILENAME = "attempts.json"
FAILURES_DIRNAME = "failures"
CURRENT_FILENAME = "current"


class FeatureError(Exception):
    """The feature list is missing, malformed, or asked something impossible."""


@dataclass
class Feature:
    """One unit of work: a behavior, and a command that proves it."""

    id: str
    title: str
    behavior: str
    verify: str = ""
    area: str = ""
    difficulty: str = DEFAULT_DIFFICULTY
    depends_on: list[str] = field(default_factory=list)
    review: bool = False
    passes: bool = False
    blocked: bool = False
    notes: list[str] = field(default_factory=list)
    passed_at: str | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Feature:
        missing = [k for k in ("id", "title", "behavior") if not raw.get(k)]
        if missing:
            raise FeatureError(f"Feature {raw.get('id', '(no id)')!r} is missing: {', '.join(missing)}")
        difficulty = raw.get("difficulty", DEFAULT_DIFFICULTY)
        if difficulty not in DIFFICULTY_TIERS:
            raise FeatureError(
                f"Feature {raw['id']!r} has difficulty {difficulty!r}; expected one of {', '.join(DIFFICULTY_TIERS)}"
            )
        return cls(
            id=raw["id"],
            title=raw["title"],
            behavior=raw["behavior"],
            verify=raw["verify"],
            area=raw.get("area", ""),
            difficulty=difficulty,
            depends_on=list(raw.get("depends_on") or []),
            review=bool(raw.get("review")),
            passes=bool(raw.get("passes")),
            blocked=bool(raw.get("blocked")),
            notes=list(raw.get("notes") or []),
            passed_at=raw.get("passed_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialised in a stable field order, so a diff shows only real changes."""
        return {
            "id": self.id,
            "title": self.title,
            "area": self.area,
            "difficulty": self.difficulty,
            "behavior": self.behavior,
            "verify": self.verify,
            "depends_on": self.depends_on,
            "review": self.review,
            "passes": self.passes,
            "blocked": self.blocked,
            "notes": self.notes,
            "passed_at": self.passed_at,
        }

    def spec_fields(self) -> dict[str, Any]:
        """Everything except what a shift is allowed to change.

        The integrity check compares these across a shift: if they differ, the
        agent edited the spec rather than satisfying it.
        """
        return {k: v for k, v in self.to_dict().items() if k not in MUTABLE_FIELDS}

    @property
    def is_workable(self) -> bool:
        return not self.passes and not self.blocked

    @property
    def is_gate_only(self) -> bool:
        """True when nothing proves this feature specifically.

        A feature-specific `verify` is the harness's sharpest tool: it names the
        test that must pass, so the behavior and its proof cannot drift apart.
        An empty `verify` is legal, because an issue's prose cannot be turned
        into a test command — but it means the repo-wide gate is the only judge,
        which catches a regression and not a missing feature. Callers must say
        so out loud rather than letting it pass unremarked.
        """
        return not self.verify.strip()


@dataclass
class StatusCounts:
    passing: int
    blocked: int
    total: int

    @property
    def remaining(self) -> int:
        return self.total - self.passing - self.blocked

    def __str__(self) -> str:
        return f"pass {self.passing} / blocked {self.blocked} / total {self.total}"
