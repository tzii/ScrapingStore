"""Download the Oxylabs sandbox ground-truth fixtures: listing pages 1-2 and every product page.

This script deliberately does not import scrapingstore. It saves the bytes exactly as the
server sent them, with a fetch log, so the ground truth does not depend on the code it checks.

Run from the repository root:
    python scripts/sandbox_fixtures.py [--out tests/fixtures/oxylabs_sandbox]

Requests are sent one at a time, at least MIN_INTERVAL seconds apart (measured between
request starts), with the project's User-Agent. Redirects are not followed: a page that
moved stops the download, so every saved file is the response to the URL logged for it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://sandbox.oxylabs.io"
LISTING_PAGES = (1, 2)
MIN_INTERVAL = 1.5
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


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None  # urllib then raises HTTPError for the 3xx instead of following it


class Fetcher:
    def __init__(self, user_agent: str, min_interval: float = MIN_INTERVAL) -> None:
        self.user_agent = user_agent
        self.min_interval = min_interval
        self._last_start: float | None = None
        self.log: list[dict[str, object]] = []
        self._opener = urllib.request.build_opener(_RefuseRedirects)

    def get(self, url: str) -> bytes:
        if self._last_start is not None:
            wait = self.min_interval - (time.monotonic() - self._last_start)
            if wait > 0:
                time.sleep(wait)
        self._last_start = time.monotonic()
        started_at = datetime.now(timezone.utc)
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with self._opener.open(request, timeout=30) as response:
                body = response.read()
                status = response.status
                headers = response.headers
        except urllib.error.HTTPError as error:
            target = error.headers.get("Location") if error.headers else None
            moved = f" redirect to {urllib.parse.urljoin(url, target)}" if target else ""
            raise SystemExit(f"{url}: HTTP {error.code}{moved}; not saved") from None
        if status != 200:
            raise SystemExit(f"{url}: HTTP {status}")
        self.log.append(
            {
                "url": url,
                "status": status,
                "started_at": started_at.isoformat(timespec="milliseconds"),
                "monotonic_start": round(self._last_start, 3),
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

    starts = [float(entry["monotonic_start"]) for entry in fetcher.log]  # type: ignore[arg-type]
    gaps = [round(b - a, 3) for a, b in zip(starts, starts[1:], strict=False)]
    for entry in fetcher.log:
        del entry["monotonic_start"]
    log = {
        "user_agent": fetcher.user_agent,
        "min_interval_seconds": MIN_INTERVAL,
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
