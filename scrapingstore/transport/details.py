"""Opt-in stock lookup: read availability from each product's own detail page.

Listing cards on the default source show no stock, so by default it is stored as Unknown.
`scrapingstore scrape --stock-from-details` fetches each product page instead (one request
per product URL, spaced like the listing pages) and keeps those pages as raw HTML blobs so
`reparse` can re-read them later.

Collection and replay share one policy (`resolve_detail_stock`); only the way a page is
obtained differs. Live collection fetches it over HTTP; `reparse` looks up what the original
run recorded, so a recorded failure stays a failure and stock is never read from evidence
the original run did not have.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Union
from urllib.parse import urljoin, urlsplit

import requests

from scrapingstore.config import get_settings
from scrapingstore.ledger.models import Product
from scrapingstore.sources.results import DetailPageResult, ScrapeRunResult
from scrapingstore.transport.bounded import get_within
from scrapingstore.transport.rate_limit import (
    TRANSIENT_STATUSES,
    RequestPacer,
    RobotsPolicy,
    back_off,
    retry_after_seconds,
    retry_delay,
    worth_retrying,
)

DetailCallback = Callable[[DetailPageResult, ScrapeRunResult], None]

# Transfer failures worth retrying: the request or its body did not arrive intact.
_TRANSIENT_ERRORS = (
    requests.Timeout,
    requests.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)


class DetailFacts(Protocol):
    availability: str
    raw: Optional[str]
    reason: Optional[str]
    title: Optional[str]


@dataclass
class FetchOutcome:
    """What the attempts to obtain one detail page produced."""

    content: Optional[bytes] = None
    http_status: Optional[int] = None
    attempts: int = 0
    elapsed_ms: Optional[float] = None
    errors: List[str] = field(default_factory=list)
    # Stock reason to record when there is no content; defaults to the fetch errors.
    reason: Optional[str] = None
    # Deliberately not requested (robots.txt forbids it): skipped, not failed.
    skipped: bool = False


Fetcher = Callable[[str], FetchOutcome]


def supports_detail_stock(adapter: Any) -> bool:
    return callable(getattr(adapter, "parse_detail_availability", None))


def _same_name(a: Optional[str], b: Optional[str]) -> bool:
    return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


def apply_detail_availability(product: Product, content: Union[str, bytes], adapter: Any) -> None:
    """Set product stock from a fetched detail page, refusing a page it cannot tie to it.

    The page must name the product (its title equals the listing name); otherwise the stock
    stays Unknown with the reason, and the page is still kept as evidence.
    """
    try:
        facts: DetailFacts = adapter.parse_detail_availability(content)
    except Exception as exc:  # a parser bug must not abort the other products
        product.availability = "Unknown"
        product.availability_raw = None
        product.availability_reason = f"detail page could not be parsed: {exc}"
    else:
        product.availability_raw = facts.raw
        if facts.title is None:
            product.availability = "Unknown"
            product.availability_reason = "detail page has no product title to match"
        elif not _same_name(facts.title, product.name):
            product.availability = "Unknown"
            product.availability_reason = (
                f"detail page is titled {facts.title!r}, not {product.name!r}"
            )
        else:
            product.availability = facts.availability
            product.availability_reason = facts.reason


def detail_page_count(run: ScrapeRunResult) -> int:
    """How many detail records `resolve_detail_stock` makes: one per distinct product URL,
    and one for each product without a URL. Progress totals use it."""
    urls = {p.product_url for p in run.products if p.product_url}
    return len(urls) + sum(1 for p in run.products if not p.product_url)


def resolve_detail_stock(
    run: ScrapeRunResult,
    adapter: Any,
    fetch: Fetcher,
    *,
    on_detail: Optional[DetailCallback] = None,
) -> None:
    """Read every in-scope product's stock from its detail page, as `fetch` provides it.

    Each distinct product URL on the listing's host is requested once, and its result is
    applied to every listing card with that URL. A product without such a URL keeps the
    listing's value and is recorded as skipped. Failures leave stock Unknown with the reason
    and make the run partial.

    A detail record belongs to the first card with its URL (the one the ledger keeps when
    cards repeat): later cards reuse the page, but their result never rewrites the record.
    """
    host = urlsplit(run.source_url).netloc.lower()
    run.configuration["stock_source"] = "detail_pages"
    done: Dict[str, DetailPageResult] = {}
    for product in run.products:
        url = product.product_url or ""
        if url and url in done:
            _apply(product, done[url], adapter)
            continue
        detail = DetailPageResult(product.source_key, url)
        run.detail_pages.append(detail)
        if url:
            done[url] = detail
        if not url or urlsplit(url).netloc.lower() != host:
            detail.status = "skipped"
            detail.errors.append("no product URL on the listing's host")
        else:
            outcome = fetch(url)
            detail.http_status = outcome.http_status
            detail.attempts = outcome.attempts
            detail.elapsed_ms = outcome.elapsed_ms
            if outcome.skipped:
                detail.status = "skipped"
                detail.errors = outcome.errors
                detail.failure_reason = outcome.reason
            elif outcome.content is None:
                detail.status = "failed"
                detail.errors = outcome.errors or ["no response"]
                detail.failure_reason = outcome.reason
            else:
                detail.status = "success"
                detail.set_raw_html(outcome.content)
        _apply(product, detail, adapter)
        if detail.status != "skipped":
            detail.availability = product.availability
        if on_detail is not None:
            on_detail(detail, run)
    failed = sum(d.status == "failed" for d in run.detail_pages)
    if failed:
        run.errors.append(
            f"detail_pages: {failed} of {len(run.detail_pages)} product pages failed; "
            "their stock is Unknown"
        )


def _apply(product: Product, detail: DetailPageResult, adapter: Any) -> None:
    if detail.status == "skipped":
        product.availability_reason = detail.failure_reason or "no detail page to read stock from"
    elif detail.raw_html is None:
        product.availability = "Unknown"
        product.availability_raw = None
        product.availability_reason = detail.failure_reason or (
            "detail page fetch failed: " + "; ".join(detail.errors or ["no response"])
        )
    else:
        apply_detail_availability(product, detail.raw_html, adapter)


class HttpDetailFetcher:
    """Fetch detail pages one at a time, politely, within the run's deadline.

    Requests wait on a RequestPacer: given the run's own (the CLI passes the listing
    scraper's), each starts at least `delay` after the previous request to the site started
    and after its response arrived, the listing pages and their cooldowns included.
    Redirects are not followed: a page that moved is recorded as a failure, so no request
    leaves the host or skips the spacing. A 429/5xx cooldown (Retry-After, or exponential
    backoff) also delays the next product's request.
    """

    def __init__(
        self,
        session: Any,
        *,
        delay: float,
        timeout: float = 30.0,
        max_attempts: int = 3,
        deadline: Optional[float] = None,
        robots: Optional[RobotsPolicy] = None,
        pacer: Optional[RequestPacer] = None,
    ) -> None:
        self.session = session
        self.robots = robots
        self.delay = delay
        self.timeout = timeout
        self.max_attempts = max_attempts
        self.deadline = deadline
        # Without the run's pacer, the first request waits `delay` from now.
        self.pacer = pacer or RequestPacer(delay, last_start=time.monotonic())

    def _left(self, at: float) -> Optional[float]:
        return None if self.deadline is None else self.deadline - at

    def __call__(self, url: str) -> FetchOutcome:
        outcome = FetchOutcome()
        if self.robots is not None:
            decision = self.robots.check_paced(url, self.pacer, deadline=self.deadline)
            if decision.out_of_time:  # nothing is known about the page: a failure, not a skip
                outcome.errors.append("run deadline exceeded")
                outcome.reason = "run deadline exceeded before the detail page was fetched"
                return outcome
            if not decision.allowed:
                outcome.skipped = True
                outcome.errors = [f"robots_disallowed: {decision.robots_url} forbids this page"]
                outcome.reason = "robots.txt forbids the detail page"
                return outcome
        for attempt in range(1, self.max_attempts + 1):
            # False when the request could only start at or after the deadline, including
            # when the wait itself overslept past it.
            if not self.pacer.wait_sync(self.deadline):
                outcome.errors.append("run deadline exceeded")
                outcome.reason = "run deadline exceeded before the detail page was fetched"
                return outcome
            started = time.monotonic()
            left = self._left(started)
            outcome.attempts = attempt
            request_timeout = self.timeout if left is None else max(0.001, min(self.timeout, left))
            retry_after: Optional[str] = None
            seen: Dict[str, Any] = {}  # the status and Retry-After, once the headers are in

            def note_headers(response: Any, seen: Dict[str, Any] = seen) -> None:
                # Any response may ask the crawler to wait (the next product's page waits
                # too), even one whose body then breaks off or arrives too slowly.
                seen["status"] = response.status_code
                seen["retry_after"] = response.headers.get("Retry-After")
                asked = retry_after_seconds(seen["retry_after"])
                if asked is not None:
                    self.pacer.cool_down(asked)

            try:
                try:
                    # Body included, within request_timeout (never past the run deadline).
                    response, body = get_within(
                        self.session,
                        url,
                        request_timeout,
                        on_headers=note_headers,
                        allow_redirects=False,
                    )
                finally:  # the next request also waits `delay` after this response
                    back_off(self.pacer, seen.get("status"), seen.get("retry_after"), attempt)
                    self.pacer.finished()
            except _TRANSIENT_ERRORS as exc:
                outcome.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                outcome.errors = [f"{type(exc).__name__}: {exc}"]
                late = self._left(time.monotonic())
                if late is not None and late <= 0:  # cut off by the run deadline
                    outcome.reason = "run deadline exceeded while the detail page was fetched"
                    return outcome
                if not worth_retrying(seen.get("status")):
                    return outcome
            except requests.RequestException as exc:
                outcome.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                outcome.errors = [f"{type(exc).__name__}: {exc}"]
                return outcome
            else:
                finished = time.monotonic()
                outcome.http_status = response.status_code
                outcome.elapsed_ms = round((finished - started) * 1000.0, 2)
                retry_after = response.headers.get("Retry-After")
                late = self._left(finished)
                if late is not None and late < 0:
                    outcome.errors = ["response arrived after the run deadline"]
                    outcome.reason = "run deadline exceeded while the detail page was fetched"
                    return outcome
                if 200 <= response.status_code < 300:
                    outcome.content = body
                    outcome.errors = []
                    return outcome
                if 300 <= response.status_code < 400:
                    target = response.headers.get("Location")
                    where = f" to {urljoin(url, target)}" if target else ""
                    outcome.errors = [f"HTTP {response.status_code} redirect{where} not followed"]
                    return outcome
                outcome.errors = [f"HTTP {response.status_code}"]
                if response.status_code not in TRANSIENT_STATUSES:
                    return outcome
            # Transient failure: cool down before the next request to this host, whether it
            # is a retry of this page or the next product's page.
            self.pacer.cool_down(retry_delay(attempt, retry_after))
        return outcome


def collect_detail_stock(
    run: ScrapeRunResult,
    adapter: Any,
    *,
    delay: float,
    timeout: float = 30.0,
    max_attempts: int = 3,
    deadline: Optional[float] = None,
    session: Optional[requests.Session] = None,
    on_detail: Optional[DetailCallback] = None,
    robots: Optional[RobotsPolicy] = None,
    pacer: Optional[RequestPacer] = None,
) -> None:
    """Fetch the detail page of every in-scope product and record its stock on the product.

    Pass the listing scraper's `pacer` so the first detail request keeps the spacing (and
    any cooldown) after the last listing request.
    """
    if not supports_detail_stock(adapter):
        run.errors.append(
            f"stock_from_details: the {getattr(adapter, 'name', 'selected')} source "
            "has no detail-page parser"
        )
        return
    own_session = session is None
    http = session or requests.Session()
    if own_session:
        http.headers.update({"User-Agent": get_settings().user_agent})
    fetcher = HttpDetailFetcher(
        http,
        delay=delay,
        timeout=timeout,
        max_attempts=max_attempts,
        deadline=deadline,
        robots=robots,
        pacer=pacer,
    )
    try:
        resolve_detail_stock(run, adapter, fetcher, on_detail=on_detail)
    finally:
        if own_session:
            http.close()
