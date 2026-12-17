"""One git worktree per issue, so the user's checkout is never touched.

Each issue's branch is cut from a freshly fetched `origin/<base>`, which keeps
every PR independent of the others and of whatever the user has checked out.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .integrity import GIT_TIMEOUT_SECONDS

#: Longest slug taken from an issue title for the branch name.
MAX_SLUG_CHARS = 40


class WorktreeError(Exception):
    """A git step for an issue's worktree failed."""


def branch_name(prefix: str, number: int, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:MAX_SLUG_CHARS].strip("-")
    return f"{prefix}{number}-{slug}" if slug else f"{prefix}{number}"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, errors="replace", timeout=GIT_TIMEOUT_SECONDS
    )


def _must(result: subprocess.CompletedProcess[str], what: str) -> str:
    if result.returncode != 0:
        raise WorktreeError(f"{what} failed: {(result.stderr or result.stdout).strip()[-500:]}")
    return result.stdout.strip()


@dataclass
class IssueWorktree:
    """An issue's worktree and branch, and the commit it started from."""

    repo_root: Path
    path: Path
    branch: str
    base_sha: str

    @classmethod
    def create(cls, repo_root: Path, path: Path, branch: str, base_branch: str) -> IssueWorktree:
        _must(_git(repo_root, "fetch", "origin", base_branch), f"git fetch origin {base_branch}")
        base_sha = _must(_git(repo_root, "rev-parse", f"origin/{base_branch}"), "resolving the base")
        if path.exists():
            raise WorktreeError(f"{path} already exists. Remove it (or run with --resume, once built) first.")
        if _git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            raise WorktreeError(f"Branch {branch} already exists locally. Delete it or finish that run first.")
        path.parent.mkdir(parents=True, exist_ok=True)
        _must(_git(repo_root, "worktree", "add", "-b", branch, str(path), base_sha), "git worktree add")
        return cls(repo_root=repo_root, path=path, branch=branch, base_sha=base_sha)

    def head(self) -> str:
        return _must(_git(self.path, "rev-parse", "HEAD"), "git rev-parse HEAD")

    def commits_since(self, sha: str) -> int:
        return int(_must(_git(self.path, "rev-list", "--count", f"{sha}..HEAD"), "counting commits") or 0)

    def is_clean(self) -> bool:
        result = _git(self.path, "status", "--porcelain")
        return result.returncode == 0 and not result.stdout.strip()

    def leftovers(self) -> str:
        return _git(self.path, "status", "--short").stdout.strip()

    def roll_back_to(self, sha: str) -> None:
        """Discard everything after *sha*: commits, edits and new files."""
        _must(_git(self.path, "reset", "--hard", sha), "resetting the worktree")
        _must(_git(self.path, "clean", "-fd"), "cleaning the worktree")

    def log_since(self, sha: str) -> str:
        return _git(self.path, "log", "--oneline", "--no-decorate", f"{sha}..HEAD").stdout.strip()

    def messages_since(self, sha: str) -> str:
        return _must(_git(self.path, "log", "--reverse", "--format=%h %B", f"{sha}..HEAD"), "git log")

    def diff_since(self, sha: str) -> str:
        return _must(_git(self.path, "diff", "--no-ext-diff", "--no-color", f"{sha}..HEAD"), "git diff")

    def files_since(self, sha: str) -> list[str]:
        return _git(self.path, "diff", "--name-only", f"{sha}..HEAD").stdout.splitlines()

    def diffstat_since(self, sha: str) -> str:
        return _git(self.path, "diff", "--stat", f"{sha}..HEAD").stdout.strip()

    def remove(self) -> None:
        """Remove the worktree directory. The branch (and its commits) stay."""
        _must(_git(self.repo_root, "worktree", "remove", "--force", str(self.path)), "git worktree remove")
