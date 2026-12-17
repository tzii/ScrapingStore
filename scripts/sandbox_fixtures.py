"""Download the Oxylabs sandbox ground-truth fixtures: listing pages 1-2 and every product page.

This script deliberately does not import scrapingstore. It saves the bytes exactly as the
server sent them, with a fetch log, so the ground truth does not depend on the code it checks.

Run from the repository root:
    python scripts/sandbox_fixtures.py [--out tests/fixtures/oxylabs_sandbox]

Requests are sent one at a time, at least MIN_INTERVAL seconds apart (measured between
request starts), with the project's User-Agent. robots.txt is read first: a page it forbids
stops the download, as does a robots.txt that cannot be read (only a 4xx other than 429 means
there are no rules), and a longer Crawl-delay is used. A page that answers anything but 200
stops the download, so nothing is sent after a 429 or a 5xx, and a Retry-After on any other
response is waited out. A Crawl-delay or Retry-After over MAX_WAIT seconds stops the download.
Redirects are not followed: a page that moved stops the download, so every saved file is the
response to the URL logged for it.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://sandbox.oxylabs.io"
LISTING_PAGES = (1, 2)
MIN_INTERVAL = 1.5
MAX_WAIT = 300.0  # a site asking for a longer pause than this stops the download
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = REPO_ROOT / "tests" / "fixtures" / "oxylabs_sandbox"


def project_user_agent() -> str:
    """Rebuild scrapingstore.config.DEFAULT_USER_AGENT from pyproject.toml, without importing it."""
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit("could not read the project version from pyproject.toml")
    return f"ScrapingStore/{match.group(1)} (+https://github.com/tzii/ScrapingStore)"


def listing_url(page: int) -> str:
    return f"{BASE}/products" if page == 1 else f"{BASE}/products?page={page}"


class _CardLinks(HTMLParser):
    """Collect /products/<id> hrefs of a.card-header links inside div.product-card, in order."""

    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        match = re.fullmatch(r"/products/(\d+)", values.get("href") or "")
        if "card-header" in classes and match and match.group(1) not in self.ids:
            self.ids.append(match.group(1))


def _seconds(text: str) -> float | None:
    """A number of seconds (".35", "2.", "1e3" too), or None: a negative one or NaN is none."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def robots_rules(text: str, user_agent: str) -> tuple[list[tuple[bool, str]], float]:
    """The (allowed, pattern) rules and the Crawl-delay (0 if none) that apply to user_agent:
    those of every group naming its product token, else of every `*` group (RFC 9309 2.2.1)."""
    token = user_agent.split("/", 1)[0].strip().lower()
    groups: list[tuple[set[str], list[tuple[str, str]]]] = []
    naming = False  # no Allow or Disallow yet: another User-agent line joins the group
    for line in text.removeprefix("\ufeff").splitlines():
        key, colon, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not colon:
            continue
        if key == "user-agent":
            if not naming:
                groups.append((set(), []))
            groups[-1][0].add(value.split("/", 1)[0].strip().lower())
            naming = True
        elif key in ("allow", "disallow", "crawl-delay") and groups:
            groups[-1][1].append((key, value))
            naming = naming and key == "crawl-delay"
    mine = [lines for names, lines in groups if token in names]
    chosen = mine or [lines for names, lines in groups if "*" in names]
    rules: list[tuple[bool, str]] = []
    delay = 0.0
    for key, value in (line for lines in chosen for line in lines):
        if key != "crawl-delay":
            if value:  # an empty Disallow forbids nothing
                rules.append((key == "allow", value))
        else:
            delay = max(delay, _seconds(value) or 0.0)
    return rules, delay


