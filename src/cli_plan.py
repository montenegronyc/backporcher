"""`backporcher plan` — create or inspect a repo's feature list.

The feature list is where a run's quality is decided. The harness's planner
contract says it plainly: the harness runs whatever this file says, unattended,
for as long as it takes, so the list's quality caps the result. This command
therefore writes a *skeleton with the contract in it* rather than guessing at
features — a generated placeholder nobody reads would be worse than an empty
file.

`--from-issues` is the alternate source: labelled GitHub issues become feature
entries, which is how issue mode survives now that there is one orchestrator.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .cli_render import console
from .feature_model import DEFAULT_DIFFICULTY, Feature
from .features import FEATURES_VERSION, FeatureError, FeatureStore
from .project_config import ProjectConfigError, find_project_root, load_project_config

#: The example that goes into a new feature list, as a comment-free JSON
#: document. It is deliberately a real, runnable shape rather than lorem ipsum:
#: the first thing anyone does is edit it in place.
SKELETON_GOAL = "One sentence: what is true about this project when the run is done."

SKELETON_FEATURE = {
    "id": "AREA-001",
    "title": "A short name for the change",
    "area": "",
    "difficulty": DEFAULT_DIFFICULTY,
    "behavior": (
        "ONE observable, checkable sentence. Name the inputs and the measured outcome, never the implementation."
    ),
    "verify": "a shell command, run from the repo root; exit 0 means pass",
    "depends_on": [],
    "review": False,
    "passes": False,
    "blocked": False,
    "notes": [],
    "passed_at": None,
}

#: Printed after writing a skeleton. The three rules that most often go wrong,
#: taken from harness/PLANNER_CONTRACT.md.
CONTRACT_REMINDER = """
[accent]Three things decide whether this list is any good:[/accent]

  [accent]1.[/accent] `behavior` names a measured outcome, not an implementation.
     [success]good[/success]  "ffprobe reports r_frame_rate 25/1 for the output"
     [failure]bad[/failure]   "add a FrameResampler class"

  [accent]2.[/accent] `verify` fails today. The test it names usually does not exist
     yet — the agent writes it. A verify that already passes proves nothing,
     and a verify that matches zero tests passes vacuously. Prefer a runner
     that fails when nothing matched.

  [accent]3.[/accent] One feature is one shift. If the behavior needs the word "and",
     split it. `difficulty` picks the model (trivial/standard/hard), and each
     rejection escalates a tier, so an honest guess costs at most one shift.

Set [accent]review = true[/accent] where a green test could still hide a serious bug.
"""


def _resolve_config(args):
    """Find the repo's config, or exit with the reason."""
    out = console()
    root = Path(args.repo) if getattr(args, "repo", None) else find_project_root()
    if root is None:
        out.print(
            "[failure]Not inside a backporcher project.[/failure] Run `backporcher init` in the repo, or pass --repo."
        )
        sys.exit(1)
    try:
        return load_project_config(root)
    except ProjectConfigError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)


def cmd_plan(args):
    """Write a feature-list skeleton, or show what the current list contains."""
    out = console()
    config = _resolve_config(args)
    store = FeatureStore(config.features_path, config.features.max_attempts, repo_root=config.root)

    if args.show:
        _show(out, store, config)
        return

    if config.features_path.exists() and not args.force:
        out.print(
            f"[failure]{config.features_path} already exists.[/failure] Edit it, or pass --force to overwrite it."
        )
        sys.exit(1)

    if args.from_issues:
        _plan_from_issues(out, store, config, args.from_issues)
        return

    document = {
        "version": FEATURES_VERSION,
        "goal": SKELETON_GOAL,
        "features": [dict(SKELETON_FEATURE)],
    }
    config.features_path.parent.mkdir(parents=True, exist_ok=True)
    config.features_path.write_text(json.dumps(document, indent=2) + "\n")

    out.print(f"Wrote a feature-list skeleton to [accent]{config.features_path}[/accent]")
    out.print(CONTRACT_REMINDER)


