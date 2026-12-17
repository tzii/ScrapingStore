"""Real Chromium collection against a local HTTP server (tests/loopback.py)."""

import asyncio
import json
import time
from typing import Iterator, List

import pytest

from scraper.product_scraper_browser import BrowserScraper
from scrapingstore.config import get_settings
from scrapingstore.transport.rate_limit import RequestPacer, RobotsPolicy
from tests.loopback import LoopbackSite, Reply, html, page_number, redirect, serve
from tests.test_collection_integrity import card_html

UA = "ScrapingStore/3.1 (+https://github.com/tzii/ScrapingStore)"


@pytest.fixture
def site(request) -> Iterator[LoopbackSite]:
    if not request.config.getoption("--run-browser"):
        pytest.skip("Use --run-browser")
    yield from serve(LoopbackSite())


def rendered_later(content: str) -> str:
    return (
        f"<body><script>setTimeout(() => document.body.innerHTML = {json.dumps(content)}, 100)"
        "</script></body>"
    )


def test_browser_collects_javascript_and_retains_http_failures(site):
    def respond(path: str, count: int) -> Reply:
        number = page_number(path)
        if number == 2 and count == 1:
            return 503, {"Retry-After": "0"}, b"Temporary error"
        if number == 3:
            return html("Access denied", status=403)
        if number == 5:
            return html('<p data-empty="true">Empty catalog</p>')
        price = None if number == 1 else "19,99 €"
        return html(rendered_later(card_html(identity=str(number), price=price)))

    site.routes["/products"] = respond
    scraper = BrowserScraper(site.url("/products"), delay=0, max_attempts=2, timeout=5)
    run = scraper.scrape(max_pages=5)
    assert run.status == "partial"
    assert run.stop_reason == "source_end"
    assert run.manifest()["pages_attempted"] == 5
    assert run.manifest()["pages_failed"] == 1
    assert run.manifest()["pages_succeeded"] == 4
    assert len(run.products) == 3
    assert run.products[0].price is None
    assert site.paths().count("/products?page=2") == 2
    assert site.paths().count("/products?page=3") == 1
    assert {a.user_agent for a in site.arrivals} == {get_settings().user_agent}


def test_browser_changed_layout_is_failure(site):
    site.routes["/"] = lambda path, count: html("<body>Unexpected layout</body>")
    run = BrowserScraper(site.url("/"), delay=0, timeout=0.3).scrape(1)
    assert run.status == "failed"
    assert "render_timeout" in run.pages[0].errors[0]


def test_browser_does_not_follow_a_redirect(site):
    site.routes["/products"] = lambda path, count: redirect("/elsewhere")
    site.routes["/elsewhere"] = lambda path, count: html(f"<body>{card_html()}</body>")
    run = BrowserScraper(site.url("/products"), delay=0, timeout=5).scrape(1)
    assert site.paths() == ["/products"]
    assert run.pages[0].errors == [f"HTTP 302 redirect to {site.url('/elsewhere')} not followed"]
    assert run.status == "failed"


def test_browser_checks_every_request_against_robots_txt(site):
    page = (
        "<body><script src='/private.js'></script><script src='/moved.js'></script>"
        f"{card_html()}</body>"
    )
    site.routes["/catalog"] = lambda path, count: html(page)
    site.routes["/moved.js"] = lambda path, count: redirect("/private/target.js")
    site.routes["/private.js"] = lambda path, count: (200, {}, b"")
    site.routes["/private/target.js"] = lambda path, count: (200, {}, b"")
    robots = RobotsPolicy(
        UA, fetch=lambda url, ua, timeout: (200, "User-agent: *\nDisallow: /private")
    )
    run = BrowserScraper(site.url("/catalog"), delay=0, timeout=5, robots=robots).scrape(1)
    assert run.status == "complete" and len(run.products) == 1
    # The forbidden script is never requested; the redirect to a forbidden path is not
    # followed (Chromium would follow it without asking the route handler again).
    assert sorted(site.paths()) == ["/catalog", "/moved.js"]
    assert run.configuration["robots_refused_requests"] == [
        f"robots_disallowed: {site.base}/robots.txt forbids {site.url('/private.js')} "
        "(robots.txt parsed)"
    ]


