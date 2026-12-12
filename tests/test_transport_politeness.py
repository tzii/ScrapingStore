"""What listing requests actually do on the wire: spacing, retries and redirects.

Each test runs a real HTTP server on 127.0.0.1 and measures when requests arrive, so it
checks the requests a collection sent, not the settings it was given.
"""

from __future__ import annotations

from typing import Any, Iterator, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from scrapingstore.cli.app import app
from scrapingstore.transport.collector import AutoScraper
from scrapingstore.transport.http import StaticScraper
from scrapingstore.transport.rate_limit import RequestPacer
from tests.loopback import LoopbackSite, Reply, html, page_number, redirect, serve
from tests.test_collection_integrity import card_html

# Server-side arrival times: allow for scheduling jitter between "request sent" and
# "request received" on a loaded machine, which can only shrink a measured gap slightly.
JITTER = 0.03


def listing(path: str, count: int) -> Reply:
    number = page_number(path)
    return html(f"<body>{card_html(identity=str(number), price='19,99 €')}</body>")


@pytest.fixture
def site() -> Iterator[LoopbackSite]:
    yield from serve(LoopbackSite())


def _static(site: LoopbackSite, delay: float, **kwargs: Any) -> StaticScraper:
    scraper = StaticScraper(site.url("/products"), delay=delay, timeout=5, **kwargs)
    scraper.session.trust_env = False  # no proxy between the client and 127.0.0.1
    return scraper


def test_static_does_not_follow_a_redirect(site):
    site.routes["/products"] = lambda path, count: redirect("/blocked")
    site.routes["/blocked"] = listing
    run = _static(site, delay=0).scrape(max_pages=1)
    assert site.paths() == ["/products"]
    assert run.pages[0].errors == [f"HTTP 302 redirect to {site.url('/blocked')} not followed"]
    assert run.status == "failed"


def test_static_retries_and_pages_keep_the_spacing(site):
    def flaky(path: str, count: int) -> Reply:
        if page_number(path) == 1 and count == 1:
            return 503, {"Retry-After": "0"}, b"busy"
        return listing(path, count)

    site.routes["/products"] = flaky
    run = _static(site, delay=0.3).scrape(max_pages=2)
    assert site.paths() == ["/products", "/products", "/products?page=2"]
    assert run.status == "complete" and len(run.products) == 2
    assert min(site.gaps()) >= 0.3 - JITTER


def test_a_cooldown_longer_than_the_delay_is_kept(site):
    def throttled(path: str, count: int) -> Reply:
        return (429, {"Retry-After": "0.5"}, b"slow down") if count == 1 else listing(path, count)

    site.routes["/products"] = throttled
    _static(site, delay=0.1).scrape(max_pages=1)
    assert len(site.arrivals) == 2
    assert site.gaps()[0] >= 0.5 - JITTER


def test_the_delay_also_counts_from_when_a_response_finished(site):
    import time

    def slow(path: str, count: int) -> Reply:
        time.sleep(0.25)  # the server takes a while to answer
        return listing(path, count)

    site.routes["/products"] = slow
    _static(site, delay=0.3).scrape(max_pages=3)
    assert len(site.arrivals) == 3
    # Each request waits the full delay after the previous response, not after its start.
    assert min(site.gaps()) >= 0.3 + 0.25 - JITTER


def test_auto_mode_spaces_its_probe_and_the_full_collection(site, monkeypatch):
    site.routes["/products"] = listing
    original = StaticScraper._create_session

    def no_proxy(self: StaticScraper) -> Any:
        session = original(self)
        session.trust_env = False
        return session

    monkeypatch.setattr(StaticScraper, "_create_session", no_proxy)
    run = AutoScraper(site.url("/products"), delay=0.3, timeout=5).scrape(max_pages=2)
    assert run.status == "complete"
    # The probe reads page 1, then the full collection starts again from page 1.
    assert site.paths() == ["/products", "/products", "/products?page=2"]
    assert min(site.gaps()) >= 0.3 - JITTER


def test_robots_crawl_delay_spaces_the_requests_the_cli_makes(site, monkeypatch, tmp_path):
    import time

    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    robots_at: List[float] = []

    def robots(url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
        robots_at.append(time.monotonic())
        return 200, "User-agent: *\nCrawl-delay: 0.3\nDisallow: /private"

    monkeypatch.setattr("scrapingstore.transport.rate_limit._fetch_robots_txt", robots)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    def flaky(path: str, count: int) -> Reply:
        if page_number(path) == 1 and count == 1:
            return 503, {"Retry-After": "0"}, b"busy"
        return listing(path, count)

    site.routes["/products"] = flaky
    result = CliRunner().invoke(
        app,
        [
            "scrape",
            "--url",
            site.url("/products"),
            "--type",
            "static",
            "--pages",
            "2",
            "--delay",
            "0",
            "--no-dashboard",
            "--no-export",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "robots.txt asks for 0.3s between requests" in result.output
    assert site.paths() == ["/products", "/products", "/products?page=2"]
    assert site.arrivals[0].at - robots_at[0] >= 0.3 - JITTER
    assert min(site.gaps()) >= 0.3 - JITTER


class FakeClock:
    def __init__(self, oversleep: float) -> None:
        self.now = 0.0
        self.oversleep = oversleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds + self.oversleep


def test_the_pacer_counts_from_the_real_start_and_respects_the_deadline(monkeypatch):
    clock = FakeClock(oversleep=0.2)
    monkeypatch.setattr("scrapingstore.transport.rate_limit.time", clock)
    pacer = RequestPacer(0.5)
    assert pacer.wait_sync() and clock.now == 0.0
    assert pacer.wait_sync() and clock.now == pytest.approx(0.7)  # woke late
    assert pacer.next_start == pytest.approx(1.2)  # spacing counts from 0.7, not 0.5
    pacer.cool_down(2.0)
    assert pacer.next_start == pytest.approx(2.7)
    assert pacer.wait_sync(deadline=2.8) is False  # 2.7 + 0.2 oversleep passes 2.8
    assert pacer.wait_sync(deadline=2.0) is False  # already past the deadline


def test_retry_after_holds_back_the_next_page_when_there_is_no_retry(site):
    """Third review: on the last attempt the server's Retry-After was dropped, and the next
    page followed 0.16 s later."""

    def respond(path: str, count: int) -> Reply:
        if page_number(path) == 1:
            return 429, {"Retry-After": "1"}, b"slow down"
        return listing(path, count)

    site.routes["/products"] = respond
    run = _static(site, delay=0, max_attempts=1).scrape(max_pages=2)
    assert [p.http_status for p in run.pages] == [429, 200]
    assert site.paths() == ["/products", "/products?page=2"]
    assert site.gaps()[0] >= 1.0
