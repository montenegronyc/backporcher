"""`backporcher init`: a first `backporcher.toml`, guessed from the repo's files.

The guess is only a starting point, and it says so. What it must never do is
guess *confidently wrong*: a gate that runs no tests passes every shift, which
is the failure this whole tool exists to prevent. So detection is limited to
marker files that name their own build tool unambiguously, and anything it
cannot pin down (an Xcode scheme, a Makefile's targets) becomes a commented
TODO plus a warning, never an invented command.

Detection reads files only. It runs nothing, so `init` is safe in any repo.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .project_config import DEFAULT_FEATURES_FILE


@dataclass
class DetectedGate:
    """Gate commands found in a repo, and what could not be decided."""

    stacks: list[str] = field(default_factory=list)
    build: list[str] = field(default_factory=list)
    test: list[str] = field(default_factory=list)
    lint: list[str] = field(default_factory=list)
    todos: list[str] = field(default_factory=list)


def _node_runner(root: Path) -> str:
    if (root / "pnpm-lock.yaml").exists():
        return "pnpm"
    if (root / "yarn.lock").exists():
        return "yarn"
    if (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        return "bun"
    return "npm"


def _detect_node(root: Path, gate: DetectedGate) -> None:
    try:
        scripts = json.loads((root / "package.json").read_text()).get("scripts", {})
    except (OSError, json.JSONDecodeError):
        gate.todos.append("package.json could not be read; fill in its build/test/lint commands")
        return
    gate.stacks.append("node")
    runner = _node_runner(root)
    for script in ("typecheck", "build"):
        if script in scripts:
            gate.build.append(f"{runner} run {script}")
    if "test" in scripts:
        gate.test.append(f"{runner} test" if runner != "yarn" else "yarn test")
    else:
        gate.todos.append("package.json has no `test` script: add one, or name the test command in [gate].test")
    if "lint" in scripts:
        gate.lint.append(f"{runner} run lint")


def _python_uses_ruff(root: Path) -> bool:
    if (root / "ruff.toml").exists() or (root / ".ruff.toml").exists():
        return True
    try:
        pyproject = tomllib.loads((root / "pyproject.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return "ruff" in pyproject.get("tool", {})


def _detect_python(root: Path, gate: DetectedGate) -> None:
    gate.stacks.append("python")
    gate.test.append("python -m pytest -q")
    if _python_uses_ruff(root):
        gate.lint.extend(["ruff check .", "ruff format --check ."])


def _detect_xcode(root: Path, gate: DetectedGate) -> None:
    gate.stacks.append("xcode")
    gate.todos.append(
        "Xcode project: the scheme cannot be guessed. Add e.g. "
        "`xcodebuild test -scheme <Scheme> -destination 'platform=macOS'` to [gate].test"
    )


def detect_gate(root: Path) -> DetectedGate:
    """Read *root*'s marker files and return the gate they imply."""
    gate = DetectedGate()
    if (root / "Cargo.toml").exists():
        gate.stacks.append("rust")
        gate.build.append("cargo build")
        gate.test.append("cargo test")
        gate.lint.extend(["cargo clippy -- -D warnings", "cargo fmt --check"])
    if (root / "go.mod").exists():
        gate.stacks.append("go")
        gate.build.append("go build ./...")
        gate.test.append("go test ./...")
        gate.lint.append("go vet ./...")
    if (root / "package.json").exists():
        _detect_node(root, gate)
    if any((root / name).exists() for name in ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini")):
        _detect_python(root, gate)
    if (root / "Package.swift").exists():
        gate.stacks.append("swift")
        gate.build.append("swift build")
        gate.test.append("swift test")
    elif any(root.glob("*.xcodeproj")) or (root / "project.yml").exists():
        _detect_xcode(root, gate)
    if (root / ".swiftlint.yml").exists():
        gate.lint.append("swiftlint lint --strict")
    if not gate.stacks:
        gate.todos.append("No known build files found: fill in [gate] by hand")
    elif not gate.test:
        gate.todos.append("No test command found: without one the gate cannot reject anything")
    return gate


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(json.dumps(v) for v in values) + "]"


def render_config(name: str, gate: DetectedGate) -> str:
    """The text of a new `backporcher.toml`."""
    todo_lines = "".join(f"# TODO: {todo}\n" for todo in gate.todos)
    stacks = ", ".join(gate.stacks) or "nothing recognised"
    return f"""# backporcher.toml — written by `backporcher init` (detected: {stacks}).
# Every key and its default is documented in backporcher's src/project_config.py.
# This file is protected: no agent can edit it, so the gate it defines holds.
{todo_lines}
[project]
name = {json.dumps(name)}

# The gate decides whether a shift's work survives: build, then test, then lint.
# Every command runs from the repo root and must exit 0. Agents may run these
# commands (and their variants) without asking.
[gate]
build = {_toml_list(gate.build)}
test = {_toml_list(gate.test)}
lint = {_toml_list(gate.lint)}

# What an agent may not change. backporcher.toml and .github/ are always added.
[guard]
protected = ["CLAUDE.md", "AGENTS.md"]

[agents]
model_floor = "haiku"
model_ceil = "opus"
evaluator_model = "fable"
# Extra tools an agent may run without asking, as Claude Code permission rules.
# Read-only shell, git add/commit and the gate commands are already allowed.
allow = []
# Extra commands to refuse. git push/reset/checkout, curl and gh are always denied.
deny = []

[features]
file = {json.dumps(DEFAULT_FEATURES_FILE)}
max_attempts = 3
eval_every = 8
stall_max = 4
"""


#: The run state must survive a rejected shift's `git reset --hard`, so it is
#: never committed. See "Where state lives" in backporcher's CLAUDE.md.
STATE_IGNORE_LINE = "backporcher/state/"

#: What each stack's gate leaves behind. Untracked, any of these makes every
#: shift look unfinished and get rejected; preflight refuses such a repo, and
#: init heads it off for the stacks it recognises.
BUILD_ARTIFACTS: dict[str, tuple[str, ...]] = {
    "python": ("__pycache__/", ".pytest_cache/", ".ruff_cache/"),
    "rust": ("target/",),
    "node": ("node_modules/",),
    "swift": (".build/",),
}


def ignore_lines_for(gate: DetectedGate) -> list[str]:
    """The .gitignore lines a repo with these stacks needs for a clean gate."""
    lines = [STATE_IGNORE_LINE]
    for stack in gate.stacks:
        lines.extend(BUILD_ARTIFACTS.get(stack, ()))
    return lines


def ensure_ignored(root: Path, lines: list[str]) -> list[str]:
    """Append whichever of *lines* *root*'s .gitignore lacks. Returns those added."""
    gitignore = root / ".gitignore"
    existing = gitignore.read_text() if gitignore.exists() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [line for line in lines if line not in present]
    if not missing:
        return []
    separator = "" if not existing or existing.endswith("\n") else "\n"
    block = "\n".join(missing)
    gitignore.write_text(f"{existing}{separator}\n# added by backporcher init\n{block}\n")
    return missing
