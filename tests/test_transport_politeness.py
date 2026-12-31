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
from tests.loopback import (
    DRIP,
    DRIP_HEADERS,
    SHORT,
    LoopbackSite,
    Reply,
    html,
    page_number,
    redirect,
    serve,
)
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
    # The probe is page 1 of the run: the collection carries on from page 2.
    assert site.paths() == ["/products", "/products?page=2"]
    assert [p.number for p in run.pages] == [1, 2] and len(run.products) == 2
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
    pacer.finished()  # every claimed request ends with finished()
    assert pacer.wait_sync() and clock.now == pytest.approx(0.7)  # woke late
    assert pacer.next_start == pytest.approx(1.2)  # spacing counts from 0.7, not 0.5
    pacer.finished()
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


# The real robots.txt fetch (conftest answers 404 without the network for other tests).
from scrapingstore.transport import rate_limit as _rate_limit  # noqa: E402

REAL_ROBOTS_FETCH = _rate_limit._fetch_robots_txt


@pytest.fixture
def real_robots(monkeypatch):
    monkeypatch.setattr(_rate_limit, "_fetch_robots_txt", REAL_ROBOTS_FETCH)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


def _cli_scrape(site: LoopbackSite, tmp_path, monkeypatch, *args: str) -> Any:
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    return CliRunner().invoke(
        app,
        ["scrape", "--url", site.url("/products"), "--type", "static", *args]
        + ["--no-dashboard", "--no-export"],
    )


def test_a_robots_redirect_is_followed_one_spaced_hop_at_a_time(site, real_robots):
    """Fourth review: requests followed a robots.txt redirect at once, unspaced."""
    import time

    site.routes["/robots.txt"] = lambda path, count: redirect("/rules.txt")
    site.routes["/rules.txt"] = lambda path, count: (200, {}, b"User-agent: *\nDisallow: /p")
    pacer = RequestPacer(0.3)
    policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
    policy.pace(site.url("/products"), pacer)
    decision = policy.check(site.url("/p/1"))
    assert not decision.allowed
    assert decision.note == f"robots.txt parsed (redirected to {site.url('/rules.txt')})"
    assert site.paths() == ["/robots.txt", "/rules.txt"]
    assert site.gaps()[0] >= 0.3
    # The next request to the site keeps the spacing after the last hop.
    answered = time.monotonic()
    assert pacer.wait_sync()
    assert time.monotonic() - answered >= 0.3 - JITTER


