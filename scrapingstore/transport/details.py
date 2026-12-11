"""Opt-in stock lookup: read availability from each product's own detail page.

Listing cards on the default source show no stock, so by default it is stored as Unknown.
`scrapingstore scrape --stock-from-details` fetches each product page instead (one request
per product, spaced like the listing pages) and keeps those pages as raw HTML blobs so
`reparse` can re-read them later.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional, Protocol, Union
from urllib.parse import urlsplit

import requests

from scrapingstore.config import get_settings
from scrapingstore.ledger.models import Product
from scrapingstore.sources.results import DetailPageResult, ScrapeRunResult
from scrapingstore.transport.rate_limit import TRANSIENT_STATUSES, retry_delay

DetailCallback = Callable[[DetailPageResult, ScrapeRunResult], None]


class DetailFacts(Protocol):
    availability: str
    raw: Optional[str]
    reason: Optional[str]
    title: Optional[str]


def supports_detail_stock(adapter: Any) -> bool:
    return callable(getattr(adapter, "parse_detail_availability", None))


def _same_name(a: Optional[str], b: Optional[str]) -> bool:
    return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


def apply_detail_availability(
    product: Product, detail: DetailPageResult, content: Union[str, bytes], adapter: Any
) -> None:
    """Set product stock from a fetched detail page, refusing a page for another product."""
    facts: DetailFacts = adapter.parse_detail_availability(content)
    if facts.title is not None and not _same_name(facts.title, product.name):
        product.availability = "Unknown"
        product.availability_raw = facts.raw
        product.availability_reason = f"detail page is titled {facts.title!r}, not {product.name!r}"
    else:
        product.availability = facts.availability
        product.availability_raw = facts.raw
        product.availability_reason = facts.reason
    detail.availability = product.availability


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
) -> None:
    """Fetch the detail page of every in-scope product and record its stock on the product.

    Requests go one at a time to the listing's host only, at least `delay` seconds apart
    (counted from the previous request's start, including the last listing page).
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
    host = urlsplit(run.source_url).netloc.lower()
    run.configuration["stock_source"] = "detail_pages"
    next_start = time.monotonic() + delay
    try:
        for product in run.products:
            url = product.product_url or ""
            detail = DetailPageResult(product.source_key, url)
            run.detail_pages.append(detail)
            if not url or urlsplit(url).netloc.lower() != host:
                detail.status = "skipped"
                detail.errors.append("no product URL on the listing's host")
                product.availability_reason = "no detail page to read stock from"
                continue
            content = None
            for attempt in range(1, max_attempts + 1):
                if deadline is not None and max(next_start, time.monotonic()) >= deadline:
                    detail.errors.append("run deadline exceeded")
                    break
                wait = next_start - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                started = time.monotonic()
                next_start = started + delay
                detail.attempts = attempt
                retry_after = None
                try:
                    response = http.get(url, timeout=timeout)
                    detail.http_status = response.status_code
                    detail.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                    if 200 <= response.status_code < 300:
                        content = response.content
                        break
                    detail.errors = [f"HTTP {response.status_code}"]
                    if response.status_code not in TRANSIENT_STATUSES:
                        break
                    retry_after = response.headers.get("Retry-After")
                except (requests.Timeout, requests.ConnectionError) as exc:
                    detail.elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
                    detail.errors = [f"{type(exc).__name__}: {exc}"]
                if attempt < max_attempts:
                    next_start = max(
                        next_start, time.monotonic() + retry_delay(attempt, retry_after)
                    )
            if content is None:
                product.availability = "Unknown"
                product.availability_raw = None
                product.availability_reason = "detail page fetch failed: " + "; ".join(
                    detail.errors or ["no response"]
                )
            else:
                detail.errors = []
                detail.status = "success"
                detail.set_raw_html(content)
                apply_detail_availability(product, detail, content, adapter)
            if on_detail is not None:
                on_detail(detail, run)
    finally:
        if own_session:
            http.close()
    failed = sum(d.status == "failed" for d in run.detail_pages)
    if failed:
        run.errors.append(
            f"detail_pages: {failed} of {len(run.detail_pages)} product pages failed; "
            "their stock is Unknown"
        )
