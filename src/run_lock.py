"""A single-writer lock for a repo, so two runs cannot fight over one tree.

Extracted from the retired worker daemon, which is the only part of it worth
keeping. The need is sharper here than it was there: two `backporcher run`
processes in one repository would roll back each other's shifts, and the gate's
clean-tree check would catch that chaotically rather than cleanly.

The lock file stores `pid:container_id:starttime`, which distinguishes three
cases a bare PID cannot:

1. A different container (or machine) wrote it — the hostname differs.
2. The PID is dead — nothing holds the lock.
3. The PID is alive but is a DIFFERENT process that happens to have reused the
   number — the start time differs.
"""

from __future__ import annotations

import logging
import os
import socket
import subprocess
import zlib
from pathlib import Path

from .constants import TIMEOUT_PS_LOOKUP

log = logging.getLogger("backporcher.run_lock")

#: The lock file, relative to the directory passed to `acquire_run_lock`.
LOCK_FILENAME = "run.pid"


def _get_container_id() -> str:
    """Return a unique identifier for the current container lifecycle.

    Uses the hostname, which Docker sets to the container ID (short form) by
    default.  Falls back to reading the container ID from /proc/self/cgroup
    (cgroup v1) or /proc/self/mountinfo (cgroup v2).  Returns "" if running
    outside a container or detection fails.
    """

    hostname = socket.gethostname()
    # Docker short container IDs are 12 hex chars
    if len(hostname) == 12 and all(c in "0123456789abcdef" for c in hostname):
        return hostname

    # Fallback: parse container ID from cgroup (v1 format)
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            # e.g. "12:memory:/docker/abc123def456..."
            parts = line.split("/")
            for part in reversed(parts):
                if len(part) >= 12 and all(c in "0123456789abcdef" for c in part[:64]):
                    return part[:12]
    except OSError:
        pass

    return ""


def _get_proc_starttime(pid: int) -> str:
    """Return an opaque start-time stamp for a process, or "" if unknown.

    Two processes with the same PID but different start times are different
    processes: the PID was recycled and the lock holding it is stale. The value
    is only ever compared for equality, so its format does not matter as long as
    it is stable for a given process.

    On Linux this is field 22 of /proc/<pid>/stat. macOS has no /proc, so it
    falls back to a checksum of `ps -o lstart=`, the process's start date. Both
    are digit strings with no colon, because the PID file packs three fields
    separated by colons. An empty string means "could not tell" — never treat
    it as a match.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        # Fields are space-separated, but field 2 (comm) may contain spaces
        # and is enclosed in parentheses.  Skip past it.
        close_paren = stat.rfind(")")
        fields_after_comm = stat[close_paren + 2 :].split()
        # starttime is field 22 (1-indexed), which is index 19 after comm
        # (fields 1=pid, 2=comm already consumed, so 22 - 3 = 19)
        return fields_after_comm[19]
    except (OSError, IndexError):
        pass

    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_PS_LOOKUP,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if out.returncode != 0 or not out.stdout.strip():
        return ""
    # The PID file packs three fields as "pid:container:starttime", so the stamp
    # must not contain a colon — and `lstart` is a date, colons and all. Hash it:
    # the value is only ever compared for equality.
    return str(zlib.crc32(out.stdout.strip().encode()))


def acquire_run_lock(lock_dir: Path) -> Path | None:
    """Take the lock for this repo, or report that someone else holds it.

    Returns the pid_file Path on success, or None if another worker is running.

    The PID file stores ``pid:container_id:starttime``.  This handles two
    failure modes that the previous boot_id approach could not:

    1. **Container ID** — Docker sets the hostname to the container's short ID.
       On bind-mounted data dirs, a new container gets a new hostname, so a
       lock from a previous container is detected even though boot_id (read
       from the host kernel) stays the same.

    2. **Process start time** — field 22 of /proc/<pid>/stat gives the time
       the process started (in clock ticks since boot).  Even if the PID and
       container ID match (e.g. PID 1 in the same container after exec), a
       different start time means the lock holder was replaced.

    Backward compatible: parses old ``pid:boot_id`` and bare ``pid`` formats.
    """
    pid_file = Path(lock_dir) / LOCK_FILENAME
    pid_file.parent.mkdir(parents=True, exist_ok=True)

    current_container_id = _get_container_id()
    current_pid = os.getpid()
    current_starttime = _get_proc_starttime(current_pid)

    if pid_file.exists():
        raw = pid_file.read_text().strip()
        parts = raw.split(":")
        old_pid = int(parts[0])
        old_container_id = parts[1] if len(parts) > 1 else ""
        old_starttime = parts[2] if len(parts) > 2 else ""

        stale = False

        # Check 1: different container ID means different container lifecycle
        if old_container_id and current_container_id and old_container_id != current_container_id:
            log.warning(
                "Removing stale PID file from previous container (pid=%d, old=%s, new=%s)",
                old_pid,
                old_container_id[:12],
                current_container_id[:12],
            )
            stale = True

        # Check 2: same container (or no container ID) — verify process is alive
        if not stale:
            try:
                os.kill(old_pid, 0)
            except ProcessLookupError:
                log.warning("Removing stale PID file (pid=%d no longer running)", old_pid)
                stale = True
            except PermissionError:
                # Process exists but owned by different user.  In containers
                # this is common: PID 1 is root's init process, but the worker
                # runs as a non-root user.  Check starttime before giving up.
                pass
            # PID is alive (or PermissionError) — but is it the same process
            # that wrote the lock?
            if not stale and old_starttime:
                live_starttime = _get_proc_starttime(old_pid)
                if live_starttime and live_starttime != old_starttime:
                    log.warning(
                        "Removing stale PID file (pid=%d recycled: starttime %s→%s)",
                        old_pid,
                        old_starttime,
                        live_starttime,
                    )
                    stale = True

            if not stale:
                log.error("Another backporcher run is already working in this repo (pid=%d). Exiting.", old_pid)
                return None

        if stale:
            pid_file.unlink()

    pid_file.write_text(f"{current_pid}:{current_container_id}:{current_starttime}")
    return pid_file
