"""The escalation ladder and its memory.

The ladder is an ordered list of (fetch method, proxy type) rungs, cheapest first.
Each URL starts on the cheapest rung known to work for its URL template and moves up
one rung only when it is blocked. What worked is remembered:

- per template: the rung that last succeeded, and how many wins it has had there;
- per host: once `host_escalate_after` different templates all needed rung k, new
  templates start at k too (the whole site is evidently protected);
- probing down: after `probe_down_every` wins on rung k, one request tries rung k-1.
  If it works the template moves down, so a temporary block does not keep us on an
  expensive rung forever.
"""
from __future__ import annotations

import threading


class Escalation:
    def __init__(self, rungs: list[tuple[str, str]], probe_down_every: int = 50,
                 host_escalate_after: int = 3):
        self.rungs = rungs
        self.probe_every = probe_down_every
        self.host_after = host_escalate_after
        self.templates: dict[str, dict] = {}
        self.host_floor = 0
        self._needed: dict[int, set[str]] = {}
        self.unavailable: set[int] = set()
        self._lock = threading.Lock()

    def label(self, idx: int) -> str:
        m, p = self.rungs[idx]
        return f"{m}:{p}"

    def mark_unavailable(self, method: str) -> None:
        with self._lock:
            for i, (m, _) in enumerate(self.rungs):
                if m == method:
                    self.unavailable.add(i)

    def _usable(self, idx: int) -> int | None:
        while idx < len(self.rungs) and idx in self.unavailable:
            idx += 1
        return idx if idx < len(self.rungs) else None

    def start(self, tpl: str) -> int:
        with self._lock:
            entry = self.templates.get(tpl)
            if entry is None:
                idx = self.host_floor
            else:
                idx = entry["rung"]
                if idx > 0 and entry["wins"] >= self.probe_every:
                    entry["wins"] = 0
                    idx -= 1           # one cheap probe
            usable = self._usable(idx)
            return usable if usable is not None else self._usable(0) or 0

    def next(self, idx: int) -> int | None:
        with self._lock:
            return self._usable(idx + 1)

    def record_success(self, tpl: str, idx: int) -> None:
        with self._lock:
            entry = self.templates.setdefault(tpl, {"rung": idx, "wins": 0})
            if idx == entry["rung"]:
                entry["wins"] += 1
            else:
                entry["rung"], entry["wins"] = idx, 1
            if idx > self.host_floor:
                need = self._needed.setdefault(idx, set())
                need.add(tpl)
                if len(need) >= self.host_after:
                    self.host_floor = idx
            elif idx < self.host_floor:
                self.host_floor = idx  # a cheaper rung works again

    # ---- persistence --------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "rungs": [self.label(i) for i in range(len(self.rungs))],
            "host_floor": self.label(self.host_floor),
            "templates": {t: {"rung": self.label(e["rung"]), "wins": e["wins"]}
                          for t, e in sorted(self.templates.items())},
        }

    def load(self, data: dict) -> None:
        labels = {self.label(i): i for i in range(len(self.rungs))}
        self.host_floor = labels.get(data.get("host_floor", ""), 0)
        for tpl, e in data.get("templates", {}).items():
            if e.get("rung") in labels:
                self.templates[tpl] = {"rung": labels[e["rung"]], "wins": int(e.get("wins", 0))}