def test_a_byte_order_mark_does_not_hide_robots_rules(site, real_robots, tmp_path, monkeypatch):
    """Fourth review: with a UTF-8 BOM before "User-agent: *" the listing was fetched."""
    site.routes["/robots.txt"] = lambda path, count: (
        200,
        {},
        b"\xef\xbb\xbfUser-agent: *\nDisallow: /products",
    )
    site.routes["/products"] = listing
    result = _cli_scrape(site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0")
    assert result.exit_code == 1, result.output
    assert site.paths() == ["/robots.txt"]


def test_a_robots_429_stops_the_collection(site, real_robots, tmp_path, monkeypatch):
    """Fourth review: a 429 for robots.txt counted as "no rules" and the listing followed."""
    site.routes["/robots.txt"] = lambda path, count: (429, {"Retry-After": "5"}, b"")
    site.routes["/products"] = listing
    result = _cli_scrape(site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0")
    assert result.exit_code == 1, result.output
    assert "robots.txt HTTP 429; treated as disallow all" in " ".join(result.output.split())
    assert site.paths() == ["/robots.txt"]


def test_page_1_waits_the_crawl_delay_after_a_slow_robots_response(
    site, real_robots, tmp_path, monkeypatch
):
    """Fourth review: the gap was counted from the robots.txt request's start, so a 0.65 s
    response left page 1 only 0.017 s after it."""
    import time

    def slow_robots(path: str, count: int) -> Reply:
        time.sleep(0.65)
        return 200, {}, b"User-agent: *\nCrawl-delay: 0.5\nDisallow: /private"

    site.routes["/robots.txt"] = slow_robots
    site.routes["/products"] = listing
    result = _cli_scrape(site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0")
    assert result.exit_code == 0, result.output
    assert site.paths() == ["/robots.txt", "/products"]
    assert site.gaps()[0] >= 0.65 + 0.5 - JITTER


def test_detail_pages_keep_the_cooldown_of_the_last_listing_page(site, tmp_path, monkeypatch):
    """Fourth review: page 2's final 429 asked for 5 s; the first detail page followed in 0.017 s."""
    site.routes["/products"] = lambda path, count: (
        (429, {"Retry-After": "1"}, b"slow down")
        if page_number(path) == 2
        else html(f"<body>{card_html(identity='1')}</body>")
    )
    site.routes["/products/1"] = lambda path, count: html(
        '<meta property="og:availability" content="InStock"><div class="product-info-wrapper">'
        '<h2 class="title">A product</h2><p class="availability">In Stock</p></div>'
    )
    monkeypatch.setenv("MAX_RETRIES", "0")
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "2", "--delay", "0", "--stock-from-details"
    )
    assert site.paths() == ["/products", "/products?page=2", "/products/1"], result.output
    assert site.gaps()[1] >= 1.0


def test_repeated_scrape_needs_a_body_even_for_an_unchanged_page(site, monkeypatch):
    def etagged(path: str, count: int) -> Reply:
        status, headers, body = listing(path, count)
        return status, {**headers, "ETag": '"p1"'}, body

    site.routes["/products"] = etagged
    scraper = StaticScraper(site.url("/products"), delay=0, timeout=5)
    scraper.session.trust_env = False
    send = scraper.session.send

    def require_body(request, **kwargs):
        assert "If-None-Match" not in request.headers
        return send(request, **kwargs)

    monkeypatch.setattr(scraper.session, "send", require_body)
    for _ in range(2):
        result = scraper.scrape(max_pages=1)
        assert len(result.products) == 1
        assert result.pages[0].http_status == 200 and result.pages[0].bytes_received > 0
    assert site.paths() == ["/products", "/products"]


def test_auto_mode_reuses_its_probe_with_an_etag_server(site, monkeypatch):
    """Fourth review: the repeated page 1 came back 304 Not Modified and was lost."""

    def etagged(path: str, count: int) -> Reply:
        etag = {"ETag": f'"p{page_number(path)}"'}
        if count > 1:  # the client already holds this ETag: Not Modified, no body
            return 304, etag, b""
        status, headers, body = listing(path, count)
        return status, {**headers, **etag}, body

    site.routes["/products"] = etagged
    original = StaticScraper._create_session

    def no_proxy(self: StaticScraper) -> Any:
        session = original(self)
        session.trust_env = False
        return session

    monkeypatch.setattr(StaticScraper, "_create_session", no_proxy)
    run = AutoScraper(site.url("/products"), delay=0, timeout=5).scrape(max_pages=2)
    assert site.paths() == ["/products", "/products?page=2"]
    assert run.status == "complete" and len(run.products) == 2
    assert [p.http_status for p in run.pages] == [200, 200]


def test_auto_mode_keeps_one_deadline_for_the_whole_run(site, monkeypatch):
    """Fourth review: with a 1 s run timeout, auto mode started page 2 at 1.35 s."""
    import time

    def slow(path: str, count: int) -> Reply:
        time.sleep(0.62)
        return listing(path, count)

    site.routes["/products"] = slow
    original = StaticScraper._create_session

    def no_proxy(self: StaticScraper) -> Any:
        session = original(self)
        session.trust_env = False
        return session

    monkeypatch.setattr(StaticScraper, "_create_session", no_proxy)
    started = time.monotonic()
    run = AutoScraper(site.url("/products"), delay=0, timeout=5, run_timeout=1.0).scrape(3)
    assert all(arrival.at < started + 1.0 for arrival in site.arrivals)
    assert run.stop_reason == "deadline"


def test_doctor_probe_obeys_robots_txt(site, real_robots, tmp_path, monkeypatch):
    """GLM review: `doctor --probe` printed the robots.txt decision and fetched page 1 anyway."""
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    monkeypatch.setenv("BASE_URL", site.url("/products"))
    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nDisallow: /")
    site.routes["/products"] = listing
    result = CliRunner().invoke(app, ["doctor", "--probe"])
    assert result.exit_code == 0, result.output
    assert "skipped: robots.txt forbids page 1" in " ".join(result.output.split())
    assert site.paths() == ["/robots.txt"]


def test_doctor_probe_waits_the_crawl_delay_after_robots_txt(
    site, real_robots, tmp_path, monkeypatch
):
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    monkeypatch.setenv("BASE_URL", site.url("/products"))
    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nCrawl-delay: 1.2")
    site.routes["/products"] = listing
    result = CliRunner().invoke(app, ["doctor", "--probe"])
    assert result.exit_code == 0, result.output
    assert site.paths() == ["/robots.txt", "/products"]
    assert site.gaps()[0] >= 1.2


# --- Fifth review: Retry-After on any response, and the deadline over robots.txt ---


@pytest.mark.parametrize(
    "reply",
    [
        (507, {"Retry-After": "1"}, b"insufficient storage"),
        (404, {"Retry-After": "1"}, b"not here"),
        (302, {"Location": "/elsewhere", "Retry-After": "1"}, b""),
    ],
)
def test_a_retry_after_on_any_status_holds_back_the_next_page(site, reply):
    """Fifth review: a 507 with Retry-After: 3 was followed by page 2 0.05 s later, because
    only a 429/5xx that could be retried had its Retry-After read."""

    def respond(path: str, count: int) -> Reply:
        return reply if page_number(path) == 1 else listing(path, count)

    site.routes["/products"] = respond
    run = _static(site, delay=0, max_attempts=2).scrape(max_pages=2)
    assert [p.http_status for p in run.pages] == [reply[0], 200]
    assert site.paths() == ["/products", "/products?page=2"]
    assert site.gaps()[0] >= 1.0


def test_a_robots_redirect_waits_out_its_retry_after(site, real_robots):
    """Fifth review: a robots.txt 302 with Retry-After: 3 was followed 0.05 s later."""
    site.routes["/robots.txt"] = lambda path, count: (
        302,
        {"Location": "/rules.txt", "Retry-After": "1"},
        b"",
    )
    site.routes["/rules.txt"] = lambda path, count: (200, {}, b"User-agent: *\nAllow: /")
    policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
    policy.pace(site.url("/products"), RequestPacer(0.05))
    assert policy.check(site.url("/products")).allowed
    assert site.paths() == ["/robots.txt", "/rules.txt"]
    assert site.gaps()[0] >= 1.0


def test_the_run_timeout_also_bounds_the_robots_txt_request(
    site, real_robots, tmp_path, monkeypatch
):
    """Fifth review: with --run-timeout 1 and --delay 1.1, a robots.txt redirect was followed
    at 1.1 s and page 1 fetched at 2.2 s, and the run exited 0."""
    site.routes["/robots.txt"] = lambda path, count: redirect("/rules.txt")
    site.routes["/rules.txt"] = lambda path, count: (200, {}, b"User-agent: *\nAllow: /")
    site.routes["/products"] = listing
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "1", "--delay", "1.1", "--run-timeout", "1"
    )
    assert result.exit_code == 1, result.output
    assert site.paths() == ["/robots.txt"]
    output = " ".join(result.output.split())
    assert "run deadline exceeded before robots.txt was fetched" in output
    # Review of #26: it said that robots.txt forbids the page, which nothing had said.
    assert "--run-timeout 1 passed before robots.txt could be read" in output
    assert "forbids" not in output


# --- Fifth review: auto mode records the run that was asked for and the one it made ---


def _no_proxy_sessions(monkeypatch) -> None:
    original = StaticScraper._create_session

    def no_proxy(self: StaticScraper) -> Any:
        session = original(self)
        session.trust_env = False
        return session

    monkeypatch.setattr(StaticScraper, "_create_session", no_proxy)


@pytest.mark.parametrize(("pages", "description"), [(10, "first 10 pages"), (None, "all pages")])
def test_auto_mode_keeps_the_requested_scope_when_page_1_ends_the_source(
    site, monkeypatch, pages, description
):
    """Fifth review: with --pages 10 or --all, a source that ends on page 1 was saved with
    the probe's one-page scope."""
    site.routes["/products"] = lambda path, count: html(
        f"<body>{card_html()}<a rel='next' aria-disabled='true'>Next</a></body>"
    )
    _no_proxy_sessions(monkeypatch)
    run = AutoScraper(site.url("/products"), delay=0, timeout=5).scrape(max_pages=pages)
    assert run.stop_reason == "source_end" and run.status == "complete"
    assert run.manifest()["scope"] == {"requested_pages": pages, "description": description}


def test_cancelling_auto_mode_saves_the_pages_it_collected(site, tmp_path, monkeypatch):
    """Fifth review: interrupting page 2 in auto mode saved a different, empty cancelled run
    (0 pages attempted) instead of the run with page 1."""
    import json

    site.routes["/products"] = listing
    _no_proxy_sessions(monkeypatch)
    original_get = StaticScraper._get_page

    def interrupt_page_2(self: StaticScraper, number: int, *args: Any, **kwargs: Any) -> Any:
        if number == 2:
            raise KeyboardInterrupt
        return original_get(self, number, *args, **kwargs)

    monkeypatch.setattr(StaticScraper, "_get_page", interrupt_page_2)
    monkeypatch.setenv("RESPECT_ROBOTS", "0")
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    result = CliRunner().invoke(
        app,
        ["scrape", "--url", site.url("/products"), "--type", "auto", "--pages", "3"]
        + ["--delay", "0", "--no-dashboard", "--no-export"],
    )
    assert result.exit_code != 0
    saved = [json.loads(f.read_text("utf-8")) for f in (tmp_path / "data" / "runs").glob("*.json")]
    assert len(saved) == 1
    assert saved[0]["status"] == "cancelled"
    assert (saved[0]["pages_attempted"], saved[0]["products_accepted"]) == (2, 1)


def test_cancelling_the_auto_probe_keeps_the_requested_scope(site, tmp_path, monkeypatch):
    """Sixth review: interrupting the first page of --type auto --pages 2 saved a run whose
    scope was the probe's "first 1 pages"."""
    import json

    site.routes["/products"] = listing
    _no_proxy_sessions(monkeypatch)

    def interrupt(self: StaticScraper, number: int, *args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(StaticScraper, "_get_page", interrupt)
    monkeypatch.setenv("RESPECT_ROBOTS", "0")
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    result = CliRunner().invoke(
        app,
        ["scrape", "--url", site.url("/products"), "--type", "auto", "--pages", "2"]
        + ["--delay", "0", "--no-dashboard", "--no-export"],
    )
    assert result.exit_code != 0
    saved = [json.loads(f.read_text("utf-8")) for f in (tmp_path / "data" / "runs").glob("*.json")]
    assert [m["status"] for m in saved] == ["cancelled"]
    assert saved[0]["scope"] == {"requested_pages": 2, "description": "first 2 pages"}


# --- Sixth review: the deadline covers the whole response, and a broken body keeps its
# Retry-After ---


def _dripping(reply: Reply, every: float = 0.3) -> Reply:
    status, headers, body = reply
    return status, {**headers, DRIP: str(every)}, body


def test_a_slowly_dripping_listing_body_does_not_outrun_the_run_timeout(
    site, tmp_path, monkeypatch
):
    """Sixth review: a listing sending one byte every 0.4 s was read to the end, 2.6 s into
    a 1 s run, and its product was saved."""
    import time

    site.routes["/products"] = lambda path, count: _dripping(listing(path, count))
    monkeypatch.setenv("RESPECT_ROBOTS", "0")
    started = time.monotonic()
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0", "--run-timeout", "1"
    )
    assert time.monotonic() - started < 1.0 + 0.3 + 0.5, result.output
    assert "0 products saved" in result.output


def test_a_slowly_dripping_robots_txt_does_not_outrun_the_run_timeout(
    site, real_robots, tmp_path, monkeypatch
):
    import time

    site.routes["/robots.txt"] = lambda path, count: _dripping(
        (200, {}, b"User-agent: *\nAllow: /")
    )
    site.routes["/products"] = listing
    started = time.monotonic()
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0", "--run-timeout", "1"
    )
    assert time.monotonic() - started < 1.0 + 0.3 + 0.5
    assert result.exit_code == 1, result.output
    assert site.paths() == ["/robots.txt"]