def _plan_from_issues(out, store: FeatureStore, config, repo_full_name: str) -> None:
    """Populate the feature list from labelled GitHub issues."""
    from .config import load_config  # noqa: PLC0415

    try:
        issues = _collect_issues(load_config(), repo_full_name)
    except ProjectConfigError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)

    if not issues:
        out.print(f"[muted]No unclaimed `backporcher` issues in {repo_full_name}.[/muted]")
        return

    features = features_from_issues(issues)
    store.save(features, goal=f"Close the open `backporcher` issues in {repo_full_name}.")

    out.print(f"Wrote [accent]{len(features)}[/accent] feature(s) to [accent]{config.features_path}[/accent]")
    for feature in features:
        out.print(f"  [muted]{feature.id}[/muted] {feature.title}")
    out.print()
    out.print(
        "[failure]Every one of these is gate-only:[/failure] an issue's prose cannot become a\n"
        "test command, so `verify` is empty and the repo-wide gate is the only judge. It\n"
        "will catch a regression; it cannot tell whether the feature was built. Fill in a\n"
        "`verify` per feature before starting a long run."
    )


def _show(out, store: FeatureStore, config) -> None:
    """Print the list's shape: counts, what is next, and what is stuck."""
    try:
        features = store.load()
    except FeatureError as e:
        out.print(f"[failure]{e}[/failure]")
        sys.exit(1)

    status = store.status(features)
    out.print(f"[accent]{config.name}[/accent]  {status}  ({status.remaining} remaining)")
    out.print()

    nxt = store.next_workable(features)
    if nxt:
        model = store.pick_model(nxt, config.agents.model_floor, config.agents.model_ceil)
        attempt = store.attempt_count(nxt.id)
        attempted = f", attempt {attempt + 1}/{config.features.max_attempts}" if attempt else ""
        out.print(f"[accent]Next:[/accent] {nxt.id} — {nxt.title} [muted](model {model}{attempted})[/muted]")
    elif status.remaining:
        out.print(
            "[failure]Nothing workable, but features remain.[/failure] "
            "Every remaining feature is waiting on a blocked dependency."
        )
    else:
        out.print("[success]Nothing left to do.[/success]")

    gate_only = [f for f in features if f.is_gate_only]
    if gate_only:
        out.print()
        out.print(
            f"[failure]{len(gate_only)} of {len(features)} feature(s) have no `verify`.[/failure] "
            "The repo-wide gate is\ntheir only judge, so it cannot tell whether they were actually built: "
            f"{', '.join(f.id for f in gate_only[:8])}"
            f"{'…' if len(gate_only) > 8 else ''}"
        )

    blocked = [f for f in features if f.blocked]
    if blocked:
        out.print()
        out.print("[accent]Blocked — these need a decision from you:[/accent]")
        for feature in blocked:
            last = feature.notes[-1] if feature.notes else "(no reason recorded)"
            out.print(f"  [failure]{feature.id}[/failure] {feature.title}\n    [muted]{last}[/muted]")


def features_from_issues(issues) -> list[Feature]:
    """Turn labelled GitHub issues into feature entries.

    The title becomes the `title` and the body the `behavior`, but `verify`
    cannot be inferred from prose, so it is left empty — a gate-only feature.
    The caller must say so out loud: an issue-sourced run is judged by the
    repo-wide gate, which catches a regression but cannot tell whether the
    feature was actually built. Filling in a `verify` per feature is the single
    biggest improvement available to such a list.
    """
    return [
        Feature(
            id=f"ISSUE-{issue.number}",
            title=issue.title or f"Issue #{issue.number}",
            behavior=(issue.body or "").strip() or issue.title or "",
            verify="",
            difficulty=DEFAULT_DIFFICULTY,
        )
        for issue in issues
    ]


def _collect_issues(config, repo_full_name: str):
    """Fetch labelled issues for *repo_full_name* from the sync CLI."""
    import asyncio  # noqa: PLC0415

    from .github import find_new_issues  # noqa: PLC0415

    allowed = set(config.allowed_github_users)
    if not allowed:
        raise ProjectConfigError(
            "BACKPORCHER_ALLOWED_USERS is empty, so no issue author is trusted. Set it before using --from-issues."
        )
    return asyncio.run(find_new_issues(repo_full_name, allowed))
