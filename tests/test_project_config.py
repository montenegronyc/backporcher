"""Tests for backporcher.toml parsing and validation.

The sharp edges here are the invariants, not the happy path: a repo must not be
able to unprotect the config that defines its own gate, and a bad value must
fail with a message naming the key rather than a KeyError three layers down.
"""

from pathlib import Path

import pytest

from src.project_config import (
    ALWAYS_PROTECTED,
    CONFIG_FILENAME,
    DEFAULT_EVAL_EVERY,
    DEFAULT_FEATURES_FILE,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_NO_CHEATS,
    MODEL_TIERS,
    GateConfig,
    ProjectConfigError,
    find_project_root,
    load_project_config,
    parse_project_config,
)

FULL_CONFIG = """
[project]
name = "my-project"

[gate]
build = ["cargo build"]
test = ["cargo test", "scripts/test-clean.sh"]
lint = ["swiftlint lint --strict --quiet"]

[guard]
protected = ["CLAUDE.md", "TestPlans/"]
no_cheats = ["XCTSkip", "allow(clippy"]

[agents]
default_backend = "claude"
model_floor = "sonnet"
model_ceil = "opus"
max_parallel = 3

[features]
file = "backporcher/features.json"
max_attempts = 2
eval_every = 5
stall_max = 6
"""