def test_a_broken_body_keeps_its_retry_after(site):
    """Sixth review: a 200 with Retry-After: 4 whose body was cut short was followed by
    page 2 0.05 s later."""

    def respond(path: str, count: int) -> Reply:
        if page_number(path) == 1:
            status, headers, body = listing(path, count)
            return status, {**headers, "Retry-After": "1", SHORT: "1"}, body
        return listing(path, count)

    site.routes["/products"] = respond
    run = _static(site, delay=0, max_attempts=1).scrape(max_pages=2)
    assert site.paths() == ["/products", "/products?page=2"]
    assert site.gaps()[0] >= 1.0
    assert run.pages[0].errors and not run.pages[0].products


def test_a_broken_detail_body_keeps_its_retry_after(site, tmp_path, monkeypatch):
    detail = (
        '<meta property="og:availability" content="InStock"><div class="product-info-wrapper">'
        '<h2 class="title">A product</h2><p class="availability">In Stock</p></div>'
    )
    site.routes["/products"] = lambda path, count: html(
        f"<body>{card_html(identity='1')}{card_html(identity='2')}</body>"
    )
    site.routes["/products/1"] = lambda path, count: (
        200,
        {"Content-Type": "text/html", "Retry-After": "1", SHORT: "1"},
        detail.encode(),
    )
    site.routes["/products/2"] = lambda path, count: html(detail)
    monkeypatch.setenv("MAX_RETRIES", "0")
    monkeypatch.setenv("RESPECT_ROBOTS", "0")
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0", "--stock-from-details"
    )
    assert site.paths() == ["/products", "/products/1", "/products/2"], result.output
    assert site.gaps()[1] >= 1.0


