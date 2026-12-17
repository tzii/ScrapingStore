"""Per-host token-bucket rate limiter, Retry-After parser, and robots.txt helper."""

from __future__ import annotations

import asyncio
import math
import re
import string
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any, AsyncIterator, Callable, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from scrapingstore.config import get_settings

# Worth asking for again: a page that gets one of these is retried, after a backoff.
TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
# Redirects are never followed: the target would be fetched without its own robots.txt check
# and outside the spacing. (304 Not Modified is not a redirect.)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}


def needs_backoff(status: object) -> bool:
    """Whether a response means the server is struggling, so the next request to it waits for
    the backoff (or the Retry-After it gave): a 429 or any 5xx, whether or not the page is
    retried (TRANSIENT_STATUSES). A 507 is not retried, but still slows the run down."""
    return isinstance(status, int) and (status == 429 or 500 <= status <= 599)


def worth_retrying(status: object) -> bool:
    """Whether to ask again for a page whose response broke off, given the status it had (None
    if it had none yet): not after a 5xx that is not retried when it arrives whole."""
    return status in TRANSIENT_STATUSES or not needs_backoff(status)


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
    return seconds if seconds >= 0 else None  # a negative number or NaN asks for nothing


def retry_delay(attempt: int, header: Optional[str], *, backoff: Optional[float] = None) -> float:
    """Compute bounded retry delay, honoring Retry-After headers when present."""
    asked = retry_after_seconds(header)
    if asked is not None:
        return asked
    base = get_settings().retry_backoff if backoff is None else backoff
    return float(min(30.0, base * 2 ** (attempt - 1)))


def back_off(
    pacer: "RequestPacer", status: object, retry_after: Optional[str], attempt: int
) -> None:
    """Hold the next request back after a 429 or any 5xx. Called when the request ends, however
    it ends: the status counts even when the body then breaks off. A readable Retry-After
    decides instead, and is applied as soon as the headers arrive."""
    if needs_backoff(status) and retry_after_seconds(retry_after) is None:
        pacer.cool_down(retry_delay(attempt, None))


ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309 2.5: parse at least 500 KiB


ROBOTS_MAX_REDIRECTS = 5  # RFC 9309 2.3.1.2: follow at least five consecutive redirects
_DEFAULT_PORTS = {"http": 80, "https": 443}
_OUT_OF_TIME = "run deadline exceeded"


RobotsFetch = Callable[..., Tuple[Any, ...]]


def _fetch_robots_txt(
    url: str, user_agent: str, timeout: float
) -> Tuple[Optional[int], str, Optional[str]]:
    """One GET of robots.txt, redirects not followed: returns (HTTP status, body,
    Retry-After), or for a redirect (status, its Location, Retry-After), or (None, error,
    None) when unreachable. A fetch function given to RobotsPolicy may return just the
    first two. A 429 or 5xx is returned as such even when its body breaks off: the status
    alone says not to crawl, and to back off."""
    from scrapingstore.transport.bounded import get_within

    seen: Dict[str, Any] = {}

    def note_headers(response: Any) -> None:
        seen["status"] = response.status_code
        seen["retry_after"] = response.headers.get("Retry-After")

    try:
        # The whole response, headers and body, within `timeout` (bounded by the run
        # deadline); a session of its own, so the time limit can cut the connection off.
        with requests.Session() as session:
            response, content = get_within(
                session,
                url,
                timeout,
                on_headers=note_headers,
                max_bytes=ROBOTS_MAX_BYTES,
                headers={"User-Agent": user_agent},
                allow_redirects=False,
            )
    except requests.RequestException as exc:
        status = seen.get("status") if needs_backoff(seen.get("status")) else None
        return status, f"{type(exc).__name__}: {exc}", seen.get("retry_after")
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
    # Not the site's answer: the run's time limit passed before robots.txt was read.
    out_of_time: bool = False


