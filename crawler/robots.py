"""robots.txt parsing per RFC 9309.

Python's urllib.robotparser uses first-match order and ignores the * and $
wildcards, which RFC 9309 requires. This module implements the RFC rules:
- pick the group whose user-agent token matches ours, else the '*' group
  (several groups for the same agent are merged);
- the longest matching rule wins; on a tie, Allow wins;
- '*' matches any run of characters and '$' anchors the end;
- 4xx on robots.txt => everything allowed; 5xx/unreachable => nothing allowed.
Crawl-delay and Sitemap lines are not in the RFC but are widely used, so we read them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote, urlsplit


@dataclass
class Rule:
    allow: bool
    path: str
    regex: re.Pattern

    @property
    def length(self) -> int:
        return len(self.path)


def _compile(path: str) -> re.Pattern:
    anchored = path.endswith("$")
    if anchored:
        path = path[:-1]
    parts = [re.escape(p) for p in path.split("*")]
    return re.compile("^" + ".*".join(parts) + ("$" if anchored else ""))


def _norm_path(path: str) -> str:
    # Compare in a single, consistent percent-encoding.
    return quote(unquote(path), safe="/:@!$&'()*+,;=-._~%?")


@dataclass
class Robots:
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None
    sitemaps: list[str] = field(default_factory=list)
    disallow_all: bool = False
    status: int | None = None

    def allowed(self, url: str) -> bool:
        if self.disallow_all:
            return False
        parts = urlsplit(url)
        target = _norm_path(parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if target == "/robots.txt" or target.startswith("/robots.txt?"):
            return True
        best: Rule | None = None
        for rule in self.rules:
            if rule.regex.match(target):
                if best is None or rule.length > best.length or (
                    rule.length == best.length and rule.allow and not best.allow
                ):
                    best = rule
        return True if best is None else best.allow


def parse_robots(text: str, agent: str) -> Robots:
    """Parse robots.txt text for the given product token (e.g. 'ZyCrawler')."""
    agent = agent.lower()
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    sitemaps: list[str] = []
    cur_agents: list[str] = []
    cur_lines: list[tuple[str, str]] = []
    last_was_agent = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip().lower(), value.strip()
        if key == "sitemap":
            if value:
                sitemaps.append(value)
            continue
        if key == "user-agent":
            if not last_was_agent and (cur_agents or cur_lines):
                groups.append((cur_agents, cur_lines))
                cur_agents, cur_lines = [], []
            cur_agents.append(value.lower())
            last_was_agent = True
            continue
        last_was_agent = False
        if key in ("allow", "disallow", "crawl-delay"):
            cur_lines.append((key, value))
    if cur_agents or cur_lines:
        groups.append((cur_agents, cur_lines))

    def matches(token: str) -> bool:
        return token != "*" and token == agent

    chosen = [lines for agents, lines in groups if any(matches(a) for a in agents)]
    if not chosen:
        chosen = [lines for agents, lines in groups if "*" in agents]
    robots = Robots(sitemaps=sitemaps)
    for lines in chosen:
        for key, value in lines:
            if key == "crawl-delay":
                try:
                    robots.crawl_delay = max(robots.crawl_delay or 0.0, float(value))
                except ValueError:
                    pass
            elif key == "disallow" and not value:
                continue  # empty Disallow means allow everything
            else:
                path = value if value.startswith(("/", "*")) else "/" + value
                path = _norm_path(path) if "*" not in path and "$" not in path else path
                robots.rules.append(Rule(key == "allow", path, _compile(path)))
    return robots


def robots_from_response(status: int | None, text: str, agent: str) -> Robots:
    if status is None or status >= 500 or status == 429:
        r = Robots(disallow_all=True)       # unreachable: be safe, crawl nothing
    elif 400 <= status < 500:
        r = Robots()                        # missing: everything allowed
    else:
        r = parse_robots(text, agent)
    r.status = status
    return r
