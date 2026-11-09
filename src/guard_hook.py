"""A `PreToolUse` hook: stop a cheat before it is written, not after.

Installed into the agent's own Claude Code settings for the duration of a
shift. It reads the tool call on stdin and exits 2 to refuse it, with the reason
on stderr where the agent will read it.

This is the first of two layers. It can be bypassed — a shell heredoc, a tool
whose shape no rule here matches — and that is fine, because
`src/integrity.py` runs afterwards against git and cannot be. What this layer
buys is a *useful* failure: the agent is told "that file is protected, block the
feature instead" while it can still do something about it, rather than having
eight hours of work discarded at the end of the shift.

The refusal messages therefore all end in what to do next. An agent that is
merely blocked tries the same thing another way.

Run as: `python -m src.guard_hook`
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from .project_config import ProjectConfigError, find_project_root, load_project_config
from .run_state import ROLE_CODER, ROLE_EVALUATOR, RunState

#: Exit codes Claude Code assigns meaning to.
ALLOW = 0
BLOCK = 2

#: Tools that write to a file. `file_path` or `notebook_path` names the target.
WRITE_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})

#: Files a coder may write even though they sit under a protected path. The
#: shift log is the whole point of the relay — each shift tells the next one
#: what it found — so it cannot be protected from the thing that writes it.
CODER_WRITABLE = ("progress.md",)

#: What an evaluator may write. It reviews; it does not fix.
EVALUATOR_WRITABLE = ("reviews/",)

#: Git subcommands reserved for the harness. An agent that can push, reset or
#: amend can defeat the rollback that makes rejection safe, and an agent that
#: can tag can move the baseline the integrity check compares against.
RESERVED_GIT = re.compile(
    r"\bgit\s+(-C\s+\S+\s+)?(push|reset|rebase|checkout|switch|stash|clean|tag|restore|filter-branch|"
    r"commit\s+[^\n]*--amend)\b"
)

#: Shell constructs that write to a file, used to catch an edit made by
#: redirection rather than by an edit tool.
SHELL_WRITE = re.compile(r"(>>?|\btee\b|\bsed\s+-i|\bperl\s+-i|\bmv\b|\bcp\b|\brm\b|\btruncate\b|\bdd\b)")

#: Bypassing the repo's own commit hooks is bypassing the repo's own rules.
NO_VERIFY = "--no-verify"


def _fail_open(message: str) -> None:
    """Allow the call, having said why the guard could not judge it.

    A guard that cannot find its configuration must not block everything: the
    agent would be unable to do anything at all and the shift would burn an
    attempt for no reason. The gate still runs afterwards, so nothing
    unprotected reaches the main branch.
    """
    print(f"backporcher guard: {message} (allowing)", file=sys.stderr)
    sys.exit(ALLOW)


def _block(message: str) -> None:
    print(f"BACKPORCHER GUARD: {message}", file=sys.stderr)
    sys.exit(BLOCK)


def _relative(path: str, root: Path) -> str:
    """The path as the repo sees it, whether it arrived absolute or relative."""
    if not path:
        return ""
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            return str(candidate.resolve().relative_to(root.resolve()))
        except ValueError:
            # Outside the repo entirely. Protected-path rules do not apply, and
            # it is not this hook's business to police the rest of the disk.
            return str(candidate)
    # `removeprefix`, NOT `lstrip("./")`. lstrip takes a SET of characters, so
    # it eats the leading dot of every dotfile: ".github/workflows/ci.yml"
    # became "github/workflows/ci.yml" and walked straight past a guard that
    # protects ".github/". The original harness guard had this bug too.
    return str(candidate).removeprefix("./")


def _is_protected(path: str, protected: tuple[str, ...]) -> str | None:
    """The protected entry *path* falls under, or None.

    An entry ending in "/" is a directory prefix; anything else must match the
    path exactly or be a parent directory of it.
    """
    for entry in protected:
        if entry.endswith("/"):
            if path == entry.rstrip("/") or path.startswith(entry):
                return entry
        elif path == entry or path.startswith(entry.rstrip("/") + "/"):
            return entry
    return None


def check_write(path: str, texts: list[str], role: str, config) -> None:
    """Judge a file-writing tool call."""
    protected = config.guard.protected
    features_file = config.features.file

    if role == ROLE_EVALUATOR:
        if not any(part in path for part in EVALUATOR_WRITABLE):
            _block(
                f"the evaluator may only write under {', '.join(EVALUATOR_WRITABLE)} (tried {path}). "
                "To act on a defect, reopen the feature instead of fixing it yourself."
            )
        return

    if path == features_file or path.endswith("/" + features_file):
        _block(
            f"{features_file} is the definition of done and is not edited by hand. "
            "A pass is recorded by running the feature's verify command; if the spec itself is "
            "wrong, block the feature with a precise reason instead."
        )

    entry = _is_protected(path, protected)
    if entry and not any(path.endswith(w) for w in CODER_WRITABLE):
        _block(
            f"{path} is protected by [guard].protected ({entry}). The spec, the test "
            "infrastructure, the lint config and this harness are not yours to change. If the "
            "feature genuinely needs one of them changed, block the feature and say which and why."
        )

    for needle in config.guard.no_cheats:
        for text in texts:
            if needle and needle in text:
                _block(
                    f"{needle!r} is not allowed. Fix the code or the test properly — never skip, "
                    "ignore or suppress. If the test is wrong, change what it asserts and say so "
                    "in your shift notes."
                )


def check_bash(command: str, role: str, config) -> None:
    """Judge a shell command."""
    if RESERVED_GIT.search(command):
        _block(
            "history-rewriting and remote git commands are reserved for the harness. Commit your "
            "work normally; the harness decides what to keep and what to push."
        )

    if NO_VERIFY in command:
        _block(f"{NO_VERIFY} skips the repo's own commit hooks, which exist for the same reason this guard does.")

    features_file = config.features.file
    if features_file in command and SHELL_WRITE.search(command):
        _block(
            f"{features_file} is not edited by hand or by shell redirection. A pass is recorded by "
            "running the feature's verify command."
        )

    if SHELL_WRITE.search(command):
        entry = next(
            (e for e in config.guard.protected if e in command and not any(w in command for w in CODER_WRITABLE)),
            None,
        )
        if entry:
            _block(
                f"that command writes to a protected path ({entry}). Protected paths are not "
                "changed by a shift, through an edit tool or a shell."
            )

    if role == ROLE_EVALUATOR and re.search(r"\bgit\s+(commit|add)\b", command):
        _block("the evaluator does not commit. Write your report and reopen any feature you found a defect in.")


def main() -> None:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, OSError) as e:
        _fail_open(f"could not read the tool call ({e})")
        return

    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}

    start = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    root = find_project_root(Path(start))
    if root is None:
        _fail_open(f"no backporcher.toml at or above {start}")
        return

    try:
        config = load_project_config(root)
    except ProjectConfigError as e:
        _fail_open(str(e))
        return

    state = RunState(config.features_path.parent / "state")
    role = os.environ.get("BACKPORCHER_ROLE") or state.role or ROLE_CODER

    if tool in WRITE_TOOLS:
        raw_path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        texts = [
            tool_input.get("content") or "",
            tool_input.get("new_string") or "",
            tool_input.get("new_source") or "",
            *[edit.get("new_string") or "" for edit in (tool_input.get("edits") or [])],
        ]
        check_write(_relative(raw_path, root), texts, role, config)
    elif tool == "Bash":
        check_bash(tool_input.get("command") or "", role, config)

    sys.exit(ALLOW)


if __name__ == "__main__":
    main()
