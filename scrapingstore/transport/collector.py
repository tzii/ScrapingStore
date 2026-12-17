"""Shared BaseScraper policy and --type auto smart transport collector."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Callable, Optional, Tuple

from scrapingstore.config import get_settings
from scrapingstore.sources.base import SourceAdapter, default_page_url
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import PageResult, ScrapeRunResult
from scrapingstore.transport.rate_limit import RequestPacer, RobotsDecision, RobotsPolicy

ProgressCallback = Callable[[PageResult, ScrapeRunResult], None]


class BaseScraper(ABC):
    """Shared bounded collection policy, pagination, and stop-reason evaluation.

    Given `robots`, a scraper obeys the site's robots.txt in full, the CLI or not: the
    robots.txt request is spaced and bounded like the run's others, forbidden pages are not
    requested, and a Crawl-delay longer than `delay` replaces it.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        delay: float = 1.0,
        *,
        adapter: Optional[SourceAdapter] = None,
        page_budget: int = 200,
        run_timeout: float = 1800,
        max_attempts: Optional[int] = None,
        timeout: Optional[float] = None,
        on_page: Optional[ProgressCallback] = None,
        robots: Optional[RobotsPolicy] = None,
        pacer: Optional[RequestPacer] = None,
    ):
        settings = get_settings()
        max_att = settings.max_retries + 1 if max_attempts is None else max_attempts
        req_timeout = float(settings.default_timeout) if timeout is None else float(timeout)
        if page_budget < 1 or run_timeout <= 0 or max_att < 1 or req_timeout <= 0 or delay < 0:
            raise ValueError("Collection limits must be positive; delay must be non-negative")
        self.last_run: Optional[ScrapeRunResult] = None
        self.base_url = base_url if base_url is not None else settings.base_url
        self.delay = delay
        self.adapter: SourceAdapter = adapter or OxylabsAdapter()
        self.page_budget = page_budget
        self.run_timeout = run_timeout
        self.max_attempts = max_att
        self.timeout = req_timeout
        self.on_page = on_page
        self.robots = robots
        # Spacing for every listing request; auto mode shares one across both transports.
        self.pacer = pacer or RequestPacer(delay)
        # An absolute time.monotonic() deadline shared with other work of the same run (auto
        # mode's transports, detail pages); None means run_timeout from the start of scrape().
        self.run_deadline: Optional[float] = None

    def start_deadline(self) -> float:
        if self.run_deadline is None:
            return time.monotonic() + self.run_timeout
        return self.run_deadline

    def robots_block(self, url: str) -> Optional[str]:
        """The reason robots.txt forbids fetching url, or None when it may be fetched."""
        if self.robots is None:
            return None
        return self._refusal(url, self.robots.check(url))

    def listing_block(self, number: int, deadline: float) -> Optional[Tuple[str, str]]:
        """Why listing page `number` may not be requested, as (stop reason, error): robots.txt
        forbids it, or the run's time limit passes before robots.txt can be read. None when it
        may be. robots.txt is one of the run's requests: it shares the run's pacer and
        deadline, and a longer Crawl-delay becomes the run's delay."""
        if self.robots is None:
            return None
        url = self.page_url(number)
        decision = self.robots.check_paced(url, self.pacer, deadline=deadline)
        if decision.crawl_delay is not None and decision.crawl_delay > self.delay:
            self.delay = decision.crawl_delay
            if self.last_run is not None:
                self.last_run.configuration["delay"] = self.delay
        if decision.out_of_time:
            return "deadline", f"{decision.robots_url}: {decision.note}"
        refusal = self._refusal(url, decision)
        return None if refusal is None else ("robots_disallowed", refusal)

    @staticmethod
    def _refusal(url: str, decision: RobotsDecision) -> Optional[str]:
        if decision.allowed:
            return None
        return f"robots_disallowed: {decision.robots_url} forbids {url} ({decision.note})"

    def page_url(self, number: int) -> str:
        if hasattr(self.adapter, "page_url"):
            return self.adapter.page_url(self.base_url, number)
        return default_page_url(self.base_url, number)

    def new_run(self, max_pages: Optional[int], kind: str) -> ScrapeRunResult:
        if max_pages is not None and max_pages < 1:
            raise ValueError("max_pages must be positive")
        self.last_run = ScrapeRunResult(
            self.base_url,
            max_pages,
            kind,
            source_name=getattr(self.adapter, "name", "oxylabs"),
            configuration={
                "page_budget": self.page_budget,
                "run_timeout": self.run_timeout,
                "max_attempts": self.max_attempts,
                "timeout": self.timeout,
                "delay": self.delay,
                "adapter": getattr(self.adapter, "name", "oxylabs"),
                "delay_policy": "per-host sliding window",
            },
        )
        return self.last_run

    def close(self) -> None:  # noqa: B027
        """Release resources owned by this scraper."""

    @abstractmethod
    def scrape(self, max_pages: Optional[int] = None) -> ScrapeRunResult:
        pass

    @staticmethod
    def stopping_reason(run: ScrapeRunResult, seen: set[str], result: PageResult) -> Optional[str]:
        earlier = {
            product.source_key
            for page in run.pages
            if page.number < result.number
            for product in page.products
        }
        shown = {product.source_key for product in result.products}
        # The same page again, or every product on it already seen on earlier pages (in any
        # order): the source served old content for this page.
        if (result.fingerprint and result.fingerprint in seen) or (shown and shown <= earlier):
            result.errors.append("repeated_page: source repeated previously collected content")
            return "repeated_page"
        if result.fingerprint:
            seen.add(result.fingerprint)
        if result.source_end:
            return "source_end"
        processed = [page for page in run.pages if page.number <= result.number]
        if len(processed) >= 3 and all(p.status == "failed" for p in processed[-3:]):
            return "failure_budget"
        return None

    @staticmethod
    def remaining(deadline: float) -> float:
        return max(0.0, deadline - time.monotonic())