def test_browser_navigations_start_a_full_delay_apart(site):
    def respond(path: str, count: int) -> Reply:
        if page_number(path) == 2 and count == 1:
            return 503, {"Retry-After": "0"}, b"busy"
        return html(f"<body>{card_html(identity=str(page_number(path)))}</body>")

    class RecordingPacer(RequestPacer):
        def __init__(self, delay: float) -> None:
            super().__init__(delay)
            self.claims: List[float] = []

        def _started(self) -> None:
            self.claims.append(time.monotonic())
            super()._started()

    site.routes["/products"] = respond
    pacer = RecordingPacer(0.3)
    scraper = BrowserScraper(
        site.url("/products"), delay=0.3, concurrency=3, timeout=5, pacer=pacer
    )
    run = scraper.scrape(max_pages=3)
    assert len(run.products) == 3
    assert sorted(site.paths()) == sorted(
        ["/products", "/products?page=2", "/products?page=2", "/products?page=3"]
    )
    claim_gaps = [b - a for a, b in zip(pacer.claims, pacer.claims[1:], strict=False)]
    assert len(pacer.claims) == 4 and min(claim_gaps) >= 0.3
    assert min(site.gaps()) >= 0.3


def test_browser_page_requests_never_overlap(site):
    """Third review: with three pages rendering at once, a slow response held the next
    request back by less than its own duration. The next request now waits for it."""
    hold = 0.65

    def slow(path: str, count: int) -> Reply:
        time.sleep(hold)
        return html(f"<body>{card_html(identity=str(page_number(path)))}</body>")

    site.routes["/products"] = slow
    run = BrowserScraper(site.url("/products"), delay=0.25, concurrency=3, timeout=5).scrape(3)
    assert run.status == "complete" and len(run.products) == 3
    assert len(site.arrivals) == 3
    assert min(site.gaps()) >= hold + 0.25


def test_waiting_for_the_request_slot_does_not_use_the_navigation_timeout(site):
    """Third review: a 0.45 s navigation timeout ran out while a page waited 0.7 s for its turn."""
    site.routes["/products"] = lambda path, count: html(
        f"<body>{card_html(identity=str(page_number(path)))}</body>"
    )
    run = BrowserScraper(site.url("/products"), delay=0.7, concurrency=3, timeout=0.45).scrape(3)
    assert [p.errors for p in run.pages] == [[], [], []]
    assert run.status == "complete" and len(run.products) == 3
    assert min(site.gaps()) >= 0.7


def test_retry_after_holds_back_the_next_page_when_there_is_no_retry(site):
    # Pages render concurrently and either may be requested first: the first request to
    # arrive is the one throttled, and the other must wait out its Retry-After.
    def respond(path: str, count: int) -> Reply:
        if len(site.arrivals) == 1:
            return 429, {"Retry-After": "1"}, b"slow down"
        return html(f"<body>{card_html(identity=str(page_number(path)))}</body>")

    site.routes["/products"] = respond
    scraper = BrowserScraper(
        site.url("/products"), delay=0, concurrency=3, max_attempts=1, timeout=5
    )
    run = scraper.scrape(max_pages=2)
    assert sorted(p.http_status for p in run.pages) == [200, 429]
    assert sorted(site.paths()) == ["/products", "/products?page=2"]
    assert site.gaps()[0] >= 1.0


@pytest.mark.parametrize(
    "redirect_markup",
    [
        "<script>location.href = '/elsewhere'</script>",
        "<meta http-equiv='refresh' content='0;url=/elsewhere'>",
    ],
)
def test_a_page_cannot_redirect_itself(site, redirect_markup):
    """A script or meta refresh redirect would be a page request outside the request slot:
    it is refused and the page fails, as it does for an HTTP redirect."""
    page = f"<body>{card_html()}{redirect_markup}</body>"
    site.routes["/products"] = lambda path, count: html(page)
    site.routes["/elsewhere"] = lambda path, count: html(f"<body>{card_html()}</body>")
    run = BrowserScraper(site.url("/products"), delay=0, timeout=1).scrape(1)
    assert site.paths() == ["/products"]
    assert run.status == "failed"
    assert run.pages[0].errors == [
        f"page redirected itself to {site.url('/elsewhere')} (script or meta refresh); not followed"
    ]
    assert run.configuration["refused_page_navigations"] == [
        f"{site.url('/products')} -> {site.url('/elsewhere')}"
    ]