# --- Sixth review: a robots.txt request waits for the origin it goes to, and for the
# browser's request in flight there ---


def test_a_robots_redirect_to_another_origin_waits_for_that_origin(site, real_robots):
    """Sixth review: B's robots.txt redirected to A, which had just asked for a pause; the
    hop to A went out 0.04 s later, paced by B's clock."""
    import time
    from contextlib import contextmanager

    site.routes["/rules"] = lambda path, count: (200, {}, b"User-agent: *\nAllow: /")
    with contextmanager(serve)(LoopbackSite()) as other:
        other.routes["/robots.txt"] = lambda path, count: redirect(site.url("/rules"))
        policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
        a_pacer, b_pacer = RequestPacer(0.05), RequestPacer(0.05)
        policy.pace(site.url("/products"), a_pacer)
        policy.pace(other.url("/products"), b_pacer)
        a_pacer.cool_down(1.0)
        asked = time.monotonic()
        assert policy.check(other.url("/products")).allowed
        assert other.paths() == ["/robots.txt"] and site.paths() == ["/rules"]
        assert site.arrivals[0].at - asked >= 1.0 - JITTER


def test_a_robots_redirect_to_a_new_origin_gives_it_the_pacer_its_requests_share(site, real_robots):
    import time
    from contextlib import contextmanager

    site.routes["/robots.txt"] = lambda path, count: (
        200,
        {"Retry-After": "1"},
        b"User-agent: *\nAllow: /",
    )
    with contextmanager(serve)(LoopbackSite()) as other:
        other.routes["/robots.txt"] = lambda path, count: redirect(site.url("/robots.txt"))
        policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
        policy.pace(other.url("/products"), RequestPacer(0.05))
        policy.check(other.url("/products"))
        # The browser's first request to the site, which the run had not met, shares the
        # pacer the redirect made: it waits out the Retry-After the site sent.
        shared = policy.adopt_pacer(site.url("/products"), RequestPacer(0.05))
        answered = time.monotonic()
        assert shared.wait_sync()
        assert time.monotonic() - answered >= 1.0 - 2 * JITTER


