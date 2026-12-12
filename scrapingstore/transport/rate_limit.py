"""Per-host token-bucket rate limiter, Retry-After parser, and robots.txt helper."""

from __future__ import annotations

import asyncio
import re
import string
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import AsyncIterator, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from scrapingstore.config import get_settings

TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
# Redirects are never followed: the target would be fetched without its own robots.txt check
# and outside the spacing. (304 Not Modified is not a redirect.)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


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


_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_RESERVED = frozenset(":/?#[]@!&'()+,;=")  # RFC 3986 reserved, less the robots specials * $
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")


def _canonical(text: str) -> str:
    """The comparison form of a URL path or a pattern's literal text (RFC 9309 2.2.2).

    A percent-encoded unreserved character is decoded (%70 and p are the same); any other
    percent-encoding is kept, in upper case. Reserved characters stay as written, and
    everything else (non-ASCII, spaces) is percent-encoded as UTF-8. A "*" or "$" here is a
    literal, so it is encoded: a pattern says %2A or %24 to match one (RFC 9309 2.2.3).
    """
    out: List[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        found = _PERCENT.match(text, index) if char == "%" else None
        if found:
            byte = int(found.group(1), 16)
            out.append(chr(byte) if chr(byte) in _UNRESERVED else f"%{byte:02X}")
            index += 3
            continue
        if char in _UNRESERVED or char in _RESERVED:
            out.append(char)
        else:
            out.extend(f"%{b:02X}" for b in char.encode("utf-8"))
        index += 1
    return "".join(out)


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 5.2.4: resolve "." and ".." the way the request will (/a/../b is /b)."""
    output: List[str] = []
    for segment in path.split("/")[1:] if path.startswith("/") else path.split("/"):
        if segment == "..":
            if output:
                output.pop()
        elif segment != ".":
            output.append(segment)
    resolved = "/" + "/".join(output)
    if path.endswith(("/.", "/..")) and not resolved.endswith("/"):
        resolved += "/"
    return resolved


def as_sent(url: str) -> str:
    """The URL a GET for `url` actually requests: requests resolves dot segments and quotes
    the path. robots.txt is checked against this, so the check and the request agree."""
    try:
        return requests.Request("GET", url).prepare().url or url
    except (requests.RequestException, ValueError):
        return url


@lru_cache(maxsize=1024)
def _compile_pattern(pattern: str) -> Tuple["re.Pattern[str]", int]:
    """A pattern's regex and its specificity (octets of its canonical form).

    Only an unencoded "*" is a wildcard and only a trailing unencoded "$" anchors; the
    literal text in between is canonicalized like the URL it is matched against.
    """
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    parts = [_canonical(part) for part in body.split("*")]
    regex = ".*".join(re.escape(part) for part in parts) + ("$" if anchored else "")
    return re.compile(regex), len("*".join(parts)) + (1 if anchored else 0)


@dataclass(frozen=True)
class RobotsRules:
    """The rules of one robots.txt that apply to one user agent, per RFC 9309.

    Groups naming this crawler's product token (case-insensitive) are merged; failing that,
    the "*" groups apply. A group is its consecutive user-agent lines and the rules after
    them; only an Allow or Disallow ends the list of user agents (other records, such as
    Crawl-delay, do not). The most specific matching pattern decides (most octets in its
    canonical form), and Allow wins a tie. Patterns support "*" and a trailing "$".
    Crawl-delay is not in the RFC but is honoured.
    """

    rules: Tuple[Tuple[bool, str], ...] = ()
    crawl_delay: Optional[float] = None

    @classmethod
    def parse(cls, text: str, user_agent: str) -> "RobotsRules":
        token = user_agent.split("/", 1)[0].strip().casefold()
        groups: List[Tuple[List[str], List[Tuple[str, str]]]] = []
        agents: List[str] = []
        lines: List[Tuple[str, str]] = []
        has_rules = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.casefold()
            if key == "user-agent":
                if has_rules:  # a user-agent line after rules starts a new group
                    groups.append((agents, lines))
                    agents, lines, has_rules = [], [], False
                agents.append(value.split("/", 1)[0].strip().casefold())
            elif key in ("allow", "disallow") and agents:
                lines.append((key, value))
                has_rules = True
            elif key == "crawl-delay" and agents:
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
                        delay = float(value)
                    except ValueError:
                        continue
                    if delay >= 0 and delay == delay:  # not negative, not NaN
                        delays.append(delay)
                elif value:  # an empty Disallow disallows nothing
                    rules.append((key == "allow", value))
        return cls(tuple(rules), max(delays) if delays else None)

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        path = _remove_dot_segments(parts.path or "/")
        if path == "/robots.txt":
            return True
        target = _canonical(path + (f"?{parts.query}" if parts.query else ""))
        best: Optional[Tuple[int, bool]] = None
        for allow, pattern in self.rules:
            regex, specificity = _compile_pattern(pattern)
            if regex.match(target):
                rank = (specificity, allow)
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
        # The browser checks subresources from worker threads; one fetch per origin.
        self._lock = threading.Lock()
        # time.monotonic() when the last robots.txt request started, so the next request to
        # the site can keep the same spacing as every other request.
        self.last_request_at: Optional[float] = None

    def _rules_for(self, url: str) -> Tuple[Optional[RobotsRules], str, str]:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc.lower()}"
        with self._lock:
            return self._origins.get(origin) or self._fetch_rules(origin)

    def _fetch_rules(self, origin: str) -> Tuple[Optional[RobotsRules], str, str]:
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
        url = as_sent(url)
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


class RequestPacer:
    """Starts a collection's requests to its site at least `delay` seconds apart.

    One pacer serves every listing request of a run: each page, each retry (a 429/5xx
    cooldown pushes the next start further out), and in auto mode both transports. A request
    starts at least `delay` after the previous one actually started and after its response
    finished arriving (`finished`), so neither a late wake-up nor a slow connection setup
    shortens the gap the site sees. No request starts at or after the deadline.
    `wait_sync` is for a caller that sends one request at a time; `slot_async` also keeps
    concurrent callers to one request in flight.
    """

    def __init__(self, delay: float, *, last_start: Optional[float] = None) -> None:
        self.delay = max(0.0, delay)
        self.next_start = 0.0 if last_start is None else last_start + self.delay
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None

    def cool_down(self, seconds: float) -> None:
        """Hold every later request back for at least `seconds` from now."""
        with self._lock:
            self.next_start = max(self.next_start, time.monotonic() + max(0.0, seconds))

    def finished(self) -> None:
        """Record that a request's response is complete: the next one waits `delay` from now."""
        with self._lock:
            self.next_start = max(self.next_start, time.monotonic() + self.delay)

    def _wait_needed(self, deadline: Optional[float]) -> Optional[float]:
        """Seconds still to wait (0 = go now), or None when the start would pass the deadline."""
        with self._lock:
            now = time.monotonic()
            start = self.next_start
            if deadline is not None and max(now, start) >= deadline:
                return None
            return max(0.0, start - now)

    def _started(self) -> None:
        with self._lock:
            self.next_start = max(self.next_start, time.monotonic() + self.delay)

    def wait_sync(self, deadline: Optional[float] = None) -> bool:
        """Block until a request may start, and claim the slot; False if the deadline wins."""
        with self._sync_lock:
            while True:
                wait = self._wait_needed(deadline)
                if wait is None:
                    return False
                if wait <= 0:
                    self._started()
                    return True
                time.sleep(wait)

    @asynccontextmanager
    async def slot_async(self, deadline: Optional[float] = None) -> AsyncIterator[bool]:
        """Hold the site's single request slot for the length of one request.

        Waits for any other holder, then for the spacing, and yields True once the request
        may start (False when it could only start at or after the deadline). On exit the
        delay is counted from then, so with the slot held until the response has arrived the
        next request starts `delay` after it, never while it is still in flight. Holders are
        served in arrival order.
        """
        loop = asyncio.get_running_loop()
        if self._async_lock is None or self._async_loop is not loop:
            self._async_lock, self._async_loop = asyncio.Lock(), loop
        # No timeout on the acquire itself: the caller's own deadline cancels this task, and
        # an in-place cancelled Lock.acquire never leaves the lock taken.
        async with self._async_lock:
            while True:
                wait = self._wait_needed(deadline)
                if wait is None:
                    break
                if wait <= 0:
                    self._started()
                    try:
                        yield True
                    finally:
                        self.finished()
                    return
                await asyncio.sleep(wait)
        yield False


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