def test_a_self_redirect_to_a_forbidden_page_is_reported_as_a_redirect(site):
    """Fourth review: robots.txt refused the target first, so the page failed as a render
    timeout and only the robots list said why."""
    page = f"<body>{card_html()}<script>location.href = '/blocked'</script></body>"
    site.routes["/products"] = lambda path, count: html(page)
    robots = RobotsPolicy(
        UA, fetch=lambda url, ua, timeout: (200, "User-agent: *\nDisallow: /blocked")
    )
    run = BrowserScraper(site.url("/products"), delay=0, timeout=1, robots=robots).scrape(1)
    assert site.paths() == ["/products"]
    assert run.pages[0].errors == [
        f"page redirected itself to {site.url('/blocked')} (script or meta refresh); not followed"
    ]


def test_sync_wrapper_directs_async_callers_to_public_async_method():
    async def active_loop():
        with pytest.raises(RuntimeError, match="scrape_async"):
            BrowserScraper("https://fixture.test").scrape(1)

    asyncio.run(active_loop())


def test_deadline_retains_completed_pages_and_cancels_pending_work():
    import time
    from unittest.mock import AsyncMock

    from models import Product
    from scraper.results import PageResult

    async def scenario():
        scraper = BrowserScraper("https://fixture.test", delay=0)
        run = scraper.new_run(2, "browser")
        cancelled = []

        async def collect(context, number, semaphore, deadline):
            if number == 1:
                return PageResult(
                    1,
                    "https://fixture.test",
                    status="success",
                    products=[
                        Product(name="Completed", price=0, source_url="https://fixture.test")
                    ],
                )
            try:
                await asyncio.Future()
            finally:
                cancelled.append(number)

        scraper._scrape_single_page = collect
        reason = await scraper._collect_pages(AsyncMock(), run, time.monotonic() + 0.05)
        run.finish(reason)
        assert run.status == "partial" and run.stop_reason == "deadline"
        assert len(run.products) == 1
        assert run.manifest()["pages_attempted"] == 2
        assert cancelled == [2]

    asyncio.run(scenario())


def test_page_is_closed_when_async_collection_is_cancelled():
    import time
    from unittest.mock import AsyncMock

    async def scenario():
        context = AsyncMock()
        page = context.new_page.return_value
        page.goto.side_effect = asyncio.CancelledError
        scraper = BrowserScraper("https://fixture.test")
        with pytest.raises(asyncio.CancelledError):
            await scraper._scrape_single_page(
                context, 1, asyncio.Semaphore(1), time.monotonic() + 10
            )
        page.close.assert_awaited_once()

    asyncio.run(scenario())


# --- Fifth review: the scripts and data a page loads are paced per origin too ---


def test_a_page_s_scripts_are_spaced_like_its_pages(site):
    """Fifth review: with Crawl-delay 0.4 a page's two same-origin scripts arrived 0.019 s
    after the page and 0.002 s after each other."""
    site.routes["/products"] = lambda path, count: html(
        "<body><script src='/a.js'></script><script src='/b.js'></script>"
        f"{card_html(identity=str(page_number(path)))}</body>"
    )
    for script in ("/a.js", "/b.js"):
        site.routes[script] = lambda path, count: (
            200,
            {"Content-Type": "application/javascript"},
            b"",
        )
    run = BrowserScraper(site.url("/products"), delay=0.4, concurrency=3, timeout=10).scrape(2)
    assert run.status == "complete" and len(run.products) == 2
    assert sorted(site.paths()) == sorted(
        ["/products", "/products?page=2"] + ["/a.js", "/b.js"] * 2
    )
    assert min(site.gaps()) >= 0.4 - 0.03


def test_a_script_s_retry_after_holds_back_the_next_page(site):
    site.routes["/products"] = lambda path, count: html(
        f"<body><script src='/a.js'></script>{card_html(identity=str(page_number(path)))}</body>"
    )
    site.routes["/a.js"] = lambda path, count: (429, {"Retry-After": "1"}, b"")
    run = BrowserScraper(site.url("/products"), delay=0, concurrency=1, timeout=10).scrape(2)
    assert len(run.products) == 2
    assert site.paths()[:3] == ["/products", "/a.js", "/products?page=2"]
    assert site.gaps()[1] >= 1.0


# --- Sixth review: requests a closed page left waiting, URLs as Chromium sends them, and
# one origin's slow robots.txt ---