def test_a_thread_waits_for_the_browser_s_request_in_flight():
    """Sixth review: a robots.txt request (from a worker thread) only waited for the spacing,
    so it could start while the browser's request to the same origin was still in flight."""
    import asyncio
    import time

    pacer = RequestPacer(0.1)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        assert await pacer.acquire_async()

        def thread_request() -> Tuple[bool, float]:
            claimed = pacer.wait_sync()
            return claimed, time.monotonic()

        waiting = loop.run_in_executor(None, thread_request)
        await asyncio.sleep(0.5)  # the browser's response is still arriving
        answered = time.monotonic()
        pacer.release_async()
        claimed, started = await waiting
        assert claimed and started - answered >= 0.1 - JITTER
        await loop.run_in_executor(None, pacer.finished)  # the thread hands the slot back
        assert await asyncio.wait_for(pacer.acquire_async(), 1.0)
        pacer.release_async()
        # A thread that cannot start before the deadline gives up, and the slot is not lost.
        assert await pacer.acquire_async()
        deadline = time.monotonic() + 0.2
        assert await loop.run_in_executor(None, pacer.wait_sync, deadline) is False
        pacer.release_async()
        assert await asyncio.wait_for(pacer.acquire_async(), 1.0)
        pacer.release_async()

    asyncio.run(main())


def test_a_response_whose_body_is_already_in_memory_is_used_as_it_is():
    """A requests.Response built without a connection (as mocks and wrappers build them) has
    no stream to read; reading the body piece by piece failed on it."""
    import requests

    from scrapingstore.transport.bounded import get_within

    class Session:
        def get(self, url: str, **kwargs: Any) -> requests.Response:
            response = requests.Response()
            response.status_code, response._content = 200, b"<rss></rss>"
            return response

    response, body = get_within(Session(), "https://example.test/feed.xml", 5)
    assert (response.status_code, body) == (200, b"<rss></rss>")


# --- Seventh review: the time limit cuts a response off wherever it is, a redirect's body
# is never read, a redirect's Retry-After holds back the next hop, and a request owns the
# pacer until it ends ---


@pytest.mark.parametrize("how", ["headers", "gzip"])
def test_a_slowly_sent_response_is_cut_off_at_the_run_timeout(site, tmp_path, monkeypatch, how):
    """Seventh review: ten header lines, or a gzip body, sent 0.25 s apart ran 2.7 s into a
    1 s run: the time was only checked between reads that never returned."""
    import gzip
    import time

    def respond(path: str, count: int) -> Reply:
        status, headers, body = listing(path, count)
        if how == "headers":
            return status, {**headers, DRIP_HEADERS: "0.25"}, body
        return status, {**headers, "Content-Encoding": "gzip", DRIP: "0.25"}, gzip.compress(body)

    site.routes["/products"] = respond
    monkeypatch.setenv("RESPECT_ROBOTS", "0")
    started = time.monotonic()
    result = _cli_scrape(
        site, tmp_path, monkeypatch, "--pages", "1", "--delay", "0", "--run-timeout", "1"
    )
    assert time.monotonic() - started < 1.0 + 0.3 + 0.5, result.output
    assert "0 products saved" in result.output


def test_a_redirect_s_body_is_not_waited_for_and_its_retry_after_counts(site):
    """Seventh review: a 302 with Retry-After: 5 and a stalled body was retried 2.5 s later;
    requests read the redirect's body before the headers were looked at."""
    import time

    def respond(path: str, count: int) -> Reply:
        if page_number(path) == 1:
            return 302, {"Location": "/elsewhere", "Retry-After": "1.5", DRIP: "0.5"}, b"x" * 20
        return listing(path, count)

    site.routes["/products"] = respond
    started = time.monotonic()
    run = _static(site, delay=0, max_attempts=2).scrape(max_pages=2)
    assert site.paths() == ["/products", "/products?page=2"]  # a redirect is not retried
    assert run.pages[0].errors[0].startswith("HTTP 302 redirect")
    assert site.gaps()[0] >= 1.5 - JITTER
    assert site.gaps()[0] < 1.5 + 1.0  # the body (10 s of drip) was not read
    assert time.monotonic() - started < 4


def test_a_robots_redirect_s_retry_after_holds_back_the_hop_to_another_origin(site, real_robots):
    """Seventh review: A's robots.txt redirected to B with Retry-After: 4; B was asked 2 ms
    later, and inside a 2 s run that should not have asked it at all."""
    import time
    from contextlib import contextmanager

    with contextmanager(serve)(LoopbackSite()) as other:
        other.routes["/rules"] = lambda path, count: (200, {}, b"User-agent: *\nAllow: /")
        site.routes["/robots.txt"] = lambda path, count: (
            302,
            {"Location": other.url("/rules"), "Retry-After": "1"},
            b"",
        )
        policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
        policy.pace(site.url("/products"), RequestPacer(0.05))
        assert policy.check(site.url("/products")).allowed
        assert other.arrivals[0].at - site.arrivals[0].at >= 1.0 - JITTER

        short = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
        short.pace(site.url("/products"), RequestPacer(0.05), deadline=time.monotonic() + 0.5)
        decision = short.check(site.url("/products"))
        assert not decision.allowed and "run deadline exceeded" in decision.note
        assert len(other.arrivals) == 1  # the hop that would pass the deadline was not made