class AutoScraper(BaseScraper):
    """Try lightweight HTTP first; fall back to Playwright only on layout_unrecognized."""

    def __init__(self, base_url: Optional[str] = None, delay: float = 1.0, **kwargs):
        self._active: Optional[BaseScraper] = None
        super().__init__(base_url, delay, **kwargs)

    @property
    def last_run(self) -> Optional[ScrapeRunResult]:
        """The run in progress or last finished: the active transport's, so a run that is
        cancelled or fails part-way is saved with the pages it already collected."""
        if self._active is not None and self._active.last_run is not None:
            return self._active.last_run
        return self._last_run

    @last_run.setter
    def last_run(self, value: Optional[ScrapeRunResult]) -> None:
        self._last_run = value

    def scrape(self, max_pages: Optional[int] = None) -> ScrapeRunResult:
        from scrapingstore.transport.browser import BrowserScraper
        from scrapingstore.transport.http import StaticScraper

        deadline = self.start_deadline()
        static = StaticScraper(
            self.base_url,
            self.delay,
            adapter=self.adapter,
            page_budget=self.page_budget,
            run_timeout=self.run_timeout,
            max_attempts=self.max_attempts,
            timeout=self.timeout,
            on_page=self.on_page,
            robots=self.robots,
            pacer=self.pacer,
        )
        static.run_deadline = deadline
        self._active = static
        try:
            try:
                probe = static.scrape(max_pages=1 if (max_pages or 2) > 1 else max_pages)
            except BaseException:
                # Cancelled or failed during the probe: what it collected is saved as the
                # run, so give it the run's scope, not the probe's one page.
                if static.last_run is not None:
                    static.last_run.requested_pages = max_pages
                raise
            needs_browser = probe.status == "failed" and any(
                "layout_unrecognized" in err for page in probe.pages for err in page.errors
            )
            if not needs_browser:
                # Only a probe that stopped at its one-page limit has more to collect; any
                # other stop (source end, robots.txt, deadline, failure) ends the run here.
                if max_pages == 1 or probe.stop_reason != "page_limit":
                    probe.requested_pages = max_pages  # the run's scope, not the probe's
                    self.last_run = probe
                    return probe
                # Static works: carry on from the probe, which is page 1 of the run.
                full = static.scrape(max_pages=max_pages, resume=probe)
                self.last_run = full
                return full
        finally:
            static.close()

        browser = BrowserScraper(
            self.base_url,
            self.delay,
            adapter=self.adapter,
            page_budget=self.page_budget,
            run_timeout=self.run_timeout,
            max_attempts=self.max_attempts,
            timeout=self.timeout,
            on_page=self.on_page,
            robots=self.robots,
            pacer=self.pacer,
        )
        browser.run_deadline = deadline
        self._active = browser
        try:
            run = browser.scrape(max_pages=max_pages)
            self.last_run = run
            return run
        finally:
            browser.close()

    def close(self) -> None:
        if self._active is not None:
            self._active.close()
