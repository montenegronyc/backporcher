"""`backporcher init` — write a first `backporcher.toml` for a repo."""

from __future__ import annotations

import sys
from pathlib import Path

from .cli_render import console
from .project_config import CONFIG_FILENAME, ProjectConfigError, load_project_config
from .project_init import detect_gate, ensure_ignored, ignore_lines_for, render_config


def cmd_init(args):
    """Detect the repo's build, test and lint commands and write the config."""
    out = console()
    root = Path(args.repo or ".").resolve()
    if not (root / ".git").exists():
        out.print(f"[failure]{root} is not the root of a git repository.[/failure] backporcher needs one.")
        sys.exit(1)

    target = root / CONFIG_FILENAME
    if target.exists() and not args.force:
        out.print(f"[failure]{target} already exists.[/failure] Edit it, or pass --force to overwrite it.")
        sys.exit(1)

    gate = detect_gate(root)
    target.write_text(render_config(root.name, gate))
    try:
        load_project_config(root)  # what init writes must load, or init is the bug
    except ProjectConfigError as e:
        out.print(f"[failure]init wrote a config that does not load: {e}[/failure]")
        sys.exit(1)
    ignored = ensure_ignored(root, ignore_lines_for(gate))

    out.print(f"Wrote [accent]{target}[/accent] (detected: {', '.join(gate.stacks) or 'nothing'})")
    for stage, commands in (("build", gate.build), ("test", gate.test), ("lint", gate.lint)):
        out.print(f"  {stage:<5} {', '.join(commands) or '[muted]none[/muted]'}")
    if ignored:
        out.print(f"Added to .gitignore: [accent]{' '.join(ignored)}[/accent]")
    for todo in gate.todos:
        out.print(f"[failure]TODO[/failure] {todo}")
    out.print()
    out.print("Next: check \\[gate] runs green by hand, commit the config, then `backporcher plan`.")