@pytest.mark.parametrize(
    ("written", "origin"),
    [
        ("http://127.0.0.1:080/x", "http://127.0.0.1"),
        ("http://127.0.0.1:80/x", "http://127.0.0.1"),
        ("HTTPS://Example.TEST:443/x", "https://example.test"),
        ("https://user@example.test:0443/x", "https://example.test"),
        ("http://127.0.0.1:054191/x", "http://127.0.0.1:54191"),
        ("http://[::1]:8080/x", "http://[::1]:8080"),
    ],
)
def test_an_origin_is_one_however_its_port_is_written(written, origin):
    assert _rate_limit.RobotsPolicy._origin(written) == origin


@pytest.mark.parametrize(
    "written",
    [
        "127.0.0.1:0",  # the port with a leading zero
        "%3127.0.0.1:",  # the host percent-encoded: requests decodes it as it sends
    ],
)
def test_a_robots_redirect_to_the_same_server_written_differently_is_paced(
    site, real_robots, written
):
    """Eighth review: robots.txt redirected to /rules on the same port written with a
    leading zero; with --delay 1.5 the two requests arrived 1 ms apart. Ninth review: so did
    a redirect to the same host written as %3127.0.0.1."""
    site.routes["/robots.txt"] = lambda path, count: (
        302,
        {"Location": site.url("/rules").replace("127.0.0.1:", written)},
        b"",
    )
    site.routes["/rules"] = lambda path, count: (200, {}, b"User-agent: *\nAllow: /")
    policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
    policy.pace(site.url("/products"), RequestPacer(0.5))
    assert policy.check(site.url("/products")).allowed
    assert [a.path for a in site.arrivals] == ["/robots.txt", "/rules"]
    assert site.arrivals[1].at - site.arrivals[0].at >= 0.5 - JITTER


@pytest.mark.parametrize("location", ["http://[bad", "http://127.0.0.1:99999/rules"])
def test_a_robots_redirect_to_a_malformed_url_is_refused_not_a_crash(site, real_robots, location):
    """Eighth review: a robots.txt redirect to http://[bad crashed the CLI with an uncaught
    ValueError ("Invalid IPv6 URL") and no output."""
    site.routes["/robots.txt"] = lambda path, count: (302, {"Location": location}, b"")
    policy = _rate_limit.RobotsPolicy("ScrapingStore/test", timeout=5)
    decision = policy.check(site.url("/products"))
    assert not decision.allowed and "robots.txt unreachable" in decision.note
    assert [a.path for a in site.arrivals] == ["/robots.txt"]


def test_a_request_owns_the_pacer_until_it_ends():
    """Seventh review: before the browser's loop had used a pacer, a robots.txt redirect's
    request to a new origin was still in flight when that origin's robots.txt and a script
    started; only the starts were spaced."""
    import asyncio
    import threading
    import time

    pacer = RequestPacer(0)
    assert pacer.wait_sync()  # a request in flight, claimed from this thread
    spans: List[Tuple[float, float]] = []  # (start, end) of each later request

    def thread_request() -> None:
        assert pacer.wait_sync()
        start = time.monotonic()
        time.sleep(0.05)
        spans.append((start, time.monotonic()))
        pacer.finished()

    other = threading.Thread(target=thread_request)
    other.start()

    async def loop_request() -> None:
        assert await pacer.acquire_async()
        start = time.monotonic()
        await asyncio.sleep(0.05)
        spans.append((start, time.monotonic()))
        pacer.release_async()

    async def main() -> float:
        task = asyncio.ensure_future(loop_request())
        await asyncio.sleep(0.3)
        assert not task.done() and not spans  # neither starts while the request is out
        ended = time.monotonic()
        pacer.finished()
        await asyncio.wait_for(task, 2)
        return ended

    ended = asyncio.run(main())
    other.join(2)
    # Either may go next (on Linux the woken thread usually wins, on Windows the loop),
    # but only once the first request has ended, and never both at once.
    assert len(spans) == 2
    first, second = sorted(spans)
    assert first[0] >= ended and second[0] >= first[1]


# --- Issue #15: any 5xx slows the run down, not only those that are retried ---


@pytest.mark.parametrize("status", [429, 500, 504, 505, 507, 520, 599])
def test_a_429_and_every_5xx_need_a_backoff(status):
    assert _rate_limit.needs_backoff(status)


@pytest.mark.parametrize("status", [200, 304, 404, 410, 499, 600, 999])
def test_other_statuses_need_no_backoff(status):
    assert not _rate_limit.needs_backoff(status)


# No Retry-After that can be used, or a body that breaks off or is cut off after the headers.
NO_USABLE_PAUSE = pytest.mark.parametrize(
    "headers",
    [{}, {"Retry-After": "soon"}, {"Retry-After": "-1"}, {SHORT: "8"}, {DRIP: "0.2"}],
    ids=["none", "unreadable", "negative", "broken body", "slow body"],
)


@NO_USABLE_PAUSE
def test_a_5xx_that_is_not_retried_still_holds_back_the_next_page(site, monkeypatch, headers):
    """A 507 was followed by the next page after `delay` alone, with no backoff."""
    monkeypatch.setenv("RETRY_BACKOFF", "0.6")

    def respond(path: str, count: int) -> Reply:
        return (507, headers, b"full") if page_number(path) == 1 else listing(path, count)

    site.routes["/products"] = respond
    scraper = _static(site, delay=0, max_attempts=3)
    scraper.timeout = 0.5
    run = scraper.scrape(max_pages=2)
    assert [p.attempts for p in run.pages] == [1, 1] and run.pages[1].http_status == 200
    assert site.paths() == ["/products", "/products?page=2"]  # 507 is not requested again
    assert site.gaps()[0] >= 0.6 - JITTER


