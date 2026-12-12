"""Per-host token-bucket rate limiter, Retry-After parser, and robots.txt helper."""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
import string
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from scrapingstore.config import get_settings

TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
# Redirects are never followed: the target would be fetched without its own robots.txt check
# and outside the spacing. (304 Not Modified is not a redirect.)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def retry_after_seconds(header: Optional[str]) -> Optional[float]:
    """Seconds a Retry-After header asks for (delta-seconds or an HTTP date), or None when it
    is absent or unreadable. A server may send it with any response (RFC 9110 10.2.3: 3xx,
    429, 503 and others); every request to that site then waits at least that long."""
    if not header or not isinstance(header, str):
        return None
    try:
        seconds = float(header)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(header)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0.0, seconds) if seconds == seconds else None  # NaN is unreadable


def retry_delay(attempt: int, header: Optional[str], *, backoff: Optional[float] = None) -> float:
    """Compute bounded retry delay, honoring Retry-After headers when present."""
    asked = retry_after_seconds(header)
    if asked is not None:
        return asked
    base = get_settings().retry_backoff if backoff is None else backoff
    return float(min(30.0, base * 2 ** (attempt - 1)))


ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309 2.5: parse at least 500 KiB


ROBOTS_MAX_REDIRECTS = 5  # RFC 9309 2.3.1.2: follow at least five consecutive redirects


RobotsFetch = Callable[..., Tuple[Any, ...]]