def _plain(text: str) -> str:
    """A path or pattern with %-encoded letters, digits and -._~ decoded (%70 and p are one)."""

    def decode(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if re.fullmatch(r"[A-Za-z0-9._~-]", char) else match.group(0).upper()

    return re.sub(r"%([0-9A-Fa-f]{2})", decode, text)


def robots_allow(rules: list[tuple[bool, str]], url: str) -> bool:
    """Whether the longest rule that matches url's path and query allows it (Allow wins a tie;
    no match allows it). `*` matches anything and a final `$` the end (RFC 9309 2.2.2-3)."""
    parts = urllib.parse.urlsplit(url)
    target = _plain((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    best = (-1, True)
    for allowed, pattern in rules:
        pattern = _plain(pattern)
        regex = ".*".join(re.escape(part) for part in pattern.removesuffix("$").split("*"))
        if re.match(regex + (r"\Z" if pattern.endswith("$") else ""), target):
            best = max(best, (len(pattern), allowed))
    return best[1]


def retry_after_seconds(header: str | None) -> float:
    """Seconds a Retry-After header asks for (a number or an HTTP date); 0 if none is readable."""
    text = (header or "").strip()
    if (seconds := _seconds(text)) is not None:
        return seconds
    try:
        at = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0.0
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return max(0.0, (at - datetime.now(timezone.utc)).total_seconds())


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None  # urllib then raises HTTPError for the 3xx instead of following it


class Fetcher:
    """Gets pages one at a time, each allowed by its origin's robots.txt, which is read first."""

    def __init__(self, user_agent: str, min_interval: float = MIN_INTERVAL) -> None:
        self.user_agent = user_agent
        self.min_interval = min_interval
        self.starts: list[float] = []  # time.monotonic() of every request, robots.txt included
        self._sent_at = datetime.now(timezone.utc)  # when the last request started
        self.log: list[dict[str, object]] = []
        self.robots: dict[str, dict[str, object]] = {}  # what each origin's robots.txt said
        self._rules: dict[str, list[tuple[bool, str]]] = {}
        self._not_before = 0.0  # a Retry-After the last response asked for
        self._opener = urllib.request.build_opener(_RefuseRedirects)

    def _send(self, url: str) -> tuple[int, Message, bytes]:
        """One GET, spaced after the last one: (status, headers, body), whatever the status."""
        earliest = self._not_before
        if self.starts:
            earliest = max(earliest, self.starts[-1] + self.min_interval)
        while (wait := earliest - time.monotonic()) > 0:
            time.sleep(wait)
        self.starts.append(time.monotonic())
        self._sent_at = datetime.now(timezone.utc)
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with self._opener.open(request, timeout=30) as response:
                status, headers, body = response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            with error:
                status, headers, body = error.code, error.headers, b""
        except (OSError, http.client.HTTPException) as error:  # no answer, or it broke off
            raise SystemExit(f"{url}: {error}; not saved") from None
        asked = retry_after_seconds(headers.get("Retry-After"))
        if asked > MAX_WAIT:
            raise SystemExit(f"{url}: HTTP {status} asks to wait {asked:.0f} s; stopped")
        self._not_before = time.monotonic() + asked
        return status, headers, body

    def _check_robots(self, url: str) -> None:
        """Stop unless the robots.txt of url's origin allows it (read once per origin)."""
        origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(url))
        if origin not in self._rules:
            robots_url = f"{origin}/robots.txt"
            status, headers, body = self._send(robots_url)
            if status != 200 and (status == 429 or not 400 <= status < 500):
                raise SystemExit(f"{robots_url}: HTTP {status}; rules unknown, nothing fetched")
            coding = (headers.get("Content-Encoding") or "identity").strip().lower()
            if status == 200 and coding != "identity":  # never asked for: urllib does not decode it
                raise SystemExit(f"{robots_url}: sent as {coding}; rules unknown, nothing fetched")
            rules, delay = robots_rules(body.decode("utf-8", errors="replace"), self.user_agent)
            if delay > MAX_WAIT:
                raise SystemExit(f"{robots_url}: asks for {delay:g} s between requests; stopped")
            self._rules[origin] = rules
            self.robots[origin] = {"url": robots_url, "status": status, "crawl_delay": delay}
            self.min_interval = max(self.min_interval, delay)
        if not robots_allow(self._rules[origin], url):
            raise SystemExit(f"{url}: forbidden by {origin}/robots.txt; not requested")

    def get(self, url: str) -> bytes:
        self._check_robots(url)
        status, headers, body = self._send(url)
        if status != 200:
            target = headers.get("Location")
            moved = f" redirect to {urllib.parse.urljoin(url, target)}" if target else ""
            raise SystemExit(f"{url}: HTTP {status}{moved}; not saved")
        self.log.append(
            {
                "url": url,
                "status": status,
                "started_at": self._sent_at.isoformat(timespec="milliseconds"),
                "bytes": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
                "content_type": headers.get("Content-Type"),
                "etag": headers.get("ETag"),
                "date": headers.get("Date"),
            }
        )
        print(f"{status} {len(body):>7} B  {url}", file=sys.stderr)
        return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    out: Path = args.out
    (out / "listing").mkdir(parents=True, exist_ok=True)
    (out / "products").mkdir(parents=True, exist_ok=True)

    fetcher = Fetcher(project_user_agent())
    product_ids: list[str] = []
    for page in LISTING_PAGES:
        body = fetcher.get(listing_url(page))
        (out / "listing" / f"page-{page}.html").write_bytes(body)
        links = _CardLinks()
        links.feed(body.decode("utf-8"))
        if not links.ids:
            raise SystemExit(f"listing page {page}: no product links found")
        product_ids.extend(i for i in links.ids if i not in product_ids)

    for product_id in product_ids:
        body = fetcher.get(f"{BASE}/products/{product_id}")
        (out / "products" / f"{product_id}.html").write_bytes(body)

    starts = fetcher.starts
    gaps = [round(b - a, 3) for a, b in zip(starts, starts[1:], strict=False)]
    log = {
        "user_agent": fetcher.user_agent,
        "robots_txt": list(fetcher.robots.values()),
        "min_interval_seconds": fetcher.min_interval,
        "smallest_gap_between_request_starts_seconds": min(gaps) if gaps else None,
        "listing_pages": list(LISTING_PAGES),
        "product_ids": product_ids,
        "requests": fetcher.log,
    }
    (out / "fetch_log.json").write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
    print(
        f"saved {len(LISTING_PAGES)} listing pages and {len(product_ids)} product pages to {out}; "
        f"smallest gap {log['smallest_gap_between_request_starts_seconds']} s",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
