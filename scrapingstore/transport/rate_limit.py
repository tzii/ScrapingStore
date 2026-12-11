"""Per-host token-bucket rate limiter, Retry-After parser, and robots.txt helper."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit

import requests

from scrapingstore.config import get_settings

TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


def retry_delay(attempt: int, header: Optional[str], *, backoff: Optional[float] = None) -> float:
    """Compute bounded retry delay, honoring Retry-After headers when present."""
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(header)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    base = get_settings().retry_backoff if backoff is None else backoff
    return float(min(30.0, base * 2 ** (attempt - 1)))


ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309 2.5: parse at least 500 KiB


def _fetch_robots_txt(url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
    """GET robots.txt; returns (HTTP status, body) or (None, error) when unreachable."""
    try:
        response = requests.get(url, headers={"User-Agent": user_agent}, timeout=timeout)
    except requests.RequestException as exc:
        return None, f"{type(exc).__name__}: {exc}"
    body = response.content[:ROBOTS_MAX_BYTES].decode("utf-8", errors="replace")
    return response.status_code, body


def _normalize(path: str) -> str:
    """Percent-encoding normalization so /a%7Eb and /a~b compare equal (RFC 9309 2.2.2)."""
    return quote(unquote(path), safe="/?&=:@!$'()*+,;~%-._")


def _pattern_regex(pattern: str) -> "re.Pattern[str]":
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in _normalize(body).split("*"))
    return re.compile(regex + ("$" if anchored else ""))


@dataclass(frozen=True)
class RobotsRules:
    """The rules of one robots.txt that apply to one user agent, per RFC 9309.

    Groups naming this crawler's product token (case-insensitive) are merged; failing that,
    the "*" groups apply. The longest matching pattern decides, and Allow wins a tie.
    Patterns support "*" and a trailing "$". Crawl-delay is not in the RFC but is honoured.
    """

    rules: Tuple[Tuple[bool, str], ...] = ()
    crawl_delay: Optional[float] = None

    @classmethod
    def parse(cls, text: str, user_agent: str) -> "RobotsRules":
        token = user_agent.split("/", 1)[0].strip().casefold()
        groups: List[Tuple[List[str], List[Tuple[str, str]]]] = []
        agents: List[str] = []
        lines: List[Tuple[str, str]] = []
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.casefold()
            if key == "user-agent":
                if lines:  # a user-agent line after rules starts a new group
                    groups.append((agents, lines))
                    agents, lines = [], []
                agents.append(value.split("/", 1)[0].strip().casefold())
            elif key in ("allow", "disallow", "crawl-delay") and agents:
                lines.append((key, value))
        if agents:
            groups.append((agents, lines))
        chosen = [g for g in groups if token in g[0]] or [g for g in groups if "*" in g[0]]
        rules: List[Tuple[bool, str]] = []
        delays: List[float] = []
        for _, group_lines in chosen:
            for key, value in group_lines:
                if key == "crawl-delay":
                    try:
                        delays.append(float(value))
                    except ValueError:
                        pass
                elif value:  # an empty Disallow disallows nothing
                    rules.append((key == "allow", value))
        return cls(tuple(rules), max(delays) if delays else None)

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        path = parts.path or "/"
        if path == "/robots.txt":
            return True
        target = _normalize(path + (f"?{parts.query}" if parts.query else ""))
        best: Optional[Tuple[int, bool]] = None
        for allow, pattern in self.rules:
            if _pattern_regex(pattern).match(target):
                rank = (len(pattern), allow)
                if best is None or rank > best:
                    best = rank
        return True if best is None else best[1]


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    crawl_delay: Optional[float]
    note: str
    robots_url: str


class RobotsPolicy:
    """robots.txt for every host a run visits, fetched once per origin and cached.

    Status handling follows RFC 9309 2.3.1: a 4xx (including 401/403) means no rules; a
    5xx or a network failure means the site may not be crawled at all, so collection stops.
    """

    def __init__(
        self,
        user_agent: Optional[str] = None,
        *,
        timeout: float = 5.0,
        fetch: Optional[Callable[[str, str, float], Tuple[Optional[int], str]]] = None,
    ) -> None:
        self.user_agent = user_agent or get_settings().user_agent
        self.timeout = timeout
        self._fetch = fetch
        self._origins: Dict[str, Tuple[Optional[RobotsRules], str, str]] = {}
        # time.monotonic() when the last robots.txt request started, so the next request to
        # the site can keep the same spacing as every other request.
        self.last_request_at: Optional[float] = None

    def _rules_for(self, url: str) -> Tuple[Optional[RobotsRules], str, str]:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.lower()}"
        if origin not in self._origins:
            robots_url = f"{origin}/robots.txt"
            fetch = self._fetch or _fetch_robots_txt
            self.last_request_at = time.monotonic()
            status, body = fetch(robots_url, self.user_agent, self.timeout)
            entry: Tuple[Optional[RobotsRules], str]
            if status is None:
                entry = (None, f"robots.txt unreachable ({body}); treated as disallow all")
            elif status >= 500:
                entry = (None, f"robots.txt HTTP {status}; treated as disallow all")
            elif status >= 400:
                entry = (RobotsRules(), f"no robots.txt (HTTP {status}); no rules")
            else:
                entry = (RobotsRules.parse(body, self.user_agent), "robots.txt parsed")
            self._origins[origin] = (entry[0], entry[1], robots_url)
        return self._origins[origin]

    def check(self, url: str) -> RobotsDecision:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return RobotsDecision(True, None, "non-http scheme", "")
        rules, note, robots_url = self._rules_for(url)
        if rules is None:
            return RobotsDecision(False, None, note, robots_url)
        return RobotsDecision(rules.allows(url), rules.crawl_delay, note, robots_url)


def check_robots_txt(
    url: str, *, user_agent: Optional[str] = None, timeout: float = 5.0
) -> Tuple[bool, Optional[float], str]:
    """Fetch robots.txt for url's host; returns (allowed, crawl_delay, note)."""
    decision = RobotsPolicy(user_agent, timeout=timeout).check(url)
    return decision.allowed, decision.crawl_delay, decision.note


class HostRateLimiter:
    """Per-host sliding-window spacing limiter (sync & async safe)."""

    def __init__(self, min_interval: float = 1.0):
        self.min_interval = max(0.0, min_interval)
        self._next_allowed: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _reserve_wait(self, host: str) -> float:
        if self.min_interval <= 0:
            return 0.0
        now = time.monotonic()
        with self._lock:
            scheduled = max(now, self._next_allowed.get(host, now))
            self._next_allowed[host] = scheduled + self.min_interval
            return max(0.0, scheduled - now)

    def wait_sync(self, url: str, remaining: float) -> None:
        host = urlsplit(url).netloc.lower()
        wait = self._reserve_wait(host)
        if wait > 0:
            time.sleep(min(wait, max(0.0, remaining)))

    async def wait_async(self, url: str, remaining: float) -> None:
        host = urlsplit(url).netloc.lower()
        wait = self._reserve_wait(host)
        if wait > 0:
            await asyncio.sleep(min(wait, max(0.0, remaining)))
