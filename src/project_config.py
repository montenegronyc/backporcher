"""Per-repo configuration: `backporcher.toml`.

The split with `src/config.py` is deliberate and worth keeping straight:

- **Environment variables** (`src/config.py`) configure the *machine*: where the
  database lives, which credentials exist, how many agents this laptop can
  stand. They are the same whatever repo is being worked on.
- **`backporcher.toml`** configures the *repo*: how to build it, how to test it,
  what an agent must not touch, where its feature list is. It is committed, so a
  second person cloning the repo gets a working gate without being told
  anything.

Nothing in here is read from the environment, and nothing in `config.py` is read
from the toml. A value that appears in both will drift the first time one copy
moves.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

#: The file this module loads, and the name `backporcher init` writes.
CONFIG_FILENAME = "backporcher.toml"

#: The model ladder, cheapest first. `model_floor` and `model_ceil` clamp a
#: feature's difficulty to a slice of it. Shared with the escalation logic in
#: src/features.py — one ordering, one place.
MODEL_TIERS: tuple[str, ...] = ("haiku", "sonnet", "opus")

#: The adversarial evaluator's model. Deliberately outside MODEL_TIERS: coders
#: climb a ladder, the evaluator never starts low. It runs every `eval_every`
#: passes, so the strongest model costs little here and is the only one that
#: finds the vacuous test. `fable` is the Claude CLI's alias for the latest
#: Fable; the Shipular harness moved its evaluator there (commit 2853fce).
DEFAULT_EVALUATOR_MODEL = "fable"

#: Where a repo's feature list lives unless it says otherwise.
DEFAULT_FEATURES_FILE = "backporcher/features.json"

#: Attempts on one feature before it is auto-blocked for a human to look at.
#: Three is the harness's value: enough for the model-escalation ladder to run
#: haiku → sonnet → opus, and no more.
DEFAULT_MAX_ATTEMPTS = 3
#: Passing features between adversarial evaluator runs.
DEFAULT_EVAL_EVERY = 8
#: Consecutive iterations with no progress before the orchestrator stops rather
#: than burning the night on a feature it cannot do.
DEFAULT_STALL_MAX = 4
#: Serial by default. Parallelism is opt-in per repo (`--parallel` overrides).
DEFAULT_MAX_PARALLEL = 1

#: `backporcher issues`: one budget per issue, spent on whatever fails. See
#: docs/issue-to-pr-design.md, "Decisions".
DEFAULT_ISSUE_ATTEMPTS = 5
#: Every branch the issue runner creates starts with this, and it refuses to
#: push any branch that does not.
DEFAULT_ISSUE_BRANCH_PREFIX = "backporcher/issue-"
DEFAULT_ISSUE_BASE_BRANCH = "main"
#: "auto" adapts to the account's rate limits (src/issue_limits.py); a number fixes it.
DEFAULT_ISSUE_MAX_AGENTS = "auto"
#: 0 means half the CPU cores.
DEFAULT_ISSUE_MAX_GATES = 0
#: Every issue has a worktree, each with its own build output. Below this much
#: free disk the run refuses to start.
DEFAULT_ISSUE_MIN_FREE_GB = 20
#: The planning agent reads every issue and the codebase once, so it gets the
#: strongest coder model; a bad plan costs every issue after it.
DEFAULT_PLANNER_MODEL = "opus"

#: Paths an agent may not touch in any repo. The repo's own `protected` list is
#: added to these, never substituted for them: an agent that can edit the gate
#: commands, its own feature list or the guard's allowlist can pass every check
#: without writing any code. This is the one setting a repo cannot loosen.
ALWAYS_PROTECTED: tuple[str, ...] = (CONFIG_FILENAME, ".github/")

#: Sensible protected paths for a repo that does not list its own.
DEFAULT_PROTECTED: tuple[str, ...] = ("CLAUDE.md", "AGENTS.md")

#: Patterns that declare a test, used to notice a test count dropping across a
#: shift. Deliberately precise rather than broad: the count dropping gets a
#: shift rejected, so a pattern that over-matches ordinary code (a bare `test(`
#: would match any function call of that name) turns refactoring into a
#: rejection. A repo adds its own dialect rather than loosening these.
DEFAULT_TEST_PATTERNS: tuple[str, ...] = (
    r"def test_",  # pytest, unittest
    r"func test",  # Swift XCTest
    r"func Test",  # Go
    r"#\[test\]",  # Rust
    r"#\[tokio::test\]",
    r"@Test\b",  # JUnit, TestNG
    r"\bit\([\"']",  # Jasmine, Jest, Mocha
    r"\btest\([\"']",
)

#: Substrings that mean a test was silenced rather than passed. Language-
#: agnostic defaults; a repo adds its own dialect (`XCTSkip`, `allow(clippy`).
DEFAULT_NO_CHEATS: tuple[str, ...] = (
    "XCTSkip",
    "swiftlint:disable",
    "#[ignore]",
    "allow(clippy",
    "allow(dead_code",
    "@pytest.mark.skip",
    "pytest.skip(",
    "# type: ignore",
    "# noqa",
    "eslint-disable",
    "@ts-ignore",
    "@ts-nocheck",
    "it.skip(",
    "describe.skip(",
    "t.Skip(",
)


class ProjectConfigError(Exception):
    """`backporcher.toml` is missing, unparseable, or says something impossible."""


@dataclass(frozen=True)
class GateConfig:
    """The commands that decide whether a shift's work survives.

    Each list runs in order, from the repo root, and every command must exit 0.
    An empty gate is legal but means the LLM is the only judge again, so
    `is_empty` exists for callers that want to warn about it.
    """

    build: tuple[str, ...] = ()
    test: tuple[str, ...] = ()
    lint: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.build or self.test or self.lint)

    def all_commands(self) -> tuple[tuple[str, str], ...]:
        """(stage, command) pairs in the order they should run.

        Build first: a compile error makes every test failure after it noise.
        Lint last: it is the cheapest to fix and the least informative.
        """
        return (
            *(("build", c) for c in self.build),
            *(("test", c) for c in self.test),
            *(("lint", c) for c in self.lint),
        )


@dataclass(frozen=True)
class GuardConfig:
    """What an agent may not change, what it may not write, and what counts as a test."""

    protected: tuple[str, ...] = ()
    no_cheats: tuple[str, ...] = ()
    test_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentsConfig:
    """Which agent runs the work, and how strong a model it may reach for."""

    default_backend: str = "claude"
    model_floor: str = MODEL_TIERS[0]
    model_ceil: str = MODEL_TIERS[-1]
    max_parallel: int = DEFAULT_MAX_PARALLEL
    evaluator_model: str = DEFAULT_EVALUATOR_MODEL
    #: Extra Claude Code permission rules, added to src/agent_permissions.py's
    #: defaults. `deny` can only add: a repo cannot re-allow `git push`.
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeaturesConfig:
    """Where the definition of done lives, and the orchestrator's stop conditions."""

    file: str = DEFAULT_FEATURES_FILE
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    eval_every: int = DEFAULT_EVAL_EVERY
    stall_max: int = DEFAULT_STALL_MAX


