"""robots.txt is obeyed before every request a collection makes (RFC 9309)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from scrapingstore.cli.app import app
from scrapingstore.sources.itch import DEFAULT_FEED_URL
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import ScrapeRunResult
from scrapingstore.transport.details import collect_detail_stock
from scrapingstore.transport.http import StaticScraper
from scrapingstore.transport.rate_limit import RobotsPolicy, RobotsRules, as_sent

UA = "ScrapingStore/3.1 (+https://github.com/tzii/ScrapingStore)"


def rules(text: str) -> RobotsRules:
    return RobotsRules.parse(text, UA)


@pytest.mark.parametrize(
    ("robots", "path", "allowed"),
    [
        ("User-agent: *\nDisallow: /", "/products", False),
        ("User-agent: *\nDisallow:", "/products", True),
        ("User-agent: *\nDisallow: /search", "/search?q=x", False),
        ("User-agent: *\nDisallow: /search", "/games/top-sellers.xml", True),
        # The longest match decides; Allow wins a tie.
        ("User-agent: *\nDisallow: /games/\nAllow: /games/top", "/games/top-sellers.xml", True),
        ("User-agent: *\nAllow: /games/\nDisallow: /games/top", "/games/top-sellers.xml", False),
        ("User-agent: *\nDisallow: /a\nAllow: /a", "/a", True),
        # Wildcards and end anchors, which urllib.robotparser ignores.
        ("User-agent: *\nDisallow: /*?page=", "/products?page=2", False),
        ("User-agent: *\nDisallow: /*?page=", "/products", True),
        ("User-agent: *\nDisallow: /*.xml$", "/games/top-sellers.xml", False),
        ("User-agent: *\nDisallow: /*.xml$", "/games/top-sellers.xml?page=2", True),
        # Percent-encoding is normalized on both sides.
        ("User-agent: *\nDisallow: /a~b", "/a%7Eb", False),
        # robots.txt itself is always allowed.
        ("User-agent: *\nDisallow: /", "/robots.txt", True),
        # A group for this crawler's product token replaces the * group.
        ("User-agent: *\nDisallow: /\n\nUser-agent: scrapingstore\nAllow: /", "/x", True),
        ("User-agent: *\nAllow: /\n\nUser-agent: ScrapingStore\nDisallow: /x", "/x", False),
        # Groups for the same agent are merged; other agents' groups are ignored.
        (
            "User-agent: ScrapingStore\nDisallow: /a\nUser-agent: other\nDisallow: /b\n"
            "User-agent: ScrapingStore\nDisallow: /c",
            "/c",
            False,
        ),
        ("User-agent: other\nDisallow: /", "/x", True),
        # Comments and unknown lines are ignored.
        ("# hi\nHost: x\nUser-agent: * # all\nDisallow: /p # private", "/p/1", False),
        # Second review: an encoded "*" or "$" is a literal, never a wildcard or an anchor.
        ("User-agent: *\nDisallow: /item/\nAllow: /item/%2A$", "/item/hidden", False),
        ("User-agent: *\nDisallow: /item/\nAllow: /item/%2A$", "/item/*", True),
        ("User-agent: *\nDisallow: /item/\nAllow: /item/%2A$", "/item/%2A", True),
        ("User-agent: *\nDisallow: /a%24b", "/a$b", False),
        ("User-agent: *\nDisallow: /a%24b", "/a", True),
        # Specificity is measured on the canonical form, not on how the pattern is spelled.
        ("User-agent: *\nAllow: /%70%72%69%76\nDisallow: /private", "/private", False),
        ("User-agent: *\nAllow: /%70%72%69%76", "/priv", True),
        ("User-agent: *\nDisallow: /%70%72%69%76", "/private", False),
        # Encoded reserved characters stay distinct from their unencoded form.
        ("User-agent: *\nDisallow: /a%2Fb", "/a/b", True),
        ("User-agent: *\nDisallow: /a%2fb", "/a%2Fb", False),
        # Sixth review: "[" and "]" may not appear unencoded in a path or query, so written
        # or encoded they are the same (requests sends %5B, Chromium sends "[").
        ("User-agent: *\nDisallow: /assets/[x]$", "/assets/[x]", False),
        ("User-agent: *\nDisallow: /assets/[x]$", "/assets/%5Bx%5D", False),
        ("User-agent: *\nDisallow: /a?ids%5B%5D=1$", "/a?ids[]=1", False),
        ("User-agent: *\nDisallow: /a?ids[0]=1$", "/a?ids%5b0%5d=1", False),
        # Non-ASCII is compared as UTF-8 percent-encoding on both sides.
        ("User-agent: *\nDisallow: /caf\u00e9", "/caf%C3%A9", False),
        # Third review: dot segments are resolved first, as the request will resolve them.
        ("User-agent: *\nDisallow: /blocked", "/sub/../blocked", False),
        ("User-agent: *\nDisallow: /blocked", "/./blocked/../blocked/x", False),
        # Fourth review: a literal /sub/../x (sent for /sub/%2e%2e/x) must pass as written too.
        ("User-agent: *\nDisallow: /sub/", "/sub/../open", False),
        # Repeated slashes are merged by many servers (nginx, Python's http.server).
        ("User-agent: *\nDisallow: /blocked$", "//blocked", False),
        ("User-agent: *\nDisallow: /a/b", "/a//b", False),
        ("User-agent: *\nDisallow: /a/b", "/a/c//b", True),
        # Crawl-delay does not end the list of user agents a group applies to.
        ("User-agent: other\nCrawl-delay: 5\nUser-agent: ScrapingStore\nDisallow: /x", "/x", False),
        (
            "User-agent: ScrapingStore\nCrawl-delay: 5\nUser-agent: other\nDisallow: /x\n"
            "User-agent: *\nAllow: /",
            "/x",
            False,
        ),
    ],
)
def test_rules(robots, path, allowed):
    assert rules(robots).allows("https://example.test" + path) is allowed


def test_crawl_delay_is_read_from_the_matching_group():
    assert rules("User-agent: *\nCrawl-delay: 4\nDisallow:").crawl_delay == 4.0
    assert rules("User-agent: other\nCrawl-delay: 9").crawl_delay is None
    shared = "User-agent: ScrapingStore\nCrawl-delay: 5\nUser-agent: other\nDisallow: /x"
    assert rules(shared).crawl_delay == 5.0
    assert rules("User-agent: *\nCrawl-delay: -3\nCrawl-delay: nan").crawl_delay is None


def test_concurrent_checks_fetch_robots_once():
    import threading
    import time as _time

    class SlowFetch(Fetches):
        def __call__(self, url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
            _time.sleep(0.05)
            return super().__call__(url, user_agent, timeout)

    fetch = SlowFetch((200, "User-agent: *\nDisallow: /private"))
    policy = RobotsPolicy(UA, fetch=fetch)
    threads = [
        threading.Thread(target=policy.check, args=("https://example.test/a",)) for _ in range(5)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert fetch.urls == ["https://example.test/robots.txt"]


class Fetches:
    def __init__(self, answer: Tuple[Optional[int], str]):
        self.answer = answer
        self.urls: List[str] = []

    def __call__(self, url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
        self.urls.append(url)
        return self.answer


@pytest.mark.parametrize(
    ("answer", "allowed"),
    [
        ((200, "User-agent: *\nDisallow: /private"), True),
        ((404, ""), True),
        ((403, ""), True),  # RFC 9309 2.3.1.3: 4xx means no rules
        ((503, ""), False),  # 2.3.1.4: 5xx means do not crawl
        ((429, ""), False),  # fourth review: "slow down" is not "no rules"
        ((None, "ConnectionError: refused"), False),
        ((302, ""), False),  # a redirect with no Location leads nowhere
    ],
)
def test_policy_follows_rfc_9309_for_http_status(answer, allowed):
    policy = RobotsPolicy(UA, fetch=Fetches(answer))
    assert policy.check("https://example.test/products").allowed is allowed


def test_robots_redirects_are_followed_up_to_five_hops():
    hops = Fetches((302, "/again"))
    decision = RobotsPolicy(UA, fetch=hops).check("https://example.test/products")
    assert not decision.allowed and "more than 5 redirects" in decision.note
    assert len(hops.urls) == 6

    class MovedOnce(Fetches):
        def __call__(self, url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
            self.urls.append(url)
            if url.endswith("/robots.txt"):
                return 301, "https://cdn.example.test/rules.txt"
            return 200, "User-agent: *\nDisallow: /products"

    moved = MovedOnce((0, ""))
    decision = RobotsPolicy(UA, fetch=moved).check("https://example.test/products")
    assert moved.urls == ["https://example.test/robots.txt", "https://cdn.example.test/rules.txt"]
    assert not decision.allowed
    assert decision.note == "robots.txt parsed (redirected to https://cdn.example.test/rules.txt)"


def test_a_byte_order_mark_does_not_hide_the_first_group():
    """Fourth review: "\ufeffUser-agent: *" was not read as a user-agent line."""
    assert not rules("\ufeffUser-agent: *\nDisallow: /products").allows("https://x.test/products")


def test_policy_fetches_robots_once_per_origin():
    fetch = Fetches((200, "User-agent: *\nDisallow: /private"))
    policy = RobotsPolicy(UA, fetch=fetch)
    assert policy.check("https://example.test/a").allowed
    assert not policy.check("https://example.test/private/x").allowed
    assert policy.check("https://other.test/private/x").allowed is False
    assert fetch.urls == ["https://example.test/robots.txt", "https://other.test/robots.txt"]


def _serve_robots(monkeypatch, text: str, status: int = 200) -> None:
    monkeypatch.setattr(
        "scrapingstore.transport.rate_limit._fetch_robots_txt",
        lambda url, user_agent, timeout: (status, text),
    )


def test_scrape_refuses_a_forbidden_source_and_saves_nothing(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    _serve_robots(monkeypatch, "User-agent: *\nDisallow: /products")
    with patch("scrapingstore.cli.app.StaticScraper") as scraper:
        result = CliRunner().invoke(app, ["scrape", "--type", "static", "--no-dashboard"])
    assert result.exit_code == 1
    assert "robots.txt forbids https://sandbox.oxylabs.io/products" in result.output
    assert "Nothing was collected" in result.output
    scraper.assert_not_called()
    assert not (tmp_path / "data" / "runs").exists()


def test_scrape_raises_the_delay_to_the_crawl_delay(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    _serve_robots(monkeypatch, "User-agent: *\nCrawl-delay: 3")
    with patch("scrapingstore.cli.app.StaticScraper") as scraper:
        scraper.return_value.scrape.side_effect = RuntimeError("stop here")
        CliRunner().invoke(
            app, ["scrape", "--type", "static", "--delay", "1.5", "--no-dashboard", "--no-export"]
        )
    assert scraper.call_args.kwargs["delay"] == 3.0
    assert isinstance(scraper.call_args.kwargs["robots"], RobotsPolicy)


def test_scrape_itch_uses_the_feed_url_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    monkeypatch.setenv("BASE_URL", "https://sandbox.oxylabs.io/products")
    with patch("scrapingstore.cli.app.StaticScraper") as scraper:
        scraper.return_value.scrape.side_effect = RuntimeError("stop here")
        CliRunner().invoke(
            app, ["scrape", "--source", "itch", "--type", "static", "--no-dashboard", "--no-export"]
        )
    assert scraper.call_args.kwargs["base_url"] == DEFAULT_FEED_URL


class FakeResponse:
    def __init__(self, content: bytes):
        self.status_code = 200
        self.content = content
        self.headers: Dict[str, str] = {}


def test_collection_stops_before_a_forbidden_later_page(sample_html_bytes):
    policy = RobotsPolicy(UA, fetch=Fetches((200, "User-agent: *\nDisallow: /*page=2")))
    scraper = StaticScraper("https://shop.test/products", delay=0, robots=policy)
    requested: List[str] = []

    def get(url: str, **kwargs: Any) -> FakeResponse:
        requested.append(url)
        return FakeResponse(sample_html_bytes)

    scraper.session.get = get  # type: ignore[method-assign]
    run = scraper.scrape(max_pages=3)
    assert requested == ["https://shop.test/products"]
    assert run.stop_reason == "robots_disallowed"
    assert run.status == "partial"
    assert run.errors[0].startswith("robots_disallowed: https://shop.test/robots.txt forbids")


def test_the_check_applies_to_the_url_that_would_be_sent(sample_html_bytes):
    # requests sends /sub/../blocked as /blocked, so the check must judge /blocked.
    policy = RobotsPolicy(UA, fetch=Fetches((200, "User-agent: *\nDisallow: /blocked")))
    assert not policy.check("https://shop.test/sub/../blocked").allowed
    assert not policy.check("https://shop.test/sub/%2e%2e/blocked").allowed
    assert policy.check("https://shop.test/blocked/../open").allowed

    # Fourth review: %2e%2e is sent as a literal "..", which must pass as written too.
    sub = RobotsPolicy(UA, fetch=Fetches((200, "User-agent: *\nDisallow: /sub/")))
    assert as_sent("https://shop.test/sub/%2e%2e/open") == "https://shop.test/sub/../open"
    assert not sub.check("https://shop.test/sub/%2e%2e/open").allowed
    assert sub.check("https://shop.test/sub/../open").allowed  # sent as /open

    scraper = StaticScraper("https://shop.test/sub/../blocked", delay=0, robots=policy)
    requested: List[str] = []

    def get(url: str, **kwargs: Any) -> FakeResponse:
        requested.append(url)
        return FakeResponse(sample_html_bytes)

    scraper.session.get = get  # type: ignore[method-assign]
    run = scraper.scrape(max_pages=1)
    assert requested == []
    assert run.stop_reason == "robots_disallowed"


def test_a_detail_url_with_dot_segments_is_checked_as_sent():
    from tests.test_stock_evidence import ScriptedSession, listing_run

    run = listing_run()
    run.products[1].product_url = "https://sandbox.oxylabs.io/products/x/../2"
    policy = RobotsPolicy(UA, fetch=Fetches((200, "User-agent: *\nDisallow: /products/2$")))
    session = ScriptedSession()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session, robots=policy)  # type: ignore[arg-type]
    assert "https://sandbox.oxylabs.io/products/x/../2" not in [c["url"] for c in session.calls]
    assert run.detail_pages[1].status == "skipped"
    assert run.products[1].availability_reason == "robots.txt forbids the detail page"


def test_a_forbidden_detail_page_is_skipped_and_replayed_as_skipped(db_manager):
    from tests.test_stock_evidence import ScriptedSession, _replayed, _save, listing_run

    run = listing_run()
    forbidden = run.products[1].product_url
    policy = RobotsPolicy(UA, fetch=Fetches((200, "User-agent: *\nDisallow: /products/2$")))
    session = ScriptedSession()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session, robots=policy)  # type: ignore[arg-type]
    assert forbidden not in [c["url"] for c in session.calls]
    assert len(session.calls) == 31
    assert [d.status for d in run.detail_pages[:3]] == ["success", "skipped", "success"]
    assert run.products[1].product_url == forbidden
    assert run.products[1].availability == "Unknown"
    assert run.products[1].availability_reason == "robots.txt forbids the detail page"
    assert run.status == "complete"

    _save(db_manager, run)
    replay = _replayed(db_manager, run)
    assert replay["manifest"]["status"] == "complete"
    assert replay["manifest"]["detail_pages"]["skipped"] == 1
    product = replay["products"][run.products[1].source_key]
    assert product.availability_reason == "robots.txt forbids the detail page"


def test_run_manifest_records_the_robots_check(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    _serve_robots(monkeypatch, "User-agent: *\nDisallow: /private")
    run = ScrapeRunResult("https://sandbox.oxylabs.io/products", 1, "static").finish("page_limit")
    with patch("scrapingstore.cli.app.StaticScraper") as scraper:
        scraper.return_value.scrape.return_value = run
        CliRunner().invoke(
            app, ["scrape", "--type", "static", "--pages", "1", "--no-dashboard", "--no-export"]
        )
    manifest = json.loads(next((tmp_path / "data" / "runs").glob("*.json")).read_text())
    assert manifest["configuration"]["robots_txt"] == {
        "checked": True,
        "url": "https://sandbox.oxylabs.io/robots.txt",
        "note": "robots.txt parsed",
        "crawl_delay": None,
    }


def test_the_first_page_waits_the_delay_after_the_robots_request(monkeypatch, tmp_path):
    import time

    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    fetched: List[float] = []

    def fetch(url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
        fetched.append(time.monotonic())
        return 404, ""

    monkeypatch.setattr("scrapingstore.transport.rate_limit._fetch_robots_txt", fetch)
    started: List[float] = []

    def first_page(**kwargs: Any) -> None:
        # The scraper waits on the pacer the CLI gave it before each request.
        assert scraper.call_args.kwargs["pacer"].wait_sync()
        started.append(time.monotonic())
        raise RuntimeError("stop after recording when page 1 would be requested")

    with patch("scrapingstore.cli.app.StaticScraper") as scraper:
        scraper.return_value.scrape.side_effect = first_page
        CliRunner().invoke(
            app, ["scrape", "--type", "static", "--delay", "0.3", "--no-dashboard", "--no-export"]
        )
    assert len(fetched) == 1 and len(started) == 1
    assert started[0] - fetched[0] >= 0.3


# --- Sixth review: one origin's robots.txt never holds up a check against another ---


def test_a_slow_robots_txt_does_not_hold_up_checks_against_other_origins():
    """Sixth review: one lock spanned every origin's fetch, so while B's robots.txt waited
    two seconds a check against A, fetched long before, waited too."""
    import threading
    import time as _time

    b_answered = threading.Event()

    def fetch(url: str, user_agent: str, timeout: float) -> Tuple[Optional[int], str]:
        if url.startswith("https://b.test"):
            b_answered.wait(5)
        return 200, "User-agent: *\nDisallow: /private"

    policy = RobotsPolicy(UA, fetch=fetch)
    assert policy.check("https://a.test/x").allowed  # A's rules are cached
    slow = threading.Thread(target=policy.check, args=("https://b.test/x",))
    slow.start()
    try:
        _time.sleep(0.1)  # B's fetch is under way
        started = _time.monotonic()
        assert policy.known("https://a.test/y")
        assert not policy.check("https://a.test/private").allowed
        assert policy.check("https://c.test/x").allowed  # a third origin is fetched meanwhile
        assert _time.monotonic() - started < 1.0
        assert not policy.known("https://b.test/x")
    finally:
        b_answered.set()
        slow.join()
    assert policy.known("https://b.test/x")
