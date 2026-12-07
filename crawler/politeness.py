"""Per-host request pacing.

- Requests to the host start at least `delay` seconds apart, where delay never drops
  below max(config min_delay, robots.txt Crawl-delay).
- At most `concurrency` requests are in flight at once.
- Auto-throttle (after Scrapy's AutoThrottle): delay drifts toward the server's response
  time, doubles on 429/503, grows on blocks and errors, and decays slowly on success.
- Retry-After pauses the whole host, not just the one URL.
"""
from __future__ import annotations

import email.utils
import threading
import time


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Retry-After is either delta-seconds or an HTTP-date. Returns seconds to wait."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        dt = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    now = time.time() if now is None else now
    return max(0.0, dt.timestamp() - now)


class HostPacer:
    def __init__(self, min_delay: float, max_delay: float, concurrency: int,
                 crawl_delay: float | None, stop: threading.Event):
        self.floor = max(min_delay, crawl_delay or 0.0)
        self.ceiling = max(max_delay, self.floor)
        self.delay = self.floor
        # A Crawl-delay means "one request at a time, this far apart".
        self.concurrency = 1 if crawl_delay else max(1, concurrency)
        self._sem = threading.Semaphore(self.concurrency)
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._not_before = 0.0
        self._stop = stop

    def acquire(self) -> bool:
        """Block until this thread may send a request. False if the crawl is stopping."""
        while not self._sem.acquire(timeout=0.5):
            if self._stop.is_set():
                return False
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next_at, self._not_before)
            self._next_at = slot + self.delay
        wait = slot - time.monotonic()
        if wait > 0 and self._stop.wait(wait):
            self._sem.release()
            return False
        return True

    def release(self) -> None:
        self._sem.release()

    # ---- feedback -------------------------------------------------------
    def on_success(self, latency: float) -> None:
        with self._lock:
            if latency > self.delay:     # server is slowing down: follow it up
                self.delay = min(self.ceiling, (self.delay + latency) / 2)
            else:                        # healthy: relax 20% toward the floor
                self.delay = max(self.floor, self.delay * 0.8)

    def on_throttled(self, retry_after: float | None) -> None:
        with self._lock:
            self.delay = min(self.ceiling, max(self.delay * 2, self.floor * 2, 1.0))
            if retry_after:
                self._not_before = max(self._not_before, time.monotonic() + retry_after)

    def on_trouble(self) -> None:
        """Blocks, 5xx and timeouts: slow down a bit."""
        with self._lock:
            self.delay = min(self.ceiling, max(self.delay * 1.25, self.floor, 0.5))
