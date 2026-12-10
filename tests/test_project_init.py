"""Tests for `backporcher init`'s detection and the config it writes.

The rule that matters: init may leave a gap, but it must never invent a gate
command. A made-up test command that exits 0 would pass every shift.
"""

import json
import subprocess
import sys
from pathlib import Path

from src.project_config import load_project_config
from src.project_init import detect_gate, ensure_ignored, ignore_lines_for, render_config


def make(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_a_rust_crate_gets_cargo_build_test_and_clippy(tmp_path):
    gate = detect_gate(make(tmp_path, {"Cargo.toml": "[package]\nname='x'\n"}))
    assert gate.build == ["cargo build"]
    assert gate.test == ["cargo test"]
    assert "cargo clippy -- -D warnings" in gate.lint
    assert gate.todos == []


def test_a_node_project_uses_its_own_scripts_and_lockfile_runner(tmp_path):
    package = {"scripts": {"typecheck": "tsc", "test": "vitest", "lint": "eslint ."}}
    gate = detect_gate(make(tmp_path, {"package.json": json.dumps(package), "pnpm-lock.yaml": ""}))
    assert gate.build == ["pnpm run typecheck"]
    assert gate.test == ["pnpm test"]
    assert gate.lint == ["pnpm run lint"]


def test_a_node_project_without_a_test_script_gets_a_todo_not_an_invented_command(tmp_path):
    gate = detect_gate(make(tmp_path, {"package.json": json.dumps({"scripts": {"build": "tsc"}})}))
    assert gate.test == []
    assert any("test" in todo for todo in gate.todos)


def test_a_python_project_gets_pytest_and_ruff_only_if_it_uses_ruff(tmp_path):
    plain = detect_gate(make(tmp_path / "a", {"pyproject.toml": "[project]\nname='a'\n"}))
    assert plain.test == ["python -m pytest -q"]
    assert plain.lint == []
    with_ruff = detect_gate(make(tmp_path / "b", {"pyproject.toml": "[tool.ruff]\nline-length = 100\n"}))
    assert with_ruff.lint == ["ruff check .", "ruff format --check ."]


def test_an_xcode_project_is_flagged_because_its_scheme_cannot_be_guessed(tmp_path):
    (tmp_path / "App.xcodeproj").mkdir()
    gate = detect_gate(make(tmp_path, {".swiftlint.yml": ""}))
    assert gate.test == []
    assert any("scheme" in todo for todo in gate.todos)
    assert gate.lint == ["swiftlint lint --strict"]


def test_an_unrecognised_repo_gets_a_todo_and_an_empty_gate(tmp_path):
    gate = detect_gate(tmp_path)
    assert (gate.build, gate.test, gate.lint) == ([], [], [])
    assert gate.todos


def test_the_written_config_loads_and_keeps_the_detected_gate(tmp_path):
    make(tmp_path, {"Cargo.toml": "[package]\nname='x'\n", "package.json": json.dumps({"scripts": {"test": "jest"}})})
    (tmp_path / "backporcher.toml").write_text(render_config("demo", detect_gate(tmp_path)))
    config = load_project_config(tmp_path)
    assert config.name == "demo"
    assert config.gate.test == ("cargo test", "npm test")
    assert config.agents.evaluator_model == "fable"


def test_the_state_directory_and_build_junk_are_gitignored_once(tmp_path):
    (tmp_path / ".gitignore").write_text("target/")  # no trailing newline
    gate = detect_gate(make(tmp_path, {"pyproject.toml": "[project]\nname='a'\n", "Cargo.toml": ""}))
    added = ensure_ignored(tmp_path, ignore_lines_for(gate))
    assert "backporcher/state/" in added
    assert "__pycache__/" in added
    assert "target/" not in added, "already there"
    assert ensure_ignored(tmp_path, ignore_lines_for(gate)) == []
    lines = (tmp_path / ".gitignore").read_text().splitlines()
    assert lines[0] == "target/"
    assert lines.count("__pycache__/") == 1


def run_init(root: Path, *extra: str) -> subprocess.CompletedProcess:
    repo_root = Path(__file__).resolve().parent.parent
    return subprocess.run(
        [sys.executable, "-c", "from src.cli import main; main()", "init", "--repo", str(root), *extra],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )


def test_init_writes_a_loadable_config_in_a_git_repo(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    make(tmp_path, {"go.mod": "module x\n"})
    result = run_init(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert load_project_config(tmp_path).gate.test == ("go test ./...",)


def test_init_refuses_to_overwrite_without_force(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "backporcher.toml").write_text("[project]\nname='mine'\n")
    assert run_init(tmp_path).returncode == 1
    assert load_project_config(tmp_path).name == "mine"
    assert run_init(tmp_path, "--force").returncode == 0


def test_init_refuses_a_directory_that_is_not_a_git_repo(tmp_path):
    assert run_init(tmp_path).returncode == 1
    assert not (tmp_path / "backporcher.toml").exists()
