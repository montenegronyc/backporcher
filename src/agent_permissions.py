"""What an unattended agent may run without asking, and what it may never run.

A shift runs `claude -p` with nobody watching. Every shell command that matches
no rule is refused, so a shift that cannot run its own tests either gives up or
"verifies" by reading the code. Interactively the same gap is worse: each
unmatched command is a permission prompt, and the first Shipular run stalled on
one roughly every second command until the list below existed (shipular-harness
commit f5a7fef — about half of 282 shell calls matched nothing, almost all of
them `echo`, `date`, `sed -n`, chained after a test run).

Three sources, merged in this order:

1. ``BASE_ALLOW`` — reading, editing, committing, and the inert shell commands
   agents chain together. The same in every repo.
2. The repo's ``[gate]`` commands. An agent must be able to run whatever the
   gate will run, or it cannot see the failure the gate will reject it for.
3. ``[agents].allow`` in ``backporcher.toml`` — that repo's extra tools.

``BASE_DENY`` cannot be loosened by a repo, only added to, like
``ALWAYS_PROTECTED``. It is a speed bump, not a wall: anything that runs
arbitrary code (a test suite, an interpreter) can reach these commands
indirectly. The wall is the gate — integrity check plus rollback of the whole
shift — and the fact that nothing here hands an agent a credential it would not
otherwise have. The deny list exists so the *obvious* route to a push or a
reset fails loudly instead of succeeding quietly.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .project_config import ProjectConfig

#: Tools and commands every shift may use without asking.
BASE_ALLOW: tuple[str, ...] = (
    "Read",
    "Glob",
    "Grep",
    "Edit",
    "Write",
    "Task",
    "Agent",
    # git: look, stage, commit. Never move history — see BASE_DENY.
    "Bash(git status:*)",
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git add:*)",
    "Bash(git commit:*)",
    "Bash(git rev-parse:*)",
    "Bash(git ls-files:*)",
    "Bash(git grep:*)",
    "Bash(git blame:*)",
    # Inert shell, the glue agents put between real commands.
    "Bash(ls:*)",
    "Bash(cat:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
    "Bash(grep:*)",
    "Bash(rg:*)",
    "Bash(find:*)",
    "Bash(wc:*)",
    "Bash(echo:*)",
    "Bash(printf:*)",
    "Bash(date:*)",
    "Bash(sleep:*)",
    "Bash(sed -n:*)",
    "Bash(sort:*)",
    "Bash(uniq:*)",
    "Bash(diff:*)",
    "Bash(stat:*)",
    "Bash(pwd:*)",
    "Bash(cd:*)",
    "Bash(mkdir:*)",
    "Bash(touch:*)",
    "Bash(which:*)",
    "Bash(pgrep:*)",
    "Bash(test:*)",
    "Bash(true:*)",
)

#: Never, in any repo. History-moving git, network fetches, privilege.
BASE_DENY: tuple[str, ...] = (
    "Bash(git push:*)",
    "Bash(git reset:*)",
    "Bash(git rebase:*)",
    "Bash(git checkout:*)",
    "Bash(git switch:*)",
    "Bash(git restore:*)",
    "Bash(git stash:*)",
    "Bash(git clean:*)",
    "Bash(git tag:*)",
    "Bash(git branch -D:*)",
    "Bash(git remote:*)",
    "Bash(rm -rf:*)",
    "Bash(sudo:*)",
    "Bash(curl:*)",
    "Bash(wget:*)",
    "Bash(gh:*)",
    "WebFetch",
    "WebSearch",
)

#: Leading words that run *another* command. Allowing one by its first word
#: would allow everything, so a gate command starting with one of these is
#: allowed only verbatim.
COMMAND_RUNNERS: frozenset[str] = frozenset({"sh", "bash", "zsh", "env", "sudo", "xargs", "nohup", "time", "exec"})


def gate_command_rule(command: str) -> str:
    """The permission rule that lets an agent run *command* and its variants.

    ``cargo test -q`` becomes ``Bash(cargo:*)``, because the agent will run
    ``cargo test some_name`` and ``cargo build`` too, and refusing those teaches
    it nothing. A command that starts with a runner (``bash scripts/ci.sh``) is
    allowed only as written.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    if not words:
        raise ValueError("an empty gate command has no permission rule")
    if words[0] in COMMAND_RUNNERS:
        return f"Bash({command.strip()}:*)"
    return f"Bash({words[0]}:*)"


def _ordered_union(*groups: tuple[str, ...]) -> list[str]:
    return list(dict.fromkeys(rule for group in groups for rule in group))


def agent_permissions(config: ProjectConfig) -> dict[str, list[str]]:
    """The ``permissions`` block of the settings every agent of this repo runs under."""
    gate_rules = tuple(gate_command_rule(command) for _, command in config.gate.all_commands())
    deny = _ordered_union(BASE_DENY, config.agents.deny)
    # A gate command whose rule would undo a denial (`git push` as a "test")
    # does not get to: deny wins in Claude Code anyway, but leaving the pair in
    # both lists makes the settings file lie about what is allowed.
    allow = [rule for rule in _ordered_union(BASE_ALLOW, gate_rules, config.agents.allow) if rule not in deny]
    return {"allow": allow, "deny": deny}