def test_requests_a_page_leaves_waiting_are_not_sent_when_it_closes(site):
    """Sixth review: a page that fired five fetch()es was read and closed while they waited
    for their turn; Chromium then sent all five within 2 ms."""
    site.routes["/products"] = lambda path, count: html(
        "<body><script>for (let i = 0; i < 5; i++) fetch('/data?i=' + i);</script>"
        f"{card_html(identity=str(page_number(path)))}</body>"
    )
    site.routes["/data"] = lambda path, count: (200, {"Content-Type": "text/plain"}, b"")
    run = BrowserScraper(site.url("/products"), delay=0.3, concurrency=2, timeout=10).scrape(2)
    time.sleep(0.5)  # anything sent after the run would arrive by now
    assert run.status == "complete" and len(run.products) == 2
    assert min(site.gaps()) >= 0.3 - 0.03, site.paths()


@pytest.mark.parametrize("path", ["/blocked", "/data"])
def test_a_page_that_keeps_making_requests_sends_none_of_them_as_it_closes(site, path):
    """Seventh review: a page whose timer fired a fetch() every 2 ms was closed while they
    kept coming; Chromium sent the ones still held for interception as the page went away,
    unpaced, even to a path robots.txt disallows."""
    site.routes["/products"] = lambda _, count: (
        200,
        {"Content-Type": "text/html", "Retry-After": "3"},
        (
            f"<body><script>let i = 0; setInterval(() => fetch('{path}?i=' + i++), 2);"
            f"</script>{card_html()}</body>"
        ).encode(),
    )
    site.routes[path] = lambda _, count: (200, {"Content-Type": "text/plain"}, b"")
    robots = RobotsPolicy(
        UA, fetch=lambda url, ua, timeout: (200, "User-agent: *\nDisallow: /blocked")
    )
    run = BrowserScraper(site.url("/products"), delay=0.1, timeout=10, robots=robots).scrape(1)
    time.sleep(0.5)  # anything sent as the page closed would arrive by now
    assert run.status == "complete" and len(run.products) == 1
    # The listing's Retry-After holds /data back for 3 s, longer than the page stays open.
    assert site.paths() == ["/products"]


_POPUP_SCRIPT = (
    "let p = open('about:blank'); p.document.write('<scr' + 'ipt>let i = 0; "
    "setInterval(() => fetch(\"/blocked?i=\" + i++), 2);</scr' + 'ipt>');"
)
_WORKER_SCRIPT = (
    "new Worker(URL.createObjectURL(new Blob(['let i = 0; setInterval(() => "
    "fetch(\"{url}?i=\" + i++), 2);'], {{type: 'text/javascript'}})));"
)


@pytest.mark.parametrize("opens", ["popup", "worker", "popup with window.open allowed"])
def test_requests_the_route_handler_never_sees_are_not_sent(site, opens, monkeypatch):
    """Eighth review: a page opened an about:blank popup and wrote into it a timer fetching
    /blocked (robots.txt Disallow) every 2 ms. Playwright never routed the popup's requests,
    so they went out unchecked, in bursts of 11 and 17. A worker's requests can escape the
    same way. window.open() now opens nothing, and Chromium has no network of its own: the
    third case allows popups again and relies on that alone."""
    from scrapingstore.transport import browser as browser_module

    if opens == "popup with window.open allowed":
        monkeypatch.setattr(browser_module, "_NO_POPUPS", "void 0;")
    script = _WORKER_SCRIPT.format(url=site.url("/blocked")) if opens == "worker" else _POPUP_SCRIPT
    site.routes["/products"] = lambda _, count: html(
        f"<body><script>{script}</script>{card_html()}</body>"
    )
    site.routes["/blocked"] = lambda _, count: (200, {"Content-Type": "text/plain"}, b"")
    robots = RobotsPolicy(
        UA, fetch=lambda url, ua, timeout: (200, "User-agent: *\nDisallow: /blocked")
    )
    run = BrowserScraper(site.url("/products"), delay=0.1, timeout=10, robots=robots).scrape(1)
    time.sleep(0.5)  # anything sent as the pages closed would arrive by now
    assert run.status == "complete" and len(run.products) == 1
    assert site.paths() == ["/products"]