def _detail_fetcher(site: LoopbackSite, **kwargs: Any) -> Any:
    import requests

    from scrapingstore.transport.details import HttpDetailFetcher

    session = requests.Session()
    session.trust_env = False
    return HttpDetailFetcher(session, **{"timeout": 5, **kwargs})


@NO_USABLE_PAUSE
def test_a_detail_page_5xx_that_is_not_retried_holds_back_the_next_product(
    site, monkeypatch, headers
):
    monkeypatch.setenv("RETRY_BACKOFF", "0.6")
    site.routes["/products/1"] = lambda path, count: (507, headers, b"full")
    site.routes["/products/2"] = lambda path, count: html("<h2>Two</h2>")
    fetch = _detail_fetcher(site, delay=0, timeout=0.5)
    assert fetch(site.url("/products/1")).errors
    assert fetch(site.url("/products/2")).http_status == 200
    assert site.paths() == ["/products/1", "/products/2"]
    assert site.gaps()[0] >= 0.6 - JITTER


# --- Issue #14: a scraper given robots.txt rules keeps their pace without the CLI's help ---


def _robots(**kwargs: Any) -> Any:
    return _rate_limit.RobotsPolicy("ScrapingStore/test", **kwargs)


@pytest.mark.parametrize("scraper_class", [StaticScraper, AutoScraper])
def test_a_scraper_used_directly_keeps_the_crawl_delay(
    site, real_robots, monkeypatch, scraper_class
):
    """With Crawl-delay: 0.3 the requests arrived 0.001, 0.027 and 0.026 s apart."""
    _no_proxy_sessions(monkeypatch)
    site.routes["/robots.txt"] = lambda path, count: (
        200,
        {},
        b"User-agent: *\nCrawl-delay: 0.3\nDisallow: /private",
    )
    site.routes["/products"] = listing
    scraper = scraper_class(site.url("/products"), delay=0.025, timeout=5, robots=_robots())
    run = scraper.scrape(max_pages=3)
    assert run.status == "complete"
    assert site.paths() == ["/robots.txt", "/products", "/products?page=2", "/products?page=3"]
    assert min(site.gaps()) >= 0.3 - JITTER
    assert run.manifest()["configuration"]["delay"] == 0.3  # the delay the run really used


def test_a_shorter_crawl_delay_does_not_shorten_the_delay(site, real_robots):
    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nCrawl-delay: 0")
    site.routes["/products"] = listing
    run = _static(site, delay=0.3, robots=_robots()).scrape(max_pages=2)
    assert min(site.gaps()) >= 0.3 - JITTER and len(site.arrivals) == 3
    assert run.configuration["delay"] == 0.3


def test_a_scraper_used_directly_waits_out_a_retry_after_on_robots_txt(site, real_robots):
    site.routes["/robots.txt"] = lambda path, count: (404, {"Retry-After": "1"}, b"")
    site.routes["/products"] = listing
    _static(site, delay=0, robots=_robots()).scrape(max_pages=1)
    assert site.paths() == ["/robots.txt", "/products"]
    assert site.gaps()[0] >= 1.0


def test_a_direct_run_s_time_limit_bounds_robots_txt_and_is_not_held_against_the_site(
    site, real_robots
):
    """The limit ends the run as "deadline", not as a site that forbids crawling, and a later
    run with the same policy reads robots.txt again instead of keeping that answer."""
    import time

    site.routes["/robots.txt"] = lambda path, count: (
        200,
        {DRIP: "0.2"} if count == 1 else {},
        b"User-agent: *\nDisallow: /private",
    )
    site.routes["/products"] = listing
    policy = _robots()
    started = time.monotonic()
    first = _static(site, delay=0, robots=policy, run_timeout=0.5).scrape(max_pages=1)
    assert time.monotonic() - started < 2
    assert first.stop_reason == "deadline" and site.paths() == ["/robots.txt"]
    assert "run deadline exceeded while robots.txt was fetched" in first.errors[0]

    second = _static(site, delay=0, robots=policy).scrape(max_pages=1)
    assert second.status == "complete"
    assert site.paths() == ["/robots.txt", "/robots.txt", "/products"]


@pytest.mark.parametrize("headers", [{SHORT: "8"}, {DRIP: "0.2"}], ids=["broken", "slow"])
def test_a_robots_txt_whose_body_never_arrives_is_still_unreadable(site, real_robots, headers):
    """Only a 429 or 5xx counts without its body: half of a 200's rules are no rules."""
    site.routes["/robots.txt"] = lambda path, count: (200, headers, b"User-agent: *")
    decision = _robots(timeout=0.5).check(site.url("/products"))
    assert not decision.allowed and "robots.txt unreachable" in decision.note


