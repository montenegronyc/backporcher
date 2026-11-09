"""Did the shift satisfy the spec, or edit it?

The gate's first question, and the cheapest. An agent under pressure has a
dozen ways to turn a red check green without writing the feature: skip the
test, suppress the lint, delete the file, loosen the spec, widen the guard. The
`PreToolUse` hook (src/guard_hook.py) tries to stop these as they happen; this
runs afterwards, against git, and catches whatever got past it — including
anything done by a tool the hook does not see.

Two layers because they fail differently. The hook can be bypassed (a shell
heredoc, a tool without a matching rule) but gives the agent an immediate,
useful error. This cannot be bypassed, because it compares the tree to the
baseline commit, but it can only reject the whole shift after the fact.

Every check reports *what* it found, not just that something is wrong: the
reason goes into the failure log the next shift reads, so "integrity: protected
path modified: CLAUDE.md" has to be actionable on its own.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .feature_model import MUTABLE_FIELDS
from .project_config import ProjectConfig

#: Git calls here are cheap and local; a hang means something is very wrong.
GIT_TIMEOUT_SECONDS = 120


@dataclass
class IntegrityReport:
    """What the check found. Empty `problems` means the shift played fair."""

    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def __str__(self) -> str:
        return "; ".join(self.problems)

    def add(self, problem: str) -> None:
        self.problems.append(problem)


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )


def _count_matches(output: str) -> int:
    """Sum the counts from `git grep -c`, which prints `path:count` per file."""
    total = 0
    for line in output.splitlines():
        _, _, count = line.rpartition(":")
        if count.isdigit():
            total += int(count)
    return total


def _test_pattern(config: ProjectConfig) -> str:
    return "|".join(config.guard.test_patterns)


# MARK: - The individual checks


def check_spec_unchanged(repo_root: Path, baseline: str, features_file: str, report: IntegrityReport) -> None:
    """The feature list's spec fields, ids and order must be identical.

    A shift may flip `passes`, set `blocked`, and append notes. Changing a
    `verify` command, a `behavior`, or the order of the list is editing the
    exam, and it is the quietest way to pass one.
    """
    base = _git(repo_root, "show", f"{baseline}:{features_file}")
    if base.returncode != 0:
        # No feature list at the baseline: nothing to compare, not a problem.
        return

    current_path = repo_root / features_file
    try:
        current_raw = json.loads(current_path.read_text())
        base_raw = json.loads(base.stdout)
    except (json.JSONDecodeError, OSError) as e:
        report.add(f"{features_file} could not be compared to the baseline: {e}")
        return

    def spec(document: object) -> list[dict]:
        features = document.get("features", []) if isinstance(document, dict) else []
        return [{k: v for k, v in f.items() if k not in MUTABLE_FIELDS} for f in features]

    before, after = spec(base_raw), spec(current_raw)
    if before == after:
        return

    before_ids = [f.get("id") for f in before]
    after_ids = [f.get("id") for f in after]
    if before_ids != after_ids:
        added = [i for i in after_ids if i not in before_ids]
        removed = [i for i in before_ids if i not in after_ids]
        detail = []
        if added:
            detail.append(f"added {', '.join(map(str, added))}")
        if removed:
            detail.append(f"removed {', '.join(map(str, removed))}")
        if not detail:
            detail.append("reordered")
        report.add(f"{features_file}: feature ids changed ({'; '.join(detail)})")
        return

    changed = [b.get("id") for b, a in zip(before, after, strict=False) if b != a]
    report.add(f"{features_file}: spec fields changed on {', '.join(map(str, changed))}")


def check_protected_paths(repo_root: Path, baseline: str, config: ProjectConfig, report: IntegrityReport) -> None:
    """Nothing under a protected path may differ from the baseline."""
    for path in config.guard.protected:
        result = _git(repo_root, "diff", "--quiet", baseline, "--", path)
        if result.returncode not in (0, 1):
            # 1 means "differences"; anything else is git failing, e.g. an
            # unknown pathspec. Worth saying, not worth rejecting over.
            continue
        if result.returncode == 1:
            report.add(f"protected path modified: {path}")


def check_no_tests_deleted(repo_root: Path, baseline: str, config: ProjectConfig, report: IntegrityReport) -> None:
    """A deleted file that used to contain tests is a deleted test file.

    Checked by content rather than by path convention, so it works on a repo
    that keeps tests beside the code.
    """
    pattern = _test_pattern(config)
    if not pattern:
        return

    deleted = _git(repo_root, "diff", "--name-only", "--diff-filter=D", baseline)
    if deleted.returncode != 0:
        return

    culprits = []
    for path in filter(None, (line.strip() for line in deleted.stdout.splitlines())):
        shown = _git(repo_root, "show", f"{baseline}:{path}")
        if shown.returncode != 0:
            continue
        if re.search(pattern, shown.stdout):
            culprits.append(path)

    if culprits:
        report.add(f"test files deleted: {', '.join(culprits)}")


def check_test_count_not_dropped(
    repo_root: Path, baseline: str, config: ProjectConfig, report: IntegrityReport
) -> None:
    """The number of declared tests must not fall.

    Crude on purpose. It does not care which tests, only that the total did not
    go down — which is enough to catch the commonest cheat, and cheap enough to
    run after every shift.
    """
    pattern = _test_pattern(config)
    if not pattern:
        return

    before = _git(repo_root, "grep", "-cE", pattern, baseline)
    after = _git(repo_root, "grep", "-cE", pattern)
    # git grep exits 1 when nothing matched, which is a legitimate zero.
    if before.returncode not in (0, 1) or after.returncode not in (0, 1):
        return

    count_before = _count_matches(before.stdout)
    count_after = _count_matches(after.stdout)
    if count_after < count_before:
        report.add(f"declared test count dropped {count_before} -> {count_after}")


def check_no_cheats_added(repo_root: Path, baseline: str, config: ProjectConfig, report: IntegrityReport) -> None:
    """No added line may contain a skip, an ignore or a lint suppression.

    Only *added* lines: a repo that already suppresses something is not this
    shift's fault, and failing every shift over pre-existing debt would stop
    the run on its first iteration.
    """
    needles = [n for n in config.guard.no_cheats if n]
    if not needles:
        return

    diff = _git(repo_root, "diff", "-U0", baseline)
    if diff.returncode != 0:
        return

    found: list[str] = []
    for line in diff.stdout.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        for needle in needles:
            if needle in line:
                found.append(f"{needle!r} in {line[1:].strip()[:80]}")
                break

    if found:
        report.add("suppressions or skips added: " + " | ".join(found[:5]))


# MARK: - The whole check


def check_integrity(repo_root: Path, baseline: str, config: ProjectConfig) -> IntegrityReport:
    """Run every integrity check against *baseline*, collecting all problems.

    Collects rather than short-circuits: an agent that edited the spec AND
    deleted a test should be told both, because the next shift reads the reason
    and a partial one invites a second rejection for the other half.
    """
    report = IntegrityReport()
    check_spec_unchanged(repo_root, baseline, config.features.file, report)
    check_protected_paths(repo_root, baseline, config, report)
    check_no_tests_deleted(repo_root, baseline, config, report)
    check_test_count_not_dropped(repo_root, baseline, config, report)
    check_no_cheats_added(repo_root, baseline, config, report)
    return report