class _Answer(NamedTuple):
    """What an origin's robots.txt said: its rules (None: do not crawl) and where it was read."""

    rules: Optional[RobotsRules]
    note: str
    robots_url: str
    out_of_time: bool = False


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
        self._origins: Dict[str, _Answer] = {}
        # The browser checks subresources from worker threads: one fetch per origin, each
        # under its own lock (self._lock only guards the dictionaries, never any I/O).
        self._lock = threading.Lock()
        self._origin_locks: Dict[str, threading.Lock] = {}
        # Origins whose robots.txt requests share a run's spacing and deadline (see pace()).
        self._pacers: Dict[str, Tuple["RequestPacer", Optional[float]]] = {}

    @staticmethod
    def _origin(url: str) -> str:
        """scheme://host[:port] as a request reaches it: the host in lower case, the port as
        a number and left out when it is the scheme's default, so http://h:080, http://h:80
        and http://h are one origin (with one pacer and one robots.txt)."""
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        try:
            host, port = parts.hostname, parts.port
        except ValueError:  # no usable port: compare the address as written
            host, port = None, None
        if host is None:
            return f"{scheme}://{parts.netloc.lower()}"
        host = f"[{host}]" if ":" in host else host
        if port is None or port == _DEFAULT_PORTS.get(scheme):
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"

    def pace(self, url: str, pacer: "RequestPacer", *, deadline: Optional[float] = None) -> None:
        """Space robots.txt requests for url's origin (each redirect hop included) with the
        run's other requests to it, so the robots.txt request counts like any page: it waits
        for the spacing, honours a Retry-After, and does not start at or after `deadline`
        (a time.monotonic() value), which also bounds its timeout."""
        self._pacers[self._origin(as_sent(url))] = (pacer, deadline)

    def check_paced(
        self, url: str, pacer: "RequestPacer", *, deadline: Optional[float] = None
    ) -> RobotsDecision:
        """check() as one of a run's requests: robots.txt is fetched with the run's spacing
        and deadline (pace()), and a Crawl-delay becomes `pacer`'s delay if it is longer. The
        deadline holds for this check only, so it never limits a later run."""
        self.pace(url, pacer, deadline=deadline)
        try:
            decision = self.check(url)
        finally:
            self.pace(url, pacer)
        if decision.crawl_delay is not None:
            pacer.raise_delay(decision.crawl_delay)  # also counted from the robots.txt request
        return decision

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

    def _rules_for(self, url: str) -> _Answer:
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
        """The pacer and deadline for one robots.txt request. The pacer is its own origin's, as
        the request is sent (a host written as "%3127.0.0.1" is sent to 127.0.0.1). An origin
        the run has not met yet gets a pacer of its own (with the first one's delay), which the
        run's later requests to it share (adopt_pacer()). The deadline is that of the origin
        being checked: one kept for another origin may be an earlier run's."""
        origin = self._origin(as_sent(url))
        deadline = first[1] if first is not None else None
        with self._lock:
            entry = self._pacers.get(origin)
            if entry is None and first is not None:
                entry = self._pacers[origin] = (RequestPacer(first[0].delay), None)
        return (entry[0] if entry is not None else None), deadline

    def _fetch_rules(self, origin: str) -> _Answer:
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
            if status is None and body.startswith(_OUT_OF_TIME):
                # The run's own limit says nothing about the site: not kept, so a later run
                # with this policy asks again.
                return _Answer(None, entry[1], robots_url, out_of_time=True)
            self._origins[origin] = _Answer(entry[0], entry[1], robots_url)
        return self._origins[origin]

    def _fetch_following_redirects(self, robots_url: str) -> Tuple[Optional[int], str, str]:
        """Fetch robots.txt, following redirects one hop at a time; each hop is a request of
        its own, spaced by the pacer of the origin it goes to when the run paces robots.txt.
        Returns (status, body, URL)."""
        fetch = self._fetch or _fetch_robots_txt
        first = self._pacers.get(self._origin(robots_url))
        url = robots_url
        # A Retry-After on a redirect is the least time before following it, wherever it
        # points: the next hop waits it out even on another origin (with its own spacing).
        not_before = 0.0
        for _hop in range(ROBOTS_MAX_REDIRECTS + 1):
            pacer, deadline = self._hop_pacer(url, first)
            hold = not_before - time.monotonic()
            if hold > 0:
                if deadline is not None and time.monotonic() + hold >= deadline:
                    return None, f"{_OUT_OF_TIME} before robots.txt was fetched", url
                time.sleep(hold)
            timeout = self.timeout
            if pacer is not None:
                if not pacer.wait_sync(deadline):
                    return None, f"{_OUT_OF_TIME} before robots.txt was fetched", url
                if deadline is not None:
                    timeout = max(0.001, min(timeout, deadline - time.monotonic()))
            asked: Optional[float] = None
            try:
                status, body, *rest = fetch(url, self.user_agent, timeout)
                retry_after = rest[0] if rest else None
                asked = retry_after_seconds(retry_after)
                if pacer is not None:
                    # Any response may ask for it, a redirect included; applied before the
                    # request ends, so no request waiting for the origin starts sooner.
                    if asked is not None:
                        pacer.cool_down(asked)
                    back_off(pacer, status, retry_after, 1)
            finally:
                if pacer is not None:
                    pacer.finished()
            if asked is not None:
                not_before = time.monotonic() + asked
            if deadline is not None and time.monotonic() >= deadline:
                return None, f"{_OUT_OF_TIME} while robots.txt was fetched", url
            if status not in REDIRECT_STATUSES:
                return status, body, url
            if not body.strip():
                return None, f"HTTP {status} redirect without a Location", url
            try:
                url = urljoin(url, body.strip())
                _ = urlsplit(url).port  # a port that is not a number in range raises too
            except ValueError:
                return None, f"HTTP {status} redirect to an invalid URL {body.strip()[:200]!r}", url
        return None, f"more than {ROBOTS_MAX_REDIRECTS} redirects", url

    def check(self, url: str) -> RobotsDecision:
        """Whether url may be fetched, judged as requests would send it. The browser's URLs
        (Chromium's own form) compare the same way: the two differ only in what _canonical
        treats as equal ("[" and %5B, "|" and %7C) and in dot segments, which both resolve."""
        url = as_sent(url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return RobotsDecision(True, None, "non-http scheme", "")
        rules, note, robots_url, out_of_time = self._rules_for(url)
        if rules is None:
            return RobotsDecision(False, None, note, robots_url, out_of_time)
        return RobotsDecision(rules.allows(url), rules.crawl_delay, note, robots_url)


def check_robots_txt(
    url: str, *, user_agent: Optional[str] = None, timeout: float = 5.0
) -> Tuple[bool, Optional[float], str]:
    """Fetch robots.txt for url's host; returns (allowed, crawl_delay, note)."""
    decision = RobotsPolicy(user_agent, timeout=timeout).check(url)
    return decision.allowed, decision.crawl_delay, decision.note


class RequestPacer:
    """Starts a collection's requests to its site at least `delay` seconds apart, one at a
    time.

    One pacer serves every listing request of a run: each page, each retry (a 429/5xx
    cooldown pushes the next start further out), and in auto mode both transports. A request
    starts at least `delay` after the previous one actually started and after its response
    finished arriving (`finished`), so neither a late wake-up nor a slow connection setup
    shortens the gap the site sees. No request starts at or after the deadline.

    A claimed request owns the pacer until `finished` (or `release_async`), however it was
    claimed: `wait_sync` from any thread, `acquire_async`/`slot_async` from an event loop.
    No other request starts while it is in flight, so a robots.txt request from a worker
    thread never overlaps one of the browser's, nor the reverse. Every claim must be ended by
    exactly one `finished`; apply any cooldown the response asks for before that.
    """

    _POLL = 0.01  # how often an event loop waiter looks again while another request owns it

    def __init__(self, delay: float, *, last_start: Optional[float] = None) -> None:
        self.delay = max(0.0, delay)
        self.next_start = 0.0 if last_start is None else last_start + self.delay
        self._last_start = last_start
        self._last_end: Optional[float] = None
        self._lock = threading.RLock()
        self._released = threading.Condition(self._lock)
        self._owned = False  # a claimed request is in flight
        self._async_lock: Optional[asyncio.Lock] = None
        self._async_loop: Optional[asyncio.AbstractEventLoop] = None

    def cool_down(self, seconds: float) -> None:
        """Hold every later request back for at least `seconds` from now."""
        with self._lock:
            self.next_start = max(self.next_start, time.monotonic() + max(0.0, seconds))

    def finished(self) -> None:
        """End the request in flight: its response is complete, so the next one may start
        `delay` from now."""
        with self._lock:
            self._owned = False
            self._last_end = time.monotonic()
            self.next_start = max(self.next_start, self._last_end + self.delay)
            self._released.notify_all()

    def raise_delay(self, delay: float) -> None:
        """Use a longer delay from now on, counted from the last request too (Crawl-delay)."""
        with self._lock:
            self.delay = max(self.delay, delay)
            for at in (self._last_start, self._last_end):
                if at is not None:
                    self.next_start = max(self.next_start, at + self.delay)

    def _try_claim(self, deadline: Optional[float]) -> Tuple[Optional[bool], float]:
        """Under the lock: (True, 0) once claimed; (False, 0) when the start would be at or
        after the deadline; (None, seconds) to wait that long (or until released) first."""
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            return False, 0.0
        if self._owned:  # wait for finished(), at most until the deadline
            return None, math.inf if deadline is None else deadline - now
        if deadline is not None and max(now, self.next_start) >= deadline:
            return False, 0.0
        if self.next_start > now:
            return None, self.next_start - now
        self._owned = True
        self._started()
        return True, 0.0

    def _started(self) -> None:
        """Record that a claimed request starts now."""
        with self._lock:
            self._last_start = time.monotonic()
            self.next_start = max(self.next_start, self._last_start + self.delay)

    def wait_sync(self, deadline: Optional[float] = None) -> bool:
        """Block until a request may start (none in flight, spacing kept), and claim it;
        False if the deadline wins. The caller must call finished() when it is done."""
        while True:
            with self._lock:
                claimed, wait = self._try_claim(deadline)
                if claimed is not None:
                    return claimed
                if self._owned:  # wait for finished() (or the deadline)
                    self._released.wait(None if wait == math.inf else wait)
                    continue
            time.sleep(wait)

    @asynccontextmanager
    async def slot_async(
        self, deadline: Optional[float] = None, *, wanted: Optional[Callable[[], bool]] = None
    ) -> AsyncIterator[bool]:
        """Hold the site's single request slot for the length of one request.

        Waits for any other holder, then for the spacing, and yields True once the request
        may start (False when it could only start at or after the deadline, or when
        `wanted()` says it is no longer needed). On exit the delay is counted from then, so
        with the slot held until the response has arrived the next request starts `delay`
        after it, never while it is still in flight. Holders on the loop are served in
        arrival order.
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
                with self._lock:
                    claimed, wait = self._try_claim(deadline)
                    owned_elsewhere = claimed is None and self._owned
                if claimed is not None:
                    if not claimed:
                        lock.release()
                    return claimed
                # Another request (a worker thread's) is in flight: look again shortly.
                await asyncio.sleep(min(wait, self._POLL) if owned_elsewhere else wait)
        except BaseException:
            lock.release()
            raise

    def release_async(self) -> None:
        """End the request acquire_async() started: the next one waits `delay` from now."""
        self.finished()
        if self._async_lock is not None and self._async_lock.locked():
            self._async_lock.release()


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
