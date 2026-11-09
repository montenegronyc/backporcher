"""Terminal design tokens.

Three tiers, same as the web theme this replaces: primitives (the raw palette)
→ semantic roles → component tokens. Nothing downstream writes a colour name;
`cli_render` consumes semantic and component tokens only, so re-skinning the CLI
is a values pass in this file.

The palette deliberately names no background. A terminal's background belongs to
the user, and the retired web dashboard's cream (#F5F5DC) would fight every dark
theme it met. The warm accent survives as `amber`, which is the one piece of the
old identity worth carrying over.
"""

from __future__ import annotations

from rich.theme import Theme

# MARK: - Tier 1: primitives

#: rich colour names, so they resolve against the user's own terminal palette
#: rather than hard-coded truecolor values.
PALETTE: dict[str, str] = {
    "amber": "dark_orange3",
    "red": "red3",
    "green": "green4",
    "blue": "deep_sky_blue4",
    "grey": "grey50",
    "grey_dim": "grey37",
    "plain": "default",
}

# MARK: - Tier 2: semantic roles

SEMANTIC: dict[str, str] = {
    "accent": f"bold {PALETTE['amber']}",
    "active": f"bold {PALETTE['amber']}",
    "waiting": PALETTE["grey"],
    "attention": f"bold {PALETTE['blue']}",
    "success": PALETTE["green"],
    "failure": f"bold {PALETTE['red']}",
    "muted": PALETTE["grey_dim"],
    "text": PALETTE["plain"],
}

# MARK: - Tier 3: component tokens

#: One token per task state, including the hold pseudo-states. The badge text
#: itself lives in cli_render; this is only how it is painted.
STATUS_STYLES: dict[str, str] = {
    "queued": "waiting",
    "working": "active",
    "pr_created": "attention",
    "reviewing": "attention",
    "reviewed": "attention",
    "ci_passed": "success",
    "retrying": "active",
    "completed": "success",
    "failed": "failure",
    "cancelled": "muted",
    # holds
    "merge_approval": "accent",
    "dispatch_approval": "accent",
    "user_hold": "accent",
    "conflict_hold": "accent",
    "circuit_breaker": "failure",
}

TABLE_TOKENS: dict[str, str] = {
    "header": "accent",
    "border": "muted",
    "label": "muted",
    "value": "text",
    "id": "muted",
    "repo": "text",
    "summary": "text",
    "link": "attention",
}

#: The rich Theme every console in the CLI is built with, so a style name used
#: in markup (`[success]ok[/success]`) resolves to the tokens above.
#:
#: Component tokens name a semantic role rather than a colour, which is the
#: whole point of the tier — but rich parses theme *values* as real styles, so
#: the indirection is resolved here instead of being handed to rich as the
#: literal string "accent".
CONSOLE_THEME = Theme(
    {
        **SEMANTIC,
        **{f"token.{name}": SEMANTIC[role] for name, role in TABLE_TOKENS.items()},
    }
)


def style_for_status(status: str, hold: str | None = None) -> str:
    """Semantic style name for a task's state. A hold outranks the status."""
    if hold:
        return STATUS_STYLES.get(hold, "accent")
    return STATUS_STYLES.get(status, "text")
