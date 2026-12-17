"""HTTP transport with per-host spacing, ETag support, timing, and raw HTML capture."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import requests
from bs4 import Tag

from scrapingstore.config import get_settings
from scrapingstore.ledger.models import Product
from scrapingstore.logger import get_logger
from scrapingstore.sources.oxylabs import extract_price, parse_card
from scrapingstore.sources.results import PageResult, ScrapeRunResult
from scrapingstore.transport.bounded import get_within
from scrapingstore.transport.collector import BaseScraper
from scrapingstore.transport.rate_limit import (
    REDIRECT_STATUSES,
    TRANSIENT_STATUSES,
    back_off,
    retry_after_seconds,
    retry_delay,
    worth_retrying,
)

logger = get_logger(__name__)


class StaticScraper(BaseScraper):
    """Requests-based static HTML collector.

    Every request (each page and each retry) waits on the run's pacer, so it starts at least
    `delay` seconds after the previous request started and after its response arrived. A
    429/5xx cooldown only ever adds to that, and it holds even when the page is not retried
    (the last attempt, or a 5xx such as 507), so the next page waits too. Redirects are not
    followed: the page is recorded as failed with the target it pointed to.
    """

    def __init__(self, base_url: Optional[str] = None, delay: float = 1.0, **kwargs):
        super().__init__(base_url, delay, **kwargs)
        self.session = self._create_session()
        self._etags: Dict[str, str] = {}

    def _create_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": get_settings().user_agent})
        return session

    def close(self) -> None:
        self.session.close()

    def scrape(
        self, max_pages: Optional[int] = None, *, resume: Optional[ScrapeRunResult] = None
    ) -> ScrapeRunResult:
        """Collect pages 1..max_pages. With `resume`, continue that run after its last page
        instead of starting over (auto mode's probe is page 1 of the run)."""
        if resume is None:
            run = self.new_run(max_pages, "static")
            first = 1
        else:
            run = resume
            run.requested_pages = max_pages
            self.last_run = run
            first = max((page.number for page in run.pages), default=0) + 1
        deadline = self.start_deadline()
        seen: set[str] = {page.fingerprint for page in run.pages if page.fingerprint}
        limit = min(max_pages or self.page_budget, self.page_budget)
        try:
            for number in range(first, limit + 1):
                if not self.remaining(deadline):
                    return run.finish("deadline")
                blocked = self.listing_block(number, deadline)
                if blocked is not None:
                    stop_reason, error = blocked
                    run.errors.append(error)
                    return run.finish(stop_reason)
                # Claim the page's first slot here, so a cancellation during the wait is not
                # recorded as a request.
                if not self.pacer.wait_sync(deadline):
                    return run.finish("deadline")
                try:
                    page = self._get_page(number, deadline, slot_claimed=True)
                except KeyboardInterrupt:
                    run.pages.append(
                        PageResult(
                            number,
                            self.page_url(number),
                            errors=["cancelled during request"],
                        )
                    )
                    raise
                run.pages.append(page)
                if self.on_page is not None:
                    self.on_page(page, run)
                if not self.remaining(deadline):
                    return run.finish("deadline", allow_source_end=False)
                reason = self.stopping_reason(run, seen, page)
                if reason:
                    return run.finish(reason)
        except KeyboardInterrupt:
            run.finish("cancelled")
            raise
        return run.finish(
            "page_limit" if max_pages and max_pages <= self.page_budget else "page_budget"
        )

    def _get_page(self, number: int, deadline: float, *, slot_claimed: bool = False) -> PageResult:
        url = self.page_url(number)
        result = PageResult(number, url)
        for attempt in range(1, self.max_attempts + 1):
            result.attempts = attempt
            paced = slot_claimed and attempt == 1  # the caller already waited for this one
            if not self.remaining(deadline):
                if paced:
                    self.pacer.finished()  # the request the caller claimed is not sent
                result.errors = ["run deadline exceeded"]
                return result
            if not (paced or self.pacer.wait_sync(deadline)):
                result.errors = ["run deadline exceeded"]
                return result
            retry_after = None
            started = time.perf_counter()
            seen: Dict[str, Any] = {}  # the status and Retry-After, once the headers are in

            def note_headers(response: Any, seen: Dict[str, Any] = seen) -> None:
                # A Retry-After holds back every later request to the site, whatever the
                # status (a 3xx, a 507 or a 200 may carry one), retried or not, and even
                # when the body that follows breaks off or arrives too slowly.
                response_headers: Any = getattr(response, "headers", None)
                seen["status"] = getattr(response, "status_code", None)
                seen["retry_after"] = (
                    response_headers.get("Retry-After")
                    if hasattr(response_headers, "get")
                    else None
                )
                asked = retry_after_seconds(seen["retry_after"])
                if asked is not None:
                    self.pacer.cool_down(asked)

            try:
                timeout_val = min(self.timeout, self.remaining(deadline))
                headers = {"If-None-Match": self._etags[url]} if url in self._etags else None
                try:
                    # The whole response, body included, must arrive within timeout_val,
                    # which is never past the run deadline.
                    response, body = get_within(
                        self.session,
                        url,
                        timeout_val,
                        on_headers=note_headers,
                        headers=headers,
                        allow_redirects=False,
                    )
                finally:
                    back_off(self.pacer, seen.get("status"), seen.get("retry_after"), attempt)
                    self.pacer.finished()
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                result.http_status = response.status_code
                result.elapsed_ms = round(elapsed_ms, 2)
                retry_after = seen.get("retry_after")
                if 200 <= response.status_code < 300:
                    etag = (
                        response.headers.get("ETag")
                        if isinstance(getattr(response, "headers", None), dict)
                        or hasattr(getattr(response, "headers", None), "get")
                        else None
                    )
                    if etag:
                        self._etags[url] = etag
                    parsed = self.adapter.parse_page(body, url, number)
                    parsed.attempts = attempt
                    parsed.http_status = response.status_code
                    parsed.elapsed_ms = result.elapsed_ms
                    parsed.bytes_received = len(body)
                    return parsed
                if response.status_code in REDIRECT_STATUSES:
                    target = (
                        response.headers.get("Location")
                        if hasattr(getattr(response, "headers", None), "get")
                        else None
                    )
                    where = f" to {urljoin(url, target)}" if target else ""
                    result.errors = [f"HTTP {response.status_code} redirect{where} not followed"]
                    return result
                result.errors = [f"HTTP {response.status_code}"]
                if response.status_code not in TRANSIENT_STATUSES:
                    return result
            except (requests.Timeout, requests.ConnectionError) as exc:
                result.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                result.errors = [f"{type(exc).__name__}: {exc}"]
                if not worth_retrying(seen.get("status")):
                    return result
            except Exception as exc:
                result.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
                result.errors = [f"{type(exc).__name__}: {exc}"]
                return result
            # Transient failure: the cooldown (Retry-After, or the backoff) holds for the host,
            # whether the next request is a retry of this page or the next page.
            pause = retry_delay(attempt, retry_after)
            self.pacer.cool_down(pause)
            if attempt < self.max_attempts and pause >= self.remaining(deadline):
                result.errors.append("retry exceeds remaining run deadline")
                return result
        return result

    def _parse_page(self, content: bytes, url: str) -> List[Product]:
        """Compatibility helper for parsing fixtures; collection uses PageResult."""
        return self.adapter.parse_page(content, url, 1).products

    @staticmethod
    def _extract_price(card: Tag) -> Optional[float]:
        return extract_price(card).value

    @staticmethod
    def _extract_availability(card: Tag) -> str:
        return parse_card(card, "https://fixture.test").availability