@pytest.mark.parametrize("scraper_class", [StaticScraper, AutoScraper])
def test_a_wait_longer_than_the_time_left_is_a_deadline_not_a_refusal(
    site, real_robots, monkeypatch, scraper_class
):
    """Review of #26: robots.txt's redirect asked for 4 s with 2 s left, and the run ended as
    "robots_disallowed", though the site had forbidden nothing."""
    _no_proxy_sessions(monkeypatch)
    site.routes["/robots.txt"] = lambda path, count: (
        302,
        {"Location": "/rules.txt", "Retry-After": "4"},
        b"",
    )
    run = scraper_class(site.url("/products"), delay=0, robots=_robots(), run_timeout=2).scrape(1)
    assert run.stop_reason == "deadline" and run.errors
    assert site.paths() == ["/robots.txt"]


def test_one_run_s_time_limit_does_not_outlive_it_at_a_redirect_s_target(site, real_robots):
    """Review of #26: the first run was cut off while robots.txt, redirected to another
    origin, arrived from there. That origin kept the expired limit, so the next run with the
    same policy failed at once."""
    for other in serve(LoopbackSite()):
        rules_at = redirect(other.url("/rules.txt"))
        site.routes["/robots.txt"] = lambda path, count, rules_at=rules_at: rules_at
        site.routes["/products"] = listing
        other.routes["/rules.txt"] = lambda path, count: (
            200,
            {DRIP: "0.1"} if count == 1 else {},
            b"User-agent: *\nDisallow: /private",
        )
        policy = _robots()
        cut_off = _static(site, delay=0, robots=policy, run_timeout=0.4).scrape(max_pages=1)
        assert cut_off.stop_reason == "deadline"
        assert _static(site, delay=0, robots=policy).scrape(max_pages=1).status == "complete"
        assert other.paths() == ["/rules.txt", "/rules.txt"]


def test_a_finished_run_s_time_limit_does_not_bound_a_later_check(site, real_robots):
    import time

    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nDisallow: /p")
    policy = _robots()
    late = policy.check_paced(site.url("/q"), RequestPacer(0), deadline=time.monotonic() - 1)
    assert not late.allowed and late.out_of_time and site.paths() == []
    assert policy.check(site.url("/q")).allowed and not policy.check(site.url("/p")).allowed
    assert site.paths() == ["/robots.txt"]


@NO_USABLE_PAUSE
def test_a_robots_redirect_s_5xx_holds_back_the_origin_it_went_to(
    site, real_robots, monkeypatch, headers
):
    """Review of #26: another origin's robots.txt led to the site, which answered 507; the next
    listing page followed after `delay` alone."""
    import time

    monkeypatch.setenv("RETRY_BACKOFF", "0.6")
    for other in serve(LoopbackSite()):
        other.routes["/robots.txt"] = lambda path, count: redirect(site.url("/rules.txt"))
        site.routes["/rules.txt"] = lambda path, count: (507, headers, b"full")
        policy, pacer = _robots(timeout=0.5), RequestPacer(0)
        policy.pace(site.url("/products"), pacer)
        decision = policy.check_paced(other.url("/a.js"), RequestPacer(0))
        assert not decision.allowed and "robots.txt HTTP 507" in decision.note
        answered = site.arrivals[0].at
        assert pacer.wait_sync() and time.monotonic() - answered >= 0.6 - JITTER


def test_a_detail_page_out_of_time_for_robots_txt_failed_and_was_not_forbidden(
    site, real_robots, monkeypatch
):
    """Review of #26: with 0.2 s left and a 0.3 s delay, robots.txt was never read, yet the
    product's page counted as forbidden and the run as complete."""
    import time

    from scrapingstore.sources.oxylabs import OxylabsAdapter
    from scrapingstore.sources.results import ScrapeRunResult
    from scrapingstore.transport.details import collect_detail_stock

    url = site.url("/products")
    run = ScrapeRunResult(url, 1, "static")
    run.pages.append(OxylabsAdapter().parse_page(listing("/products", 1)[2], url, 1))
    run.finish("page_limit")
    deadline = time.monotonic() + 0.2
    collect_detail_stock(run, OxylabsAdapter(), delay=0.3, deadline=deadline, robots=_robots())
    assert run.status == "partial" and site.paths() == []
    assert [(d.status, d.errors) for d in run.detail_pages] == [
        ("failed", ["run deadline exceeded"])
    ]


def test_a_page_robots_txt_forbids_is_still_reported_as_such(site, real_robots):
    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nDisallow: /p")
    run = _static(site, delay=0, robots=_robots()).scrape(max_pages=1)
    assert run.stop_reason == "robots_disallowed" and site.paths() == ["/robots.txt"]


def test_detail_pages_fetched_directly_keep_the_crawl_delay(site, real_robots):
    site.routes["/robots.txt"] = lambda path, count: (200, {}, b"User-agent: *\nCrawl-delay: 0.3")
    for path in ("/products/1", "/products/2"):
        site.routes[path] = lambda path, count: html("<h2>One</h2>")
    fetch = _detail_fetcher(site, delay=0, robots=_robots())
    assert [fetch(site.url(f"/products/{n}")).http_status for n in (1, 2)] == [200, 200]
    assert site.paths() == ["/robots.txt", "/products/1", "/products/2"]
    assert min(site.gaps()) >= 0.3 - JITTER