def test_robots_txt_is_checked_against_the_url_chromium_sends(site):
    """Sixth review: requests encodes "[" as %5B, Chromium does not, so a Disallow written
    with brackets passed the check and the request was sent."""
    forbidden = ["/assets/a?ids[]=abc", "/assets/[x]", "/assets/q?x=1&ids[0]=23"]
    site.routes["/catalog"] = lambda path, count: html(
        "<body>" + "".join(f"<script src='{p}'></script>" for p in forbidden) + card_html()
    )
    for path in ("/assets/a", "/assets/[x]", "/assets/%5Bx%5D", "/assets/q"):
        site.routes[path] = lambda path, count: (200, {}, b"")
    rules = "User-agent: *\n" + "".join(f"Disallow: {p}$\n" for p in forbidden)
    robots = RobotsPolicy(UA, fetch=lambda url, ua, timeout: (200, rules))
    run = BrowserScraper(site.url("/catalog"), delay=0, timeout=5, robots=robots).scrape(1)
    assert run.status == "complete"
    assert site.paths() == ["/catalog"]
    assert len(run.configuration["robots_refused_requests"]) == 3


def test_a_slow_robots_txt_elsewhere_does_not_starve_the_site(site):
    """Sixth review: while another origin's robots.txt waited two seconds, the site's own
    script waited for the same lock and the page timed out."""
    site.routes["/products"] = lambda path, count: html(
        "<body><script>fetch('http://127.0.0.1:9/elsewhere.js');"
        "setTimeout(() => fetch('/a.js').then(() => document.body.innerHTML = "
        f"{json.dumps(card_html())}), 100);</script></body>"
    )
    site.routes["/a.js"] = lambda path, count: (200, {"Content-Type": "text/javascript"}, b"")

    def fetch(url: str, ua: str, timeout: float):
        if url.startswith("http://127.0.0.1:9/"):
            time.sleep(2)
        return 200, "User-agent: *\nAllow: /"

    robots = RobotsPolicy(UA, fetch=fetch)
    robots.check(site.url("/products"))
    run = BrowserScraper(
        site.url("/products"), delay=0, timeout=1, robots=robots, max_attempts=1
    ).scrape(1)
    assert run.status == "complete" and len(run.products) == 1, run.pages[0].errors


@pytest.mark.parametrize("where", ["page", "script"])
def test_a_5xx_that_is_not_retried_holds_back_the_next_request(site, monkeypatch, where):
    """Issue #15: after a 507 without Retry-After the next request started 0.119 s later."""
    monkeypatch.setenv("RETRY_BACKOFF", "0.8")

    def respond(path: str, count: int) -> Reply:
        if page_number(path) == 1 and where == "page":
            return 507, {}, b"full"
        script = "<script src='/a.js'></script>" if where == "script" else ""
        return html(f"<body>{script}{card_html(identity=str(page_number(path)))}</body>")

    site.routes["/products"] = respond
    site.routes["/a.js"] = lambda path, count: (507, {}, b"full")
    run = BrowserScraper(site.url("/products"), delay=0, timeout=5, concurrency=1).scrape(2)
    if where == "page":
        assert [(p.http_status, p.attempts) for p in run.pages] == [(507, 1), (200, 1)]
        assert site.paths() == ["/products", "/products?page=2"]
        assert site.gaps()[0] >= 0.8 - 0.03
    else:
        assert site.paths()[:3] == ["/products", "/a.js", "/products?page=2"]
        assert site.gaps()[1] >= 0.8 - 0.03


def test_a_browser_used_directly_keeps_the_crawl_delay(site):
    """Issue #14: only the CLI applied robots.txt's Crawl-delay."""
    site.routes["/products"] = lambda path, count: html(
        f"<body>{card_html(identity=str(page_number(path)))}</body>"
    )
    asked_at: List[float] = []

    def fetch(url: str, ua: str, timeout: float):
        asked_at.append(time.monotonic())
        return 200, "User-agent: *\nCrawl-delay: 0.4"

    robots = RobotsPolicy(UA, fetch=fetch)
    run = BrowserScraper(site.url("/products"), delay=0.02, timeout=5, robots=robots).scrape(3)
    assert run.status == "complete" and len(site.arrivals) == 3 and len(asked_at) == 1
    assert site.arrivals[0].at - asked_at[0] >= 0.4 - 0.03
    assert min(site.gaps()) >= 0.4 - 0.03
    assert run.configuration["delay"] == 0.4


def test_a_browser_run_out_of_time_for_robots_txt_ends_as_deadline(site):
    """Review of #26: it ended as "robots_disallowed", though the site had forbidden nothing."""
    robots = RobotsPolicy(UA, fetch=lambda url, ua, timeout: (302, "/rules.txt", "9"))
    scraper = BrowserScraper(site.url("/products"), delay=0, run_timeout=4, robots=robots)
    run = scraper.scrape(1)
    assert run.stop_reason == "deadline" and run.errors and site.paths() == []
