"""Thread-safe crawl frontier: a priority queue plus a 'parked until' queue.

Lower priority numbers run first: sitemaps, then the start page, then pages by link
depth (breadth-first, so the important pages near the root come early). URLs parked by
a long Retry-After wait in a separate heap until their time comes.
"""
from __future__ import annotations

import heapq
import itertools
import threading
import time
from dataclasses import asdict, dataclass, field


@dataclass(order=True)
class Item:
    priority: int
    seq: int
    url: str = field(compare=False)
    kind: str = field(default="page", compare=False)        # "page" or "sitemap"
    depth: int = field(default=0, compare=False)
    referer: str | None = field(default=None, compare=False)
    source: str = field(default="link", compare=False)      # start|sitemap|link|resume


class Frontier:
    def __init__(self):
        self._heap: list[Item] = []
        self._parked: list[tuple[float, int, Item]] = []
        self._inflight: dict[int, Item] = {}
        self._seq = itertools.count()
        self._cond = threading.Condition()

    def push(self, url: str, priority: int, kind: str = "page", depth: int = 0,
             referer: str | None = None, source: str = "link", delay: float = 0.0) -> None:
        item = Item(priority, next(self._seq), url, kind, depth, referer, source)
        with self._cond:
            if delay > 0:
                heapq.heappush(self._parked, (time.monotonic() + delay, item.seq, item))
            else:
                heapq.heappush(self._heap, item)
            self._cond.notify()

    def get(self, stop: threading.Event) -> Item | None:
        """Next item, or None when the crawl is finished or stopping."""
        with self._cond:
            while True:
                if stop.is_set():
                    return None
                now = time.monotonic()
                while self._parked and self._parked[0][0] <= now:
                    heapq.heappush(self._heap, heapq.heappop(self._parked)[2])
                if self._heap:
                    item = heapq.heappop(self._heap)
                    self._inflight[item.seq] = item
                    return item
                if not self._inflight and not self._parked:
                    self._cond.notify_all()
                    return None
                wait = 1.0
                if self._parked:
                    wait = max(0.05, min(wait, self._parked[0][0] - now))
                self._cond.wait(wait)

    def done(self, item: Item) -> None:
        with self._cond:
            self._inflight.pop(item.seq, None)
            self._cond.notify_all()

    def __len__(self) -> int:
        with self._cond:
            return len(self._heap) + len(self._parked) + len(self._inflight)

    def snapshot(self) -> list[dict]:
        """Everything not finished yet, in-flight items included, for resuming."""
        with self._cond:
            items = list(self._heap) + [p[2] for p in self._parked] + list(self._inflight.values())
        out = []
        for it in sorted(items):
            d = asdict(it)
            d.pop("seq")
            out.append(d)
        return out
