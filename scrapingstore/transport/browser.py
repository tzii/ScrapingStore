"""Playwright browser transport with route blocking, sliding concurrency, and HTML archiving."""

from __future__ import annotations

import asyncio
import time
from typing import Dict, List, Literal, Optional, Set
from urllib.parse import urljoin

from playwright.async_api import (
    APIResponse,
    BrowserContext,
    Page,
    Request,
    Response,
    Route,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from scrapingstore.config import get_settings
from scrapingstore.sources.results import PageResult, ScrapeRunResult
from scrapingstore.transport.collector import BaseScraper
from scrapingstore.transport.rate_limit import (
    REDIRECT_STATUSES,
    TRANSIENT_STATUSES,
    RequestPacer,
    RobotsPolicy,
    as_sent,
    needs_backoff,
    retry_after_seconds,
    retry_delay,
)

_BLOCKED_RESOURCE_TYPES = {"image", "media", "font"}
_MAX_REFUSALS_RECORDED = 50
# A page closes only once none of its requests has been open for this long, and waits at
# most _SETTLE_LIMIT for that (and as long again for its document to unload).
_QUIET = 0.1
_SETTLE_LIMIT = 2.0
# Chromium itself is given no way out: every request it would send goes to a proxy that
# cannot be resolved, so it fails. Each request the run allows is fetched by Playwright's own
# client (route.fetch), so nothing the run needs is lost, and a request that escapes the
# route handler (a popup's, a worker's, one Chromium releases as a page closes) is never
# sent: robots.txt and the pacing cannot be bypassed that way.
_NO_NETWORK_ARGS = [
    "--proxy-server=http://no-network.invalid:9",
    "--proxy-bypass-list=<-loopback>",  # loopback addresses too
    "--host-resolver-rules=MAP * ~NOTFOUND",  # resolve nothing, the proxy included
]
# Run in every frame before its own scripts: window.open() opens nothing. A popup the page
# writes a script into (open("about:blank") then document.write) makes requests Playwright
# never routes, so neither robots.txt nor the pacing would apply to them.
_NO_POPUPS = """(() => {
  const refuse = function () { return null; };
  try {
    Object.defineProperty(window, "open", { value: refuse, writable: false, configurable: false });
  } catch (error) {
    window.open = refuse;
  }
})();"""


def _abort_code(message: str) -> str:
    """The network error a failed fetch is reported to Chromium as, so retries still apply."""
    text = message.casefold()
    if "timeout" in text:
        return "timedout"
    if "econnreset" in text:
        return "connectionreset"
    if "econnrefused" in text:
        return "connectionrefused"
    if "enotfound" in text or "eai_again" in text:
        return "namenotresolved"
    return "failed"


class BrowserScraper(BaseScraper):
    """Headless Chromium collector with sliding-window concurrency and asset route blocking.

    Every request the browser makes goes through one route handler: images, media and fonts
    are dropped (unless block_assets is off), anything robots.txt forbids for its own origin
    is refused, and the rest is fetched without following redirects. Chromium follows a
    redirect without asking the route handler again, so a 3xx is handed back without its
    Location: the page or resource is not loaded and a page records where it pointed.
    Requests go one at a time per origin, however many pages render at once, each starting
    at least `delay` (or that origin's Crawl-delay) after the previous one's response: a
    page load holds the site's request slot from before goto() until its document has
    arrived (that wait is not counted in the navigation timeout), and every script, style
    or data request a page makes while rendering takes the slot of its own origin in turn
    (that wait does count, so a page with many scripts renders slowly). A Retry-After on any
    response holds its origin back; so does a 429 or 5xx. A page may not navigate on its own
    (a script or meta refresh redirect): such a request is refused and recorded, like a
    redirect. Before a page closes, its document is unloaded (so its scripts and timers
    stop) and every request it still has, or makes while unloading, is aborted: once
    close() is called Playwright stops handing requests to the route handler, and Chromium
    sends a request still held for interception on its own when the page goes away.
    window.open() opens nothing: a popup's own requests are not routed (see _NO_POPUPS).
    Chromium has no network of its own (_NO_NETWORK_ARGS): what it may load, the route
    handler fetches for it, and anything that escapes the handler fails.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        delay: float = 1.0,
        *,
        concurrency: int = 3,
        block_assets: bool = True,
        **kwargs,
    ):
        super().__init__(base_url, delay, **kwargs)
        self.concurrency = max(1, concurrency)
        self.block_assets = block_assets
        self.refused_requests: List[str] = []
        self.refused_redirects: Dict[str, str] = {}
        self.refused_navigations: List[str] = []
        # The page whose goto() is in progress may make one main-frame request: that one.
        self._navigation_allowed: Dict[Page, int] = {}
        self._self_redirects: Dict[Page, str] = {}
        # Pages whose goto() holds the site's request slot until their document arrives, and
        # the attempt it is (for the backoff after a 429/5xx).
        self._holding_slot: Dict[Page, int] = {}
        # One pacer per origin other than the site's (the site's is self.pacer).
        self._origin_pacers: Dict[str, RequestPacer] = {}
        self._deadline: Optional[float] = None
        # Each page's requests still being handled, aborted before the page closes; and the
        # pages closing or closed, whose new requests are aborted at once (with when the
        # last of those arrived).
        self._open_routes: Dict[Page, Set[Route]] = {}
        self._closing: Set[Page] = set()
        self._last_route: Dict[Page, float] = {}

    def _pacer_for(self, url: str) -> RequestPacer:
        origin = RobotsPolicy._origin(as_sent(url))
        if origin == RobotsPolicy._origin(as_sent(self.page_url(1))):
            return self.pacer
        pacer = self._origin_pacers.get(origin)
        if pacer is None:
            pacer = RequestPacer(self.delay)
            if self.robots is not None:
                # Its robots.txt request is spaced with the rest; a robots.txt redirect that
                # already went there made it a pacer, which these requests then share.
                pacer = self.robots.adopt_pacer(url, pacer, deadline=self._deadline)
            self._origin_pacers[origin] = pacer
        return pacer

    @staticmethod
    def _page_of(request: Request) -> Optional[Page]:
        try:
            return request.frame.page
        except PlaywrightError:
            return None  # a service worker's request has no frame

    def _still_open(self, page: Optional[Page], route: Route) -> bool:
        return page is None or route in self._open_routes.get(page, ())

    @staticmethod
    async def _abort_quietly(route: Route) -> None:
        try:
            await route.abort("aborted")
        except PlaywrightError:
            pass  # already answered

    async def _settle_routes(self, page: Page) -> None:
        """Stop a page's requests before it closes.

        Once close() is called Playwright no longer hands the page's requests to the route
        handler, and Chromium sends any request still held for interception on its own as
        the page goes away, all at once and unpaced, robots.txt or not. So the page's new
        requests are aborted from here on, its document is unloaded (stopping its scripts
        and timers; keepalive requests made while it unloads are routed, and aborted, now),
        and it closes only once no request of its own has been open for a moment.
        """
        self._closing.add(page)
        self._last_route[page] = time.monotonic()

        async def abort_open() -> None:
            # An aborted request cannot be sent any more, and is no longer the page's: its
            # handler, still waiting for its turn, sees that and gives the turn up.
            # All at once: a page firing requests every few milliseconds leaves hundreds
            # waiting, and one round trip each would let the pacer hand a turn to one.
            routes = list(self._open_routes.get(page, ()))
            self._open_routes.get(page, set()).clear()
            await asyncio.gather(*(self._abort_quietly(route) for route in routes))

        await abort_open()
        try:
            await page.goto("about:blank", timeout=_SETTLE_LIMIT * 1000)
        except PlaywrightError:
            pass  # the page is closed already, or will not unload: closing it is all left
        limit = time.monotonic() + _SETTLE_LIMIT
        while time.monotonic() < limit:
            await abort_open()
            if time.monotonic() - self._last_route.get(page, 0.0) >= _QUIET:
                break
            await asyncio.sleep(0.01)
        self._open_routes.pop(page, None)

    @staticmethod
    def _hold_back(pacer: RequestPacer, response: Optional[APIResponse], attempt: int) -> None:
        """A Retry-After on any response, or a 429/5xx or failed fetch (None), holds the
        origin's next request back."""
        if response is None:
            pacer.cool_down(retry_delay(attempt, None))
            return
        asked = retry_after_seconds(response.headers.get("retry-after"))
        if asked is not None:
            pacer.cool_down(asked)
        elif needs_backoff(response.status):
            pacer.cool_down(retry_delay(attempt, None))

    def _release_page_slot(self, page: Page) -> None:
        if self._holding_slot.pop(page, None) is not None:
            self.pacer.release_async()

    async def _route(self, route: Route) -> None:
        request = route.request
        page = self._page_of(request)
        if page is not None:
            if page in self._closing:
                self._last_route[page] = time.monotonic()
                await self._abort_quietly(route)
                return
            self._open_routes.setdefault(page, set()).add(route)
        try:
            await self._handle(route, request, page)
        except PlaywrightError:
            pass  # the page closed while the request was in flight
        finally:
            if page is not None and page in self._open_routes:
                self._open_routes[page].discard(route)

    async def _handle(self, route: Route, request: Request, page: Optional[Page]) -> None:
        if self.block_assets and request.resource_type in _BLOCKED_RESOURCE_TYPES:
            await route.abort()
            return
        page_request = request.is_navigation_request() and request.frame.parent_frame is None
        # Decided before robots.txt, so a page that redirects itself is reported as such
        # whether or not robots.txt would also forbid where it points.
        if page_request and self._navigation_allowed.get(request.frame.page, 0) <= 0:
            # Not the request goto() is making (which holds the request slot): the page
            # is navigating itself. Redirects are not followed, so neither is this.
            self.refused_navigations.append(f"{request.frame.url} -> {request.url}")
            self._self_redirects.setdefault(request.frame.page, request.url)
            await route.abort("blockedbyclient")
            return
        pacer = self.pacer if page_request else self._pacer_for(request.url)
        if self.robots is not None:
            if self.robots.known(request.url):  # no request needed: no worker thread
                refusal = self.robots_block(request.url)
            else:
                refusal = await asyncio.to_thread(self.robots_block, request.url)
            if refusal:
                self.refused_requests.append(refusal)
                await route.abort("blockedbyclient")
                return
            crawl_delay = self.robots.check(request.url).crawl_delay  # cached by now
            if crawl_delay is not None and not page_request:
                pacer.raise_delay(crawl_delay)
        if page_request:
            # goto() took the site's slot for this request; it is released once the
            # document has arrived, so the page's own scripts can then take it in turn.
            page = request.frame.page
            self._navigation_allowed[page] -= 1
            try:
                response = await self._fetch(route)
                self._hold_back(pacer, response, self._holding_slot.get(page, 1))
            finally:
                self._release_page_slot(page)
        else:

            def wanted() -> bool:  # not once its page has closed (it was aborted then)
                return self._still_open(page, route)

            async with pacer.slot_async(self._deadline, wanted=wanted) as may_start:
                if not may_start:
                    if wanted():
                        await route.abort("timedout")
                    return
                response = await self._fetch(route)
                self._hold_back(pacer, response, 1)
        if response is None:
            return
        if response.status in REDIRECT_STATUSES:
            target = response.headers.get("location")
            self.refused_redirects[request.url] = urljoin(request.url, target) if target else ""
            headers = {k: v for k, v in response.headers.items() if k.casefold() != "location"}
            await route.fulfill(response=response, headers=headers)
            return
        await route.fulfill(response=response)

    async def _fetch(self, route: Route) -> Optional[APIResponse]:
        """Fetch a routed request without following redirects; None once it is aborted."""
        try:
            return await route.fetch(max_redirects=0, timeout=self.timeout * 1000)
        except PlaywrightError as exc:
            await route.abort(_abort_code(str(exc)))
            return None

    def scrape(self, max_pages: Optional[int] = None) -> ScrapeRunResult:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.scrape_async(max_pages))
        raise RuntimeError("Use await scraper.scrape_async() inside an active event loop")

    async def scrape_async(self, max_pages: Optional[int] = None) -> ScrapeRunResult:
        run = self.new_run(max_pages, "browser")
        deadline = self.start_deadline()
        self._deadline = deadline
        self._open_routes, self._closing, self._last_route = {}, set(), {}
        settings = get_settings()
        browser = None
        context = None
        try:
            async with async_playwright() as playwright:
                try:
                    browser = await playwright.chromium.launch(
                        headless=True,
                        args=_NO_NETWORK_ARGS,
                        timeout=max(
                            1,
                            min(settings.default_timeout, self.remaining(deadline)) * 1000,
                        ),
                    )
                    context = await asyncio.wait_for(
                        browser.new_context(user_agent=settings.user_agent),
                        timeout=self.remaining(deadline),
                    )
                    self.refused_requests, self.refused_redirects = [], {}
                    self.refused_navigations = []
                    await context.add_init_script(_NO_POPUPS)
                    await context.route("**/*", self._route)
                    reason = await self._collect_pages(context, run, deadline)
                    if self.refused_requests:
                        run.configuration["robots_refused_requests"] = sorted(
                            set(self.refused_requests)
                        )[:_MAX_REFUSALS_RECORDED]
                    if self.refused_navigations:
                        run.configuration["refused_page_navigations"] = sorted(
                            set(self.refused_navigations)
                        )[:_MAX_REFUSALS_RECORDED]
                    run.finish(reason)
                finally:
                    # Pages the run did not open itself (popups) settle too, before the
                    # context closes and Chromium would send what they still hold.
                    for page in list(context.pages) if context else []:
                        if page not in self._closing:
                            try:
                                await self._settle_routes(page)
                            except Exception as exc:
                                run.errors.append(f"cleanup_error: {exc}")
                    for resource in (context, browser):
                        if resource:
                            try:
                                await resource.close()
                            except Exception as exc:
                                run.errors.append(f"cleanup_error: {exc}")
        except asyncio.CancelledError:
            run.finish("cancelled")
            raise
        except Exception as exc:
            run.errors.append(f"{type(exc).__name__}: {exc}")
            run.finish("setup_or_browser_error")
        return run

    async def _collect_pages(
        self, context: BrowserContext, run: ScrapeRunResult, deadline: float
    ) -> str:
        limit = min(run.requested_pages or self.page_budget, self.page_budget)
        semaphore = asyncio.Semaphore(self.concurrency)
        seen: set[str] = set()

        for start in range(1, limit + 1, self.concurrency):
            if not self.remaining(deadline):
                return "deadline"
            numbers = list(range(start, min(start + self.concurrency, limit + 1)))
            blocked = next(
                (
                    (n, reason)
                    for n in numbers
                    if (reason := self.listing_block(n, deadline)) is not None
                ),
                None,
            )
            if blocked is not None:
                numbers = [n for n in numbers if n < blocked[0]]
                run.errors.append(blocked[1])
                if not numbers:
                    return self.blocked_reason(deadline)
            completed: list[PageResult] = []

            async def collect(number: int, batch: list[PageResult] = completed) -> None:
                result = await self._scrape_single_page(context, number, semaphore, deadline)
                batch.append(result)
                run.pages.append(result)
                if self.on_page is not None:
                    self.on_page(result, run)

            try:
                await asyncio.wait_for(
                    asyncio.gather(*(collect(n) for n in numbers)),
                    timeout=self.remaining(deadline),
                )
            except asyncio.CancelledError:
                finished = {page.number for page in completed}
                run.pages.extend(
                    PageResult(n, self.page_url(n), errors=["cancelled during collection"])
                    for n in numbers
                    if n not in finished
                )
                run.pages.sort(key=lambda p: p.number)
                raise
            except asyncio.TimeoutError:
                finished = {page.number for page in completed}
                completed.extend(
                    PageResult(n, self.page_url(n), errors=["run deadline exceeded"])
                    for n in numbers
                    if n not in finished
                )
                run.pages.extend(
                    page for page in completed if page.number not in {p.number for p in run.pages}
                )
                run.pages.sort(key=lambda p: p.number)
                return "deadline"

            run.pages.sort(key=lambda p: p.number)
            reason = None
            for page in sorted(completed, key=lambda p: p.number):
                page_reason = self.stopping_reason(run, seen, page)
                reason = reason or page_reason
            if reason:
                return reason
            if blocked is not None:
                return "robots_disallowed"

        return (
            "page_limit"
            if run.requested_pages and run.requested_pages <= self.page_budget
            else "page_budget"
        )

    async def _scrape_single_page(
        self,
        context: BrowserContext,
        number: int,
        semaphore: asyncio.Semaphore,
        deadline: float,
    ) -> PageResult:
        async with semaphore:
            result = PageResult(number, self.page_url(number))
            page = None
            try:
                page = await context.new_page()
                return await self._navigate(page, result, deadline)
            except Exception as exc:
                result.errors = [f"{type(exc).__name__}: {exc}"]
                return result
            finally:
                if page:
                    self._self_redirects.pop(page, None)
                    try:
                        try:
                            await self._settle_routes(page)
                        finally:  # cancelled while it settles, the page still closes
                            await page.close()
                    except Exception as exc:
                        result.errors.append(f"page_cleanup_error: {exc}")
                        result.status = "partial" if result.products else "failed"

    async def _navigate(self, page: Page, result: PageResult, deadline: float) -> PageResult:
        for attempt in range(1, self.max_attempts + 1):
            result.attempts = attempt
            if not self.remaining(deadline):
                result.errors = ["run deadline exceeded"]
                return result
            # Take the site's request slot before goto(), so the wait is not taken from the
            # navigation timeout. The route handler releases it once the document has arrived
            # (and applies any cooldown first); if no request was made, it is released here.
            if not await self.pacer.acquire_async(deadline):
                result.errors = ["run deadline exceeded"]
                return result
            self._holding_slot[page] = attempt
            started = time.perf_counter()
            response: Optional[Response] = None
            failure: Optional[PlaywrightError] = None
            self._navigation_allowed[page] = 1
            try:
                response = await page.goto(
                    result.url,
                    timeout=max(1, min(self.timeout, self.remaining(deadline)) * 1000),
                    wait_until="domcontentloaded",
                )
            except PlaywrightError as exc:
                failure = exc
            finally:
                self._navigation_allowed.pop(page, None)
                self._release_page_slot(page)
            result.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            verdict = self._judge(result, response, failure, deadline)
            if verdict == "render":
                rendered = await self._read_rendered(page, result, deadline, started)
                target = self._self_redirects.get(page)
                if target and rendered.status == "failed":
                    # Chromium shows an error page in place of the refused navigation.
                    rendered.errors = [
                        f"page redirected itself to {target} (script or meta refresh); not followed"
                    ]
                return rendered
            if verdict == "stop":
                return result
        return result

    def _judge(
        self,
        result: PageResult,
        response: Optional[Response],
        failure: Optional[PlaywrightError],
        deadline: float,
    ) -> Literal["render", "retry", "stop"]:
        """Record what a navigation returned and say what happens next."""
        retry_after: Optional[str] = None
        if failure is not None:
            result.errors = [f"navigation_error: {failure}"]
            if not self._transient_error(failure):
                return "stop"
        elif response is None:
            result.errors = ["navigation returned no HTTP response"]
            return "stop"
        else:
            result.http_status = response.status
            if 200 <= response.status < 300:
                return "render"
            if response.status in REDIRECT_STATUSES:
                target = self.refused_redirects.get(response.url) or self.refused_redirects.get(
                    result.url
                )
                where = f" to {target}" if target else ""
                result.errors = [f"HTTP {response.status} redirect{where} not followed"]
                return "stop"
            result.errors = [f"HTTP {response.status}"]
            if response.status not in TRANSIENT_STATUSES:
                return "stop"
            retry_after = response.headers.get("retry-after")
        # Transient failure: hold later requests back (Retry-After, or the backoff), whether
        # the next one is a retry of this page or another page.
        pause = retry_delay(result.attempts, retry_after)
        self.pacer.cool_down(pause)
        if result.attempts < self.max_attempts and pause >= self.remaining(deadline):
            result.errors.append("retry exceeds remaining run deadline")
            return "stop"
        return "retry"

    @staticmethod
    def _transient_error(error: PlaywrightError) -> bool:
        return isinstance(error, PlaywrightTimeoutError) or any(
            code in str(error)
            for code in (
                "ERR_CONNECTION_RESET",
                "ERR_CONNECTION_CLOSED",
                "ERR_TIMED_OUT",
                "ERR_NAME_NOT_RESOLVED",
            )
        )

    async def _read_rendered(
        self, page: Page, result: PageResult, deadline: float, started: float
    ) -> PageResult:
        try:
            await page.wait_for_function(
                "args => document.querySelector(args.selector) || "
                "document.body.innerText.includes(args.empty)",
                arg={
                    "selector": self.adapter.ready_selector,
                    "empty": self.adapter.empty_text,
                },
                timeout=max(1, min(self.timeout, self.remaining(deadline)) * 1000),
            )
        except PlaywrightTimeoutError:
            result.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            result.errors = ["render_timeout: no product cards or confirmed empty state"]
            return result
        content = await page.content()
        parsed = self.adapter.parse_page(content, result.url, result.number)
        parsed.attempts = result.attempts
        parsed.http_status = result.http_status
        parsed.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return parsed
