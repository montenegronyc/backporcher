"""The GitHub calls `backporcher issues` makes, all through the `gh` CLI.

Only the orchestrator talks to GitHub. Agents are denied `gh`, `git push` and
the network (src/agent_permissions.py), so nothing an issue's text says can
make an agent publish anything.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: Every gh call is a single HTTP round trip or a push; past this it is hung.
GH_TIMEOUT_SECONDS = 120
#: A push of a feature branch, which can carry a few hundred KB of diff.
PUSH_TIMEOUT_SECONDS = 300


class GitHubError(Exception):
    """A gh or git call failed. The message is what to tell the user."""


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    url: str
    state: str

    @property
    def is_open(self) -> bool:
        return self.state.upper() == "OPEN"


def _gh(args: list[str], cwd: Path, timeout: int = GH_TIMEOUT_SECONDS) -> str:
    try:
        result = subprocess.run(["gh", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise GitHubError("The `gh` CLI is not on PATH. Install it and run `gh auth login`.") from None
    except subprocess.TimeoutExpired:
        raise GitHubError(f"`gh {' '.join(args[:2])}` did not answer within {timeout}s.") from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise GitHubError(f"`gh {' '.join(args[:2])}` failed: {detail[-1] if detail else 'no output'}")
    return result.stdout


def repo_slug(repo_root: Path) -> str:
    """owner/name of the repo's GitHub remote, as gh resolves it."""
    return _gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], repo_root).strip()


def check_gh_signed_in(repo_root: Path) -> str | None:
    """None if gh can reach this repo, else why not."""
    try:
        repo_slug(repo_root)
    except GitHubError as e:
        return f"{e} Run `gh auth login`, and check the repo has a GitHub remote."
    return None


def fetch_issue(repo_root: Path, number: int) -> Issue:
    raw = _gh(["issue", "view", str(number), "--json", "number,title,body,url,state"], repo_root)
    data = json.loads(raw)
    return Issue(
        number=int(data["number"]),
        title=data.get("title") or f"Issue #{number}",
        body=(data.get("body") or "").strip(),
        url=data.get("url") or "",
        state=data.get("state") or "OPEN",
    )


def push_branch(worktree: Path, branch: str, branch_prefix: str) -> None:
    """Push *branch* to origin. Refuses any branch this tool did not create.

    A plain push, never a force-push: a later fix round adds commits on top.
    """
    if not branch.startswith(branch_prefix):
        raise GitHubError(f"Refusing to push {branch!r}: only {branch_prefix}* branches are pushed.")
    try:
        result = subprocess.run(
            ["git", "push", "-u", "origin", f"{branch}:{branch}"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            timeout=PUSH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise GitHubError(f"Pushing {branch} did not finish within {PUSH_TIMEOUT_SECONDS}s.") from None
    if result.returncode != 0:
        raise GitHubError(f"Pushing {branch} failed: {(result.stderr or result.stdout).strip()[-500:]}")


def find_open_pr(repo_root: Path, branch: str) -> str | None:
    """The URL of an open PR from *branch*, if one exists."""
    raw = _gh(["pr", "list", "--head", branch, "--state", "open", "--json", "url"], repo_root)
    prs = json.loads(raw or "[]")
    return prs[0]["url"] if prs else None


def open_pr(repo_root: Path, *, base: str, branch: str, title: str, body_file: Path) -> str:
    """Open a PR and return its URL. Reuses an open one for the same branch."""
    existing = find_open_pr(repo_root, branch)
    if existing:
        return existing
    out = _gh(
        ["pr", "create", "--base", base, "--head", branch, "--title", title, "--body-file", str(body_file)],
        repo_root,
    )
    urls = [line for line in out.splitlines() if line.startswith("http")]
    if not urls:
        raise GitHubError(f"`gh pr create` gave no PR URL: {out.strip()[-300:]}")
    return urls[-1]
