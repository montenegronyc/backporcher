"""macOS host concerns: keeping the machine awake for an unattended run.

Backporcher runs locally now, which means the laptop lid, Energy Saver and the
display sleep timer are all in the failure path. The harness solved this in
`start.sh` by re-executing itself under `caffeinate`; this is the same trick, in
Python, so a long `backporcher run` survives a closed lid.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys

log = logging.getLogger("backporcher.mac")

#: Set in the child's environment so the re-exec happens exactly once.
CAFFEINATE_SENTINEL = "BACKPORCHER_CAFFEINATED"

#: -i no idle sleep, -m no disk sleep, -s no system sleep.
#: Deliberately NOT -d: the display may sleep. This is an unattended run, and
#: keeping a laptop's screen lit for sixty hours is a real cost.
CAFFEINATE_FLAGS = ("-i", "-m", "-s")


def reexec_under_caffeinate(argv: list[str] | None = None) -> None:
    """Replace this process with itself wrapped in `caffeinate`, once.

    Returns normally (doing nothing) when the re-exec is unnecessary or
    impossible: already wrapped, not on macOS, or no `caffeinate` on PATH. It
    never raises — failing to prevent sleep is worth a warning, not a dead run.
    """
    if os.environ.get(CAFFEINATE_SENTINEL):
        return
    if sys.platform != "darwin":
        log.debug("Not macOS; no sleep prevention applied")
        return

    caffeinate = shutil.which("caffeinate")
    if caffeinate is None:
        log.warning("caffeinate not found on PATH — the machine may sleep mid-run")
        return

    args = argv if argv is not None else [sys.executable, "-m", "src.cli", *sys.argv[1:]]
    os.environ[CAFFEINATE_SENTINEL] = "1"
    log.info("Re-executing under caffeinate to keep the machine awake")
    try:
        os.execv(caffeinate, [caffeinate, *CAFFEINATE_FLAGS, *args])
    except OSError as e:
        # exec failed, so we are still here. Carry on uncaffeinated.
        del os.environ[CAFFEINATE_SENTINEL]
        log.warning("Could not re-exec under caffeinate (%s) — the machine may sleep", e)
