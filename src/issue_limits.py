"""How many issues run at once, and how many gates.

Two separate limits, because they run out at different points
(docs/issue-to-pr-design.md, "Running in parallel"): agents are limited by
the account's rate limits, gates by this machine's CPU and disk.

The agent limit adapts. It starts at `start`, rises by one after every
`limit` clean shifts in a row, and halves on a rate limit, after which new
work waits out a back-off that doubles each time. It finds the account's
ceiling by itself instead of making the user guess it.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

#: `max_agents = "auto"` starts here...
AUTO_START_AGENTS = 4
#: ...and never climbs past this, however clean the run.
AUTO_AGENT_CAP = 16
#: First pause after a rate limit; each further limit doubles it, up to the cap.
FIRST_BACKOFF_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 900.0


def default_gate_slots() -> int:
    """Half the CPU cores, at least one: a build or test run is CPU-bound."""
    return max(1, (os.cpu_count() or 2) // 2)


@dataclass
class LimitEvent:
    """A change worth telling the user about."""

    kind: str  # "raised", "lowered"
    limit: int
    pause_seconds: float = 0.0


class AgentLimiter:
    """At most `limit` holders at once; the limit adapts unless fixed."""

    def __init__(
        self,
        start: int,
        cap: int,
        *,
        adaptive: bool,
        on_event: Callable[[LimitEvent], None] | None = None,
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if start < 1 or cap < start:
            raise ValueError(f"agent limits must satisfy 1 <= start <= cap (got {start}, {cap})")
        self.limit = start
        self.cap = cap
        self.adaptive = adaptive
        self.active = 0
        self.peak = 0
        self._clean_streak = 0
        self._backoff = FIRST_BACKOFF_SECONDS
        self._paused_until = 0.0
        self._on_event = on_event or (lambda event: None)
        self._now = now
        self._sleep = sleep
        self._cond = threading.Condition()

    def _wait_out_pause(self) -> None:
        """Sleep (outside the lock) until no back-off is in force."""
        while True:
            with self._cond:
                remaining = self._paused_until - self._now()
            if remaining <= 0:
                return
            self._sleep(remaining)

    @contextmanager
    def slot(self) -> Iterator[None]:
        while True:
            self._wait_out_pause()
            with self._cond:
                if self._paused_until > self._now():
                    continue
                if self.active < self.limit:
                    self.active += 1
                    self.peak = max(self.peak, self.active)
                    break
                self._cond.wait(timeout=1.0)
        try:
            yield
        finally:
            with self._cond:
                self.active -= 1
                self._cond.notify_all()

    def shift_succeeded(self) -> None:
        """A shift ran without a rate limit. Enough of these in a row raise the limit."""
        if not self.adaptive:
            return
        with self._cond:
            self._clean_streak += 1
            if self._clean_streak < self.limit or self.limit >= self.cap:
                return
            self._clean_streak = 0
            self.limit += 1
            self._backoff = FIRST_BACKOFF_SECONDS
            self._cond.notify_all()
            event = LimitEvent("raised", self.limit)
        self._on_event(event)

    def rate_limited(self) -> float:
        """Halve the limit and pause new shifts. Returns the pause, in seconds."""
        with self._cond:
            self._clean_streak = 0
            if self.adaptive:
                self.limit = max(1, self.limit // 2)
            pause = self._backoff
            self._backoff = min(self._backoff * 2, MAX_BACKOFF_SECONDS)
            self._paused_until = max(self._paused_until, self._now() + pause)
            event = LimitEvent("lowered", self.limit, pause)
        self._on_event(event)
        return pause

    def wait_for_capacity(self) -> None:
        """Called by a holder that was rate-limited, before it retries."""
        self._wait_out_pause()


class GateSlots:
    """At most `count` gate runs (build, test, lint) at once on this machine."""

    def __init__(self, count: int):
        if count < 1:
            raise ValueError("gate slots must be at least 1")
        self.count = count
        self._semaphore = threading.BoundedSemaphore(count)

    @contextmanager
    def slot(self) -> Iterator[None]:
        with self._semaphore:
            yield


class Unlimited:
    """For running one issue on its own: no waiting, nothing adapts."""

    @contextmanager
    def slot(self) -> Iterator[None]:
        yield

    def shift_succeeded(self) -> None:
        pass

    def rate_limited(self) -> float:
        return 0.0

    def wait_for_capacity(self) -> None:
        pass
