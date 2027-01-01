"""Give the pictures of an intercom their steady rhythm back.

It films at a constant rate, but each full picture takes a while to cross its
Wi-Fi and the following ones queue up behind it. Holding everything briefly and
releasing it on an even clock hides that wait at the cost of a delay, which
grows only while the Wi-Fi needs it. During a call the sound is never
held, because talking needs it at once; only the picture waits a little.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime

MIN_DELAY, MAX_DELAY = 0.5, 1.5
CALL_MIN_DELAY, CALL_MAX_DELAY = 0.2, 0.7  # Picture only.
STALL = 0.4  # Silences worth noting for diagnostics.
RING_SECONDS = 90.0  # Time to answer after the bell.
TALK_SECONDS = 20.0  # Kept after the last word.
SPARE = 0.05
HOLD = 20.0  # Seconds without a late picture before the delay starts to shrink.
SHRINK = 0.02  # Seconds of delay given back per second.
RESYNC = 3.0  # A longer silence is a real interruption, not a late picture.
CORRECTION = 0.03
FIRST_PERIOD = 0.04
MIN_PERIOD, MAX_PERIOD = 0.02, 0.2
HISTORY = 250

_calls: dict[str, float] = {}
EPOCH = time.monotonic()  # Shared, so a replaced session continues the same timeline.


def mark_call(camera_id: str, seconds: float = RING_SECONDS) -> None:
    """The bell rang or somebody is talking: put the short delay first."""
    _calls[camera_id] = max(_calls.get(camera_id, 0.0), time.monotonic() + seconds)


def in_call(camera_id: str) -> bool:
    return time.monotonic() < _calls.get(camera_id, 0.0)


class Smoother:
    """Sits between the camera session and its viewers."""

    def __init__(self, packet: Callable[[str, bytes, int, bool], None], delay: float = MIN_DELAY,
                 live: Callable[[], bool] = lambda: False):
        self.live, self.is_live, self.last_out = live, False, time.monotonic()
        self.packet, self.delay, self.least, self.most = packet, delay, delay, MAX_DELAY
        self.camera_delay = delay
        self.stalls: deque[tuple[str, float, str]] = deque(maxlen=30)
        self.last_in: float | None = None
        self.clock: float | None = None
        self.arrivals: deque[float] = deque(maxlen=HISTORY)
        self.new_picture, self.closed = True, False
        self.due = {"video": 0.0, "audio": 0.0}
        self.last_late = self.last_shrink = time.monotonic()
        self.waiting: dict[str, deque] = {"video": deque(), "audio": deque()}
        self.timers: dict[str, asyncio.TimerHandle] = {}
        self.stats = {"pictures": 0, "late": 0, "resyncs": 0, "fps": 0.0, "delay": delay, "max_wait": 0.0, "mode": "camera"}

    def __call__(self, kind: str, payload: bytes, timestamp: int, marker: bool) -> None:
        if self.closed:
            return  # Still arriving while the session says goodbye; nobody is watching any more.
        now = time.monotonic()
        if (live := self.live()) != self.is_live:
            self._switch(live, now)
        if live and kind == "audio":
            self.packet(kind, payload, timestamp, marker)
            return
        if kind == "video":
            if self.last_in is not None and now - self.last_in > STALL:
                self.stalls.append((datetime.now(UTC).strftime("%H:%M:%S"), round(now - self.last_in, 2),
                                    self.stats["mode"]))
            self.last_in = now
            if self.new_picture:
                self._next_picture(now)
            self.new_picture = marker
            timestamp = self._stamp(self.due["video"])
        else:
            self.due[kind] = max(self.due[kind], now + self.delay)
        self.waiting[kind].append((self.due[kind], payload, timestamp, marker))
        if kind not in self.timers:
            self._schedule(kind)

    def _stamp(self, due: float) -> int:
        return int((due - EPOCH) * 90000) & 0xFFFFFFFF

    def _switch(self, live: bool, now: float) -> None:
        self.is_live = live
        self.stats["mode"] = "call" if live else "camera"
        self.clock = None  # Each mode starts a new rhythm.
        self.least, self.most = (CALL_MIN_DELAY, CALL_MAX_DELAY) if live else (self.camera_delay, MAX_DELAY)
        self.delay = self.least
        if not live:
            return
        for timer in self.timers.values():
            timer.cancel()
        self.timers.clear()
        # Send what is held at once, stamped up to now, so the viewer does not
        # take the shorter delay for a jump in time and add its own.
        held = sorted({entry[0] for entry in self.waiting["video"]})
        step = max(0.001, (now - self.last_out) / (len(held) or 1))
        stamps = {due: self.last_out + step * (n + 1) for n, due in enumerate(held)}
        for due, payload, _, marker in self.waiting["video"]:
            self.packet("video", payload, self._stamp(stamps[due]), marker)
        for _, payload, timestamp, marker in self.waiting["audio"]:
            self.packet("audio", payload, timestamp, marker)
        if held:
            self.last_out = stamps[held[-1]]
        self.due = {"video": self.last_out, "audio": now}
        for waiting in self.waiting.values():
            waiting.clear()

    def _next_picture(self, now: float) -> None:
        self.stats["pictures"] += 1
        previous = self.clock
        if previous is None or now - self.arrivals[-1] > RESYNC:
            if previous is not None:
                self.stats["resyncs"] += 1
            self.arrivals.clear()
            self.clock = now
        else:
            if len(self.arrivals) > 1:
                self.stats["max_wait"] = round(max(self.stats["max_wait"], now - self.arrivals[-1]), 2)
            period = self._period()
            self.stats["fps"] = round(1 / period, 1)
            self.clock = previous + period
            error = now - self.clock
            if abs(error) > RESYNC:
                self.stats["resyncs"] += 1
                self.clock = now
            else:
                self.clock += error * CORRECTION
        self.arrivals.append(now)
        self._adapt(now)
        self.due["video"] = max(self.due["video"] + 0.001, self.clock + self.delay)

    def _adapt(self, now: float) -> None:
        """Wait longer as soon as a picture misses its turn; give it back slowly."""
        missing = now - (self.clock + self.delay)
        if missing > 0:
            self.stats["late"] += 1
            self.last_late = now
            self.delay = min(self.most, max(self.least, self.delay + missing + SPARE))
        elif now - self.last_late > HOLD:
            self.delay = max(self.least, self.delay - SHRINK * min(1.0, now - self.last_shrink))
        self.last_shrink = now
        self.stats["delay"] = round(self.delay, 2)

    def _period(self) -> float:
        if len(self.arrivals) < 25:
            return FIRST_PERIOD
        measured = (self.arrivals[-1] - self.arrivals[0]) / (len(self.arrivals) - 1)
        return min(MAX_PERIOD, max(MIN_PERIOD, measured))

    def _schedule(self, kind: str) -> None:
        loop = asyncio.get_running_loop()
        wait = max(0.0, self.waiting[kind][0][0] - time.monotonic())
        self.timers[kind] = loop.call_later(wait, self._release, kind)

    def _release(self, kind: str) -> None:
        self.timers.pop(kind, None)
        waiting, now = self.waiting[kind], time.monotonic()
        while waiting and waiting[0][0] <= now + 0.001:
            due, payload, timestamp, marker = waiting.popleft()
            if kind == "video":
                self.last_out = due
            self.packet(kind, payload, timestamp, marker)
        if waiting:
            self._schedule(kind)

    def close(self) -> None:
        self.closed = True
        for timer in self.timers.values():
            timer.cancel()
        self.timers.clear()
        for waiting in self.waiting.values():
            waiting.clear()
