"""The orchestrator's counters, on disk.

Small, boring, and the reason a run survives a crash. Everything the loop needs
to pick up where it left off lives in one file per fact in a gitignored
directory: which commit the shift started from, how many iterations have run,
how long since the last evaluator pass, whether progress has stalled.

It is a directory of tiny files rather than a row in SQLite for the same reason
the harness did it that way: a rejected shift ends in a hard rollback of the
working tree, and `cat state/stall` works when the database connection, the
Python process and the agent are all gone.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

#: Roles the guard hook recognises. A coder may write code; an evaluator may
#: only write its report and reopen features.
ROLE_CODER = "coder"
ROLE_EVALUATOR = "eval"

#: Filenames, named once so the guard hook and the gate agree.
ROLE_FILE = "role"
START_SHA_FILE = "start_sha"
ITERATION_FILE = "iter"
STALL_FILE = "stall"
SINCE_EVAL_FILE = "since_eval"
MODEL_FILE = "model"
PASSED_BEFORE_FILE = "passed_before"
EVAL_START_FILE = "eval_start"


@dataclass
class RunState:
    """Read/write the orchestrator's counters in *state_dir*."""

    state_dir: Path

    def __post_init__(self) -> None:
        self.state_dir = Path(self.state_dir)

    # MARK: - Primitives

    def _path(self, name: str) -> Path:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        return self.state_dir / name

    def read(self, name: str, default: str = "") -> str:
        try:
            return (self.state_dir / name).read_text().strip()
        except OSError:
            return default

    def write(self, name: str, value: object) -> None:
        self._path(name).write_text(str(value))

    def read_int(self, name: str, default: int = 0) -> int:
        raw = self.read(name)
        try:
            return int(raw)
        except ValueError:
            return default

    def clear(self, name: str) -> None:
        try:
            (self.state_dir / name).unlink()
        except OSError:
            pass

    # MARK: - The counters, named

    @property
    def role(self) -> str:
        return self.read(ROLE_FILE, ROLE_CODER) or ROLE_CODER

    @role.setter
    def role(self, value: str) -> None:
        self.write(ROLE_FILE, value)

    @property
    def start_sha(self) -> str:
        return self.read(START_SHA_FILE)

    @start_sha.setter
    def start_sha(self, value: str) -> None:
        self.write(START_SHA_FILE, value)

    @property
    def iteration(self) -> int:
        return self.read_int(ITERATION_FILE)

    def next_iteration(self) -> int:
        value = self.iteration + 1
        self.write(ITERATION_FILE, value)
        return value

    @property
    def stall(self) -> int:
        return self.read_int(STALL_FILE)

    def record_stall(self) -> int:
        """A shift that changed nothing. Enough of these and the run stops."""
        value = self.stall + 1
        self.write(STALL_FILE, value)
        return value

    def clear_stall(self) -> None:
        self.write(STALL_FILE, 0)

    @property
    def since_eval(self) -> int:
        return self.read_int(SINCE_EVAL_FILE)

    def add_since_eval(self, count: int) -> int:
        value = self.since_eval + count
        self.write(SINCE_EVAL_FILE, value)
        return value

    def clear_since_eval(self) -> None:
        self.write(SINCE_EVAL_FILE, 0)

    @property
    def model(self) -> str:
        return self.read(MODEL_FILE)

    @model.setter
    def model(self, value: str) -> None:
        self.write(MODEL_FILE, value)

    @property
    def eval_start(self) -> str:
        return self.read(EVAL_START_FILE)

    @eval_start.setter
    def eval_start(self, value: str) -> None:
        self.write(EVAL_START_FILE, value)

    # MARK: - The pass snapshot

    def snapshot_passed(self, ids: set[str]) -> None:
        """Record which features were passing before a shift started.

        The difference after the shift is what it claims to have done, and every
        claim gets re-verified by the harness rather than taken on trust.
        """
        self.write(PASSED_BEFORE_FILE, "\n".join(sorted(ids)))

    def passed_before(self) -> set[str]:
        raw = self.read(PASSED_BEFORE_FILE)
        return {line.strip() for line in raw.splitlines() if line.strip()}