def _fetch_robots_txt(
    url: str, user_agent: str, timeout: float
) -> Tuple[Optional[int], str, Optional[str]]:
    """One GET of robots.txt, redirects not followed: returns (HTTP status, body,
    Retry-After), or for a redirect (status, its Location, Retry-After), or (None, error,
    None) when unreachable. A fetch function given to RobotsPolicy may return just the
    first two."""
    from scrapingstore.transport.bounded import get_within

    seen: Dict[str, Optional[str]] = {}

    def note_headers(response: Any) -> None:
        seen["retry_after"] = response.headers.get("Retry-After")

    try:
        # The whole response, body included, within `timeout` (bounded by the run deadline).
        response, content = get_within(
            requests,
            url,
            timeout,
            on_headers=note_headers,
            max_bytes=ROBOTS_MAX_BYTES,
            headers={"User-Agent": user_agent},
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        return None, f"{type(exc).__name__}: {exc}", seen.get("retry_after")
    retry_after = seen.get("retry_after")
    if response.status_code in REDIRECT_STATUSES:
        return response.status_code, response.headers.get("Location") or "", retry_after
    # A UTF-8 byte order mark is not part of the first line (RFC 9309 2.2: UTF-8 text).
    body = content[:ROBOTS_MAX_BYTES].decode("utf-8-sig", errors="replace")
    return response.status_code, body, retry_after


_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
# RFC 3986 reserved, less the robots specials * $ and less "[" and "]": those are allowed only
# in an IP-literal host, so in a path or query they are always %5B and %5D, however written
# (requests encodes them, Chromium sends them as they are; both mean the same resource).
_RESERVED = frozenset(":/?#@!&'()+,;=")
_PERCENT = re.compile(r"%([0-9A-Fa-f]{2})")


def _canonical(text: str) -> str:
    """The comparison form of a URL path or a pattern's literal text (RFC 9309 2.2.2).

    A percent-encoded unreserved character is decoded (%70 and p are the same); any other
    percent-encoding is kept, in upper case. Reserved characters stay as written, and
    everything else (non-ASCII, spaces, and "[" and "]", which a path or query may not
    hold unencoded) is percent-encoded as UTF-8. A "*" or "$" here is a literal, so it is
    encoded: a pattern says %2A or %24 to match one (RFC 9309 2.2.3).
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
        for raw in text.removeprefix("\ufeff").splitlines():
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
        """Whether url may be fetched. The path must pass as written and in each form a
        server may serve it as: with dot segments resolved (a request can carry /sub/../x
        literally) and with repeated slashes merged (//x is /x on many servers)."""
        parts = urlsplit(url)
        written = parts.path or "/"
        merged = re.sub(r"/{2,}", "/", written)
        query = f"?{parts.query}" if parts.query else ""
        forms = (written, _remove_dot_segments(written), merged, _remove_dot_segments(merged))
        return all(self._allows_path(path, query) for path in dict.fromkeys(forms))

    def _allows_path(self, path: str, query: str) -> bool:
        if path == "/robots.txt":
            return True
        target = _canonical(path + query)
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
    5xx, a 429, a network failure or more than five redirects means the site may not be
    crawled at all, so collection stops. Redirects are followed hop by hop, each spaced like
    any other request to the origin it goes to, when the run paces robots.txt (pace()): a
    hop to another origin waits for that origin's spacing and cooldown, not the first one's.
    Each origin's robots.txt is fetched once, under its own lock: one origin's slow fetch or
    long wait never holds up a check against another origin, nor one already fetched.
    """

    def __init__(
        self,
        user_agent: Optional[str] = None,
        *,
        timeout: float = 5.0,
        fetch: Optional[RobotsFetch] = None,
    ) -> None:
        self.user_agent = user_agent or get_settings().user_agent
        self.timeout = timeout
        self._fetch = fetch
        self._origins: Dict[str, Tuple[Optional[RobotsRules], str, str]] = {}
        # The browser checks subresources from worker threads: one fetch per origin, each
        # under its own lock (self._lock only guards the dictionaries, never any I/O).
        self._lock = threading.Lock()
        self._origin_locks: Dict[str, threading.Lock] = {}
        # Origins whose robots.txt requests share a run's spacing and deadline (see pace()).
        self._pacers: Dict[str, Tuple["RequestPacer", Optional[float]]] = {}

    @staticmethod
    def _origin(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc.lower()}"

    def pace(self, url: str, pacer: "RequestPacer", *, deadline: Optional[float] = None) -> None:
        """Space robots.txt requests for url's origin (each redirect hop included) with the
        run's other requests to it, so the robots.txt request counts like any page: it waits
        for the spacing, honours a Retry-After, and does not start at or after `deadline`
        (a time.monotonic() value), which also bounds its timeout."""
        self._pacers[self._origin(as_sent(url))] = (pacer, deadline)

    def adopt_pacer(
        self, url: str, pacer: "RequestPacer", *, deadline: Optional[float] = None
    ) -> "RequestPacer":
        """The pacer url's origin already has (one a robots.txt redirect to it made), or else
        `pacer`, registered as pace() would (with this deadline): every request to an origin
        shares one pacer."""
        origin = self._origin(as_sent(url))
        with self._lock:
            entry = self._pacers.get(origin)
            chosen = entry[0] if entry is not None else pacer
            self._pacers[origin] = (chosen, deadline)
            return chosen

    def known(self, url: str) -> bool:
        """Whether url's origin's robots.txt is already fetched, so check() makes no request."""
        return self._origin(as_sent(url)) in self._origins

    def _rules_for(self, url: str) -> Tuple[Optional[RobotsRules], str, str]:
        origin = self._origin(url)
        cached = self._origins.get(origin)
        if cached is not None:
            return cached
        with self._lock:
            origin_lock = self._origin_locks.setdefault(origin, threading.Lock())
        with origin_lock:
            return self._origins.get(origin) or self._fetch_rules(origin)

    def _hop_pacer(
        self, url: str, first: Optional[Tuple["RequestPacer", Optional[float]]]
    ) -> Tuple[Optional["RequestPacer"], Optional[float]]:
        """The pacer and deadline for one robots.txt request: its own origin's. An origin the
        run has not met yet gets a pacer of its own (with the first one's delay and deadline),
        which the run's later requests to it share (adopt_pacer())."""
        origin = self._origin(url)
        with self._lock:
            entry = self._pacers.get(origin)
            if entry is None and first is not None:
                entry = self._pacers[origin] = (RequestPacer(first[0].delay), first[1])
        return entry if entry is not None else (None, None)

    def _fetch_rules(self, origin: str) -> Tuple[Optional[RobotsRules], str, str]:
        if origin not in self._origins:
            robots_url = f"{origin}/robots.txt"
            status, body, fetched_from = self._fetch_following_redirects(robots_url)
            entry: Tuple[Optional[RobotsRules], str]
            if status is None:
                entry = (None, f"robots.txt unreachable ({body}); treated as disallow all")
            elif status >= 500 or status == 429:
                # 429 asks the crawler to slow down, not "no rules": treat it like a 5xx.
                entry = (None, f"robots.txt HTTP {status}; treated as disallow all")
            elif status >= 400:
                entry = (RobotsRules(), f"no robots.txt (HTTP {status}); no rules")
            else:
                entry = (RobotsRules.parse(body, self.user_agent), "robots.txt parsed")
            if fetched_from != robots_url:
                entry = (entry[0], f"{entry[1]} (redirected to {fetched_from})")
            self._origins[origin] = (entry[0], entry[1], robots_url)
        return self._origins[origin]

    def _fetch_following_redirects(self, robots_url: str) -> Tuple[Optional[int], str, str]:
        """Fetch robots.txt, following redirects one hop at a time; each hop is a request of
        its own, spaced by the pacer of the origin it goes to when the run paces robots.txt.
        Returns (status, body, URL)."""
        fetch = self._fetch or _fetch_robots_txt
        first = self._pacers.get(self._origin(robots_url))
        url = robots_url
        for _hop in range(ROBOTS_MAX_REDIRECTS + 1):
            pacer, deadline = self._hop_pacer(url, first)
            timeout = self.timeout
            if pacer is not None:
                if not pacer.wait_sync(deadline):
                    return None, "run deadline exceeded before robots.txt was fetched", url
                if deadline is not None:
                    timeout = max(0.001, min(timeout, deadline - time.monotonic()))
            try:
                status, body, *rest = fetch(url, self.user_agent, timeout)
            finally:
                if pacer is not None:
                    pacer.finished()
            asked = retry_after_seconds(rest[0] if rest else None)
            if pacer is not None and asked is not None:
                pacer.cool_down(asked)  # any response may ask for it, a redirect included
            if deadline is not None and time.monotonic() >= deadline:
                return None, "run deadline exceeded while robots.txt was fetched", url
            if status not in REDIRECT_STATUSES:
                return status, body, url
            if not body.strip():
                return None, f"HTTP {status} redirect without a Location", url
            url = urljoin(url, body.strip())
        return None, f"more than {ROBOTS_MAX_REDIRECTS} redirects", url

    def check(self, url: str) -> RobotsDecision:
        """Whether url may be fetched, judged as requests would send it. The browser's URLs
        (Chromium's own form) compare the same way: the two differ only in what _canonical
        treats as equal ("[" and %5B, "|" and %7C) and in dot segments, which both resolve."""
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
    concurrent callers to one request in flight. While an event loop is taking slots (the
    browser), `wait_sync` from another thread (a robots.txt request) takes the same slot, so
    it never starts while one of the loop's requests is still in flight; `finished` then
    hands the slot back.
    """

    def __init__(self, delay: float, *, last_start: Optional[float] = None) -> None:
        self.delay = max(0.0, delay)
        self.next_start = 0.0 if last_start is None else last_start + self.delay
        self._last_start = last_start
        self._last_end: Optional[float] = None
        self._lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._async_lock: Optional[asyncio.Lock] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None
        # A thread holds the loop's slot (wait_sync while the loop runs) until finished().
        self._thread_holds_slot = False

    def cool_down(self, seconds: float) -> None:
        """Hold every later request back for at least `seconds` from now."""
        with self._lock:
            self.next_start = max(self.next_start, time.monotonic() + max(0.0, seconds))

    def finished(self) -> None:
        """Record that a request's response is complete: the next one waits `delay` from now.
        A thread that took the loop's slot (wait_sync) hands it back here."""
        with self._lock:
            self._last_end = time.monotonic()
            self.next_start = max(self.next_start, self._last_end + self.delay)
            handing_back, self._thread_holds_slot = self._thread_holds_slot, False
        if handing_back and self._async_loop is not None:
            try:
                self._async_loop.call_soon_threadsafe(self._release_lock)
            except RuntimeError:
                pass  # the loop has closed, and its lock with it

    def _release_lock(self) -> None:
        if self._async_lock is not None and self._async_lock.locked():
            self._async_lock.release()

    def raise_delay(self, delay: float) -> None:
        """Use a longer delay from now on, counted from the last request too (Crawl-delay)."""
        with self._lock:
            self.delay = max(self.delay, delay)
            for at in (self._last_start, self._last_end):
                if at is not None:
                    self.next_start = max(self.next_start, at + self.delay)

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
            self._last_start = time.monotonic()
            self.next_start = max(self.next_start, self._last_start + self.delay)

    def wait_sync(self, deadline: Optional[float] = None) -> bool:
        """Block until a request may start, and claim the slot; False if the deadline wins."""
        loop = self._async_loop
        if loop is not None and loop.is_running() and not _running_on(loop):
            claimed = self._wait_on_loop(loop, deadline)
            if claimed is not None:
                return claimed
        with self._sync_lock:
            while True:
                wait = self._wait_needed(deadline)
                if wait is None:
                    return False
                if wait <= 0:
                    self._started()
                    return True
                time.sleep(wait)

    def _wait_on_loop(
        self, loop: asyncio.AbstractEventLoop, deadline: Optional[float]
    ) -> Optional[bool]:
        """Take the loop's request slot from another thread: True once taken (finished()
        hands it back), False if the deadline wins, None if the loop has gone."""
        settle = threading.Lock()
        state = {"abandoned": False, "claimed": False}

        async def claim() -> bool:
            taken = await self.acquire_async(deadline)
            with settle:
                if taken and state["abandoned"]:  # the thread gave up waiting: hand it back
                    self._release_lock()
                    return False
                state["claimed"] = taken
                if taken:
                    self._thread_holds_slot = True
            return taken

        try:
            future = asyncio.run_coroutine_threadsafe(claim(), loop)
        except RuntimeError:
            return None
        timeout = None if deadline is None else max(0.0, deadline - time.monotonic())
        try:
            return future.result(timeout)
        except concurrent.futures.TimeoutError:
            with settle:
                if not state["claimed"]:
                    state["abandoned"] = True
                    return False
            return True
        except concurrent.futures.CancelledError:
            return None if loop.is_closed() else False

    @asynccontextmanager
    async def slot_async(
        self, deadline: Optional[float] = None, *, wanted: Optional[Callable[[], bool]] = None
    ) -> AsyncIterator[bool]:
        """Hold the site's single request slot for the length of one request.

        Waits for any other holder, then for the spacing, and yields True once the request
        may start (False when it could only start at or after the deadline, or when
        `wanted()` says it is no longer needed). On exit the delay is counted from then, so
        with the slot held until the response has arrived the next request starts `delay`
        after it, never while it is still in flight. Holders are served in arrival order.
        """
        if not await self.acquire_async(deadline, wanted=wanted):
            yield False
            return
        try:
            yield True
        finally:
            self.release_async()

    async def acquire_async(
        self, deadline: Optional[float] = None, *, wanted: Optional[Callable[[], bool]] = None
    ) -> bool:
        """Take the request slot as slot_async does, without a block around it: True once the
        request may start (the caller then must call release_async() exactly once, when the
        response has arrived), False when it could only start at or after the deadline, or
        when `wanted()` turns false before then (the slot is passed on unused)."""
        loop = asyncio.get_running_loop()
        if self._async_lock is None or self._async_loop is not loop:
            self._async_lock, self._async_loop = asyncio.Lock(), loop
        lock = self._async_lock
        # No timeout on the acquire itself: the caller's own deadline cancels this task, and
        # an in-place cancelled Lock.acquire never leaves the lock taken.
        await lock.acquire()
        try:
            while True:
                if wanted is not None and not wanted():
                    lock.release()
                    return False
                wait = self._wait_needed(deadline)
                if wait is None:
                    lock.release()
                    return False
                if wait <= 0:
                    self._started()
                    return True
                await asyncio.sleep(wait)
        except BaseException:
            lock.release()
            raise

    def release_async(self) -> None:
        """End the request acquire_async() started: the next one waits `delay` from now."""
        self.finished()
        if self._async_lock is not None and self._async_lock.locked():
            self._async_lock.release()


def _running_on(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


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