def write_config(root: Path, body: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / CONFIG_FILENAME
    path.write_text(body)
    return path


# MARK: - The happy path


def test_a_full_config_round_trips(tmp_path):
    write_config(tmp_path, FULL_CONFIG)

    config = load_project_config(tmp_path)

    assert config.name == "my-project"
    assert config.root == tmp_path
    assert config.gate.test == ("cargo test", "scripts/test-clean.sh")
    assert config.agents.max_parallel == 3
    assert config.agents.model_floor == "sonnet"
    assert config.features.max_attempts == 2
    assert config.features_path == tmp_path / "backporcher/features.json"


def test_an_empty_config_is_all_defaults(tmp_path):
    """A repo with nothing to say still gets a usable config, named after itself."""
    write_config(tmp_path, "")

    config = load_project_config(tmp_path)

    assert config.name == tmp_path.name
    assert config.gate.is_empty
    assert config.features.file == DEFAULT_FEATURES_FILE
    assert config.features.max_attempts == DEFAULT_MAX_ATTEMPTS
    assert config.features.eval_every == DEFAULT_EVAL_EVERY
    assert config.guard.no_cheats == DEFAULT_NO_CHEATS
    assert config.agents.model_floor == MODEL_TIERS[0]
    assert config.agents.model_ceil == MODEL_TIERS[-1]


def test_a_single_command_may_be_a_bare_string(tmp_path):
    """`test = "pytest"` is the obvious thing to write; accept it."""
    write_config(tmp_path, '[gate]\ntest = "pytest"\n')

    config = load_project_config(tmp_path)

    assert config.gate.test == ("pytest",)


# MARK: - The protection invariant


def test_the_config_itself_is_always_protected(tmp_path):
    """An agent that can edit backporcher.toml can rewrite its own gate to `true`."""
    write_config(tmp_path, '[guard]\nprotected = ["src/"]\n')

    config = load_project_config(tmp_path)

    assert CONFIG_FILENAME in config.guard.protected
    for always in ALWAYS_PROTECTED:
        assert always in config.guard.protected


def test_a_repo_cannot_unprotect_the_config_by_listing_other_paths(tmp_path):
    write_config(tmp_path, "[guard]\nprotected = []\n")

    config = load_project_config(tmp_path)

    assert CONFIG_FILENAME in config.guard.protected


def test_declared_protected_paths_are_added_not_substituted(tmp_path):
    write_config(tmp_path, '[guard]\nprotected = ["TestPlans/"]\n')

    protected = load_project_config(tmp_path).guard.protected

    assert "TestPlans/" in protected
    assert CONFIG_FILENAME in protected
    assert len(protected) == len(set(protected)), "no duplicates"


def test_listing_an_always_protected_path_does_not_duplicate_it(tmp_path):
    write_config(tmp_path, f'[guard]\nprotected = ["{CONFIG_FILENAME}", ".github/"]\n')

    protected = load_project_config(tmp_path).guard.protected

    assert protected.count(CONFIG_FILENAME) == 1
    assert protected.count(".github/") == 1


# MARK: - Gate ordering


def test_the_gate_runs_build_then_test_then_lint():
    """A compile error makes every test failure after it noise."""
    gate = GateConfig(build=("b",), test=("t",), lint=("l",))

    assert gate.all_commands() == (("build", "b"), ("test", "t"), ("lint", "l"))


def test_an_empty_gate_knows_it_is_empty():
    assert GateConfig().is_empty
    assert not GateConfig(test=("pytest",)).is_empty


# MARK: - Refusals


def test_a_missing_config_names_the_fix(tmp_path):
    with pytest.raises(ProjectConfigError, match="backporcher init"):
        load_project_config(tmp_path)


def test_invalid_toml_is_reported_as_such(tmp_path):
    write_config(tmp_path, "[project\nname =")

    with pytest.raises(ProjectConfigError, match="not valid TOML"):
        load_project_config(tmp_path)


@pytest.mark.parametrize(
    "body,expected",
    [
        ('[agents]\nmodel_floor = "gpt-9"\n', "model_floor"),
        ('[agents]\nmodel_ceil = "turbo"\n', "model_ceil"),
        ("[agents]\nmax_parallel = 0\n", "max_parallel"),
        ("[features]\nmax_attempts = -1\n", "max_attempts"),
        ("[features]\neval_every = 0\n", "eval_every"),
        ("[gate]\ntest = [1, 2]\n", "gate].test"),
        ('[agents]\ndefault_backend = ""\n', "default_backend"),
    ],
)
def test_a_bad_value_names_its_key(tmp_path, body, expected):
    write_config(tmp_path, body)

    with pytest.raises(ProjectConfigError, match=expected):
        load_project_config(tmp_path)


def test_a_floor_above_the_ceiling_is_refused(tmp_path):
    write_config(tmp_path, '[agents]\nmodel_floor = "opus"\nmodel_ceil = "haiku"\n')

    with pytest.raises(ProjectConfigError, match="above model_ceil"):
        load_project_config(tmp_path)


@pytest.mark.parametrize("features_file", ["/etc/passwd", "../outside/features.json"])
def test_the_features_file_must_stay_inside_the_repo(tmp_path, features_file):
    write_config(tmp_path, f'[features]\nfile = "{features_file}"\n')

    with pytest.raises(ProjectConfigError, match="inside the repo"):
        load_project_config(tmp_path)


def test_a_non_table_section_is_refused(tmp_path):
    write_config(tmp_path, 'gate = "cargo test"\n')

    with pytest.raises(ProjectConfigError, match=r"\[gate\] must be a table"):
        load_project_config(tmp_path)


# MARK: - Finding the repo root


def test_find_project_root_walks_up(tmp_path):
    write_config(tmp_path, FULL_CONFIG)
    deep = tmp_path / "src" / "nested" / "deeper"
    deep.mkdir(parents=True)

    assert find_project_root(deep) == tmp_path.resolve()


def test_find_project_root_returns_none_outside_a_project(tmp_path):
    """None means 'not a backporcher repo', which is not the same problem as a
    broken config and should not be reported as one."""
    assert find_project_root(tmp_path) is None


def test_find_project_root_finds_the_nearest_one(tmp_path):
    write_config(tmp_path, '[project]\nname = "outer"\n')
    inner = tmp_path / "vendor" / "inner"
    write_config(inner, '[project]\nname = "inner"\n')

    assert find_project_root(inner) == inner.resolve()


def test_parse_accepts_a_dict_without_touching_the_disk(tmp_path):
    """`init` and the tests need to validate a config before it is a file."""
    config = parse_project_config({"project": {"name": "in-memory"}}, tmp_path)

    assert config.name == "in-memory"