@dataclass(frozen=True)
class IssuesConfig:
    """`backporcher issues`: how each issue becomes a branch and a PR."""

    attempts: int = DEFAULT_ISSUE_ATTEMPTS
    branch_prefix: str = DEFAULT_ISSUE_BRANCH_PREFIX
    base_branch: str = DEFAULT_ISSUE_BASE_BRANCH
    #: None = "auto".
    max_agents: int | None = None
    #: 0 = half the CPU cores.
    max_gates: int = DEFAULT_ISSUE_MAX_GATES
    min_free_gb: int = DEFAULT_ISSUE_MIN_FREE_GB
    planner_model: str = DEFAULT_PLANNER_MODEL


@dataclass(frozen=True)
class ProjectConfig:
    """A repo's `backporcher.toml`, parsed and validated."""

    name: str
    root: Path
    gate: GateConfig = field(default_factory=GateConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    agents: AgentsConfig = field(default_factory=AgentsConfig)
    features: FeaturesConfig = field(default_factory=FeaturesConfig)
    issues: IssuesConfig = field(default_factory=IssuesConfig)

    @property
    def features_path(self) -> Path:
        """The feature list's absolute path."""
        return self.root / self.features.file

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_FILENAME


# MARK: - Parsing


def _string_list(table: dict, key: str, section: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = table.get(key)
    if raw is None:
        return default
    if isinstance(raw, str):
        # A single command as a bare string is the obvious thing to write, so
        # accept it rather than failing on a technicality.
        return (raw,)
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise ProjectConfigError(f"[{section}].{key} must be a string or a list of strings")
    return tuple(raw)


def _positive_int(table: dict, key: str, section: str, default: int) -> int:
    raw = table.get(key, default)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
        raise ProjectConfigError(f"[{section}].{key} must be an integer of 1 or more (got {raw!r})")
    return raw


def _tier(table: dict, key: str, section: str, default: str) -> str:
    raw = table.get(key, default)
    if raw not in MODEL_TIERS:
        raise ProjectConfigError(f"[{section}].{key} must be one of {', '.join(MODEL_TIERS)} (got {raw!r})")
    return raw


def _auto_or_positive(table: dict, key: str, section: str, default: str) -> int | None:
    value = table.get(key, default)
    if value == "auto":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProjectConfigError(f'[{section}].{key} must be "auto" or a positive integer (got {value!r})')
    return value


def _non_negative_int(table: dict, key: str, section: str, default: int) -> int:
    value = table.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProjectConfigError(f"[{section}].{key} must be a non-negative integer (got {value!r})")
    return value


def _non_empty(table: dict, key: str, section: str, default: str) -> str:
    value = table.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ProjectConfigError(f"[{section}].{key} must be a non-empty string")
    return value


def _table(data: dict, key: str) -> dict:
    raw = data.get(key, {})
    if not isinstance(raw, dict):
        raise ProjectConfigError(f"[{key}] must be a table")
    return raw


def parse_project_config(data: dict, root: Path) -> ProjectConfig:
    """Validate a parsed toml document into a ProjectConfig.

    Separate from file reading so tests and `init` can work on a dict.
    """
    project = _table(data, "project")
    name = project.get("name") or root.name
    if not isinstance(name, str):
        raise ProjectConfigError("[project].name must be a string")

    gate_table = _table(data, "gate")
    gate = GateConfig(
        build=_string_list(gate_table, "build", "gate"),
        test=_string_list(gate_table, "test", "gate"),
        lint=_string_list(gate_table, "lint", "gate"),
    )

    guard_table = _table(data, "guard")
    declared = _string_list(guard_table, "protected", "guard", DEFAULT_PROTECTED)
    # Union, order-stable, with the non-negotiable entries first so a reader of
    # `backporcher status` sees why they are there.
    protected = tuple(dict.fromkeys((*ALWAYS_PROTECTED, *declared)))
    guard = GuardConfig(
        protected=protected,
        no_cheats=_string_list(guard_table, "no_cheats", "guard", DEFAULT_NO_CHEATS),
        test_patterns=_string_list(guard_table, "test_patterns", "guard", DEFAULT_TEST_PATTERNS),
    )

    agents_table = _table(data, "agents")
    floor = _tier(agents_table, "model_floor", "agents", MODEL_TIERS[0])
    ceil = _tier(agents_table, "model_ceil", "agents", MODEL_TIERS[-1])
    if MODEL_TIERS.index(floor) > MODEL_TIERS.index(ceil):
        raise ProjectConfigError(f"[agents].model_floor ({floor}) is above model_ceil ({ceil})")
    backend = agents_table.get("default_backend", "claude")
    if not isinstance(backend, str) or not backend:
        raise ProjectConfigError("[agents].default_backend must be a non-empty string")
    evaluator_model = agents_table.get("evaluator_model", DEFAULT_EVALUATOR_MODEL)
    if not isinstance(evaluator_model, str) or not evaluator_model:
        raise ProjectConfigError("[agents].evaluator_model must be a non-empty model name or alias")
    agents = AgentsConfig(
        default_backend=backend,
        model_floor=floor,
        model_ceil=ceil,
        max_parallel=_positive_int(agents_table, "max_parallel", "agents", DEFAULT_MAX_PARALLEL),
        evaluator_model=evaluator_model,
        allow=_string_list(agents_table, "allow", "agents"),
        deny=_string_list(agents_table, "deny", "agents"),
    )

    features_table = _table(data, "features")
    features_file = features_table.get("file", DEFAULT_FEATURES_FILE)
    if not isinstance(features_file, str) or not features_file:
        raise ProjectConfigError("[features].file must be a non-empty string")
    if Path(features_file).is_absolute() or ".." in Path(features_file).parts:
        raise ProjectConfigError(f"[features].file must be a path inside the repo (got {features_file!r})")
    features = FeaturesConfig(
        file=features_file,
        max_attempts=_positive_int(features_table, "max_attempts", "features", DEFAULT_MAX_ATTEMPTS),
        eval_every=_positive_int(features_table, "eval_every", "features", DEFAULT_EVAL_EVERY),
        stall_max=_positive_int(features_table, "stall_max", "features", DEFAULT_STALL_MAX),
    )

    issues_table = _table(data, "issues")
    issues = IssuesConfig(
        attempts=_positive_int(issues_table, "attempts", "issues", DEFAULT_ISSUE_ATTEMPTS),
        branch_prefix=_non_empty(issues_table, "branch_prefix", "issues", DEFAULT_ISSUE_BRANCH_PREFIX),
        base_branch=_non_empty(issues_table, "base_branch", "issues", DEFAULT_ISSUE_BASE_BRANCH),
        max_agents=_auto_or_positive(issues_table, "max_agents", "issues", DEFAULT_ISSUE_MAX_AGENTS),
        max_gates=_non_negative_int(issues_table, "max_gates", "issues", DEFAULT_ISSUE_MAX_GATES),
        min_free_gb=_non_negative_int(issues_table, "min_free_gb", "issues", DEFAULT_ISSUE_MIN_FREE_GB),
        planner_model=_non_empty(issues_table, "planner_model", "issues", DEFAULT_PLANNER_MODEL),
    )
    if issues.branch_prefix in {issues.base_branch, f"{issues.base_branch}/"}:
        raise ProjectConfigError("[issues].branch_prefix must not name the base branch")

    return ProjectConfig(
        name=name,
        root=root,
        gate=gate,
        guard=guard,
        agents=agents,
        features=features,
        issues=issues,
    )


def load_project_config(root: Path) -> ProjectConfig:
    """Read and validate `<root>/backporcher.toml`."""
    path = Path(root) / CONFIG_FILENAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise ProjectConfigError(f"No {CONFIG_FILENAME} in {root}. Run `backporcher init` there first.") from None
    except OSError as e:
        raise ProjectConfigError(f"Could not read {path}: {e}") from None

    try:
        data = tomllib.loads(raw.decode())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ProjectConfigError(f"{path} is not valid TOML: {e}") from None

    return parse_project_config(data, Path(root))


def find_project_root(start: Path | None = None) -> Path | None:
    """Walk up from *start* to the nearest directory holding a `backporcher.toml`.

    Returns None rather than raising, so a caller can tell "not a backporcher
    repo" from "a broken config", which are different problems with different
    fixes.
    """
    here = (Path(start) if start else Path.cwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / CONFIG_FILENAME).is_file():
            return candidate
    return None
