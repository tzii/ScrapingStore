"""Parsed sandbox observations compared field by field with independent ground truth.

The fixtures are the live listing pages 1-2 of https://sandbox.oxylabs.io/products and the
detail page of every product on them, saved byte for byte by scripts/sandbox_fixtures.py.
expected.json is built from the detail pages by scripts/sandbox_truth.py, which imports
only the standard library, so a parser bug cannot leak into the expected values.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

from scrapingstore.ledger.database import HISTORY_VERSION
from scrapingstore.ledger.models import Product
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import ScrapeRunResult, clean_products
from scrapingstore.transport.archive import reparse_run
from scrapingstore.transport.details import collect_detail_stock
from scrapingstore.transport.rate_limit import RobotsRules
from scripts.sandbox_fixtures import Fetcher, robots_allow, robots_rules
from scripts.sandbox_truth import build_expected, render
from tests.loopback import Handler, LoopbackSite, html, redirect, serve

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "oxylabs_sandbox"
LISTING_URL = "https://sandbox.oxylabs.io/products"
EXPECTED: List[Dict[str, Any]] = json.loads(
    (FIXTURES / "expected.json").read_text(encoding="utf-8")
)["products"]


def _listing_url(page: int) -> str:
    return LISTING_URL if page == 1 else f"{LISTING_URL}?page={page}"


@pytest.fixture(scope="module")
def parsed() -> Dict[str, Product]:
    adapter = OxylabsAdapter()
    products: Dict[str, Product] = {}
    for page in (1, 2):
        raw = (FIXTURES / "listing" / f"page-{page}.html").read_bytes()
        result = adapter.parse_page(raw, _listing_url(page), page)
        assert result.status == "success", result.errors
        for product in result.products:
            assert product.source_id is not None
            products[product.source_id] = product
    return products


def _observed(product: Product, field: str) -> Any:
    if field == "id":
        return product.product_url
    if field == "categories":
        listed = getattr(product, "categories", None)
        if listed is not None:
            return set(listed)
        return {product.category} if product.category else set()
    return getattr(product, field)


def _expected(truth: Dict[str, Any], field: str) -> Any:
    if field == "id":
        return truth["url"]
    if field == "categories":
        return set(truth["categories"])
    return truth[field]


def test_fixtures_are_unchanged_since_download():
    log = json.loads((FIXTURES / "fetch_log.json").read_text(encoding="utf-8"))
    by_url = {entry["url"]: entry["sha256"] for entry in log["requests"]}
    assert len(by_url) == 2 + 64
    for page in log["listing_pages"]:
        raw = (FIXTURES / "listing" / f"page-{page}.html").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == by_url[_listing_url(page)]
    for product_id in log["product_ids"]:
        raw = (FIXTURES / "products" / f"{product_id}.html").read_bytes()
        url = f"https://sandbox.oxylabs.io/products/{product_id}"
        assert hashlib.sha256(raw).hexdigest() == by_url[url]
    assert log["smallest_gap_between_request_starts_seconds"] >= 1.5


def test_expected_json_is_rebuilt_from_the_fixtures():
    assert (FIXTURES / "expected.json").read_text(encoding="utf-8") == render(
        build_expected(FIXTURES)
    )


@pytest.mark.parametrize(
    "script", ["sandbox_fixtures.py", "sandbox_truth.py", "sandbox_accuracy.py"]
)
def test_ground_truth_scripts_do_not_import_the_code_under_test(script):
    tree = ast.parse((ROOT / "scripts" / script).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"scrapingstore", "bs4", "requests"}, imported


def test_every_listed_product_was_parsed(parsed):
    assert sorted(parsed, key=int) == [truth["id"] for truth in EXPECTED]
    assert len(EXPECTED) == 64


def _compare(parsed: Dict[str, Product], field: str) -> None:
    mismatches = [
        f"id {truth['id']}: parsed {_observed(parsed[truth['id']], field)!r}, "
        f"expected {_expected(truth, field)!r}"
        for truth in EXPECTED
        if _observed(parsed[truth["id"]], field) != _expected(truth, field)
    ]
    correct = len(EXPECTED) - len(mismatches)
    assert not mismatches, f"{field}: {correct}/{len(EXPECTED)} correct\n" + "\n".join(
        mismatches[:10]
    )


@pytest.mark.parametrize("field", ["id", "name", "price_minor", "currency"])
def test_listing_field_matches_ground_truth(parsed, field):
    _compare(parsed, field)


def test_listing_categories_match_ground_truth_as_sets(parsed):
    _compare(parsed, "categories")


def test_listing_category_is_the_first_tag(parsed):
    assert all(parsed[t["id"]].category == t["categories"][0] for t in EXPECTED)


def test_listing_stock_is_unknown_not_guessed_from_buttons(parsed):
    """The cards show no stock, only an 'Add to Basket' button on every product (v3.0 read
    that as In Stock: 32/64 wrong, 16/32 on page 1)."""
    assert {p.availability for p in parsed.values()} == {"Unknown"}
    assert {p.availability_raw for p in parsed.values()} == {None}
    assert {p.availability_reason for p in parsed.values()} == {
        "listing card shows no availability"
    }


class FixtureSession:
    """Serves the saved detail pages by URL, like requests.Session.get would."""

    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        self.requested: List[str] = []

    def get(self, url: str, timeout: float, **kwargs: Any) -> Any:
        self.requested.append(url)
        product_id = url.rsplit("/", 1)[-1]
        response = type("Response", (), {})()
        response.status_code = 200
        response.content = (FIXTURES / "products" / f"{product_id}.html").read_bytes()
        response.headers = {}
        return response


def _listing_run() -> ScrapeRunResult:
    run = ScrapeRunResult(LISTING_URL, 2, "static")
    adapter = OxylabsAdapter()
    for page in (1, 2):
        raw = (FIXTURES / "listing" / f"page-{page}.html").read_bytes()
        run.pages.append(adapter.parse_page(raw, _listing_url(page), page))
    return run.finish("page_limit")


def test_detail_page_stock_matches_ground_truth():
    run = _listing_run()
    session = FixtureSession()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session)  # type: ignore[arg-type]
    assert session.requested == [t["url"] for t in EXPECTED]
    _compare({p.source_id: p for p in run.products if p.source_id}, "availability")
    assert {d.status for d in run.detail_pages} == {"success"}
    assert run.manifest()["detail_pages"]["succeeded"] == 64


def test_detail_page_stock_is_reproduced_by_reparse_from_archived_html(db_manager):
    run = _listing_run()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    db_manager.save_collection(
        products,
        {**run.manifest(), "history_version": HISTORY_VERSION},
        raw_pages=run.raw_pages,
        extra_blobs=run.raw_detail_pages,
    )

    result = reparse_run(db_manager, run.run_id, apply=True)

    assert result["parser_diff"]["availability_changed"] == 0
    reparsed = db_manager.get_run_products(result["new_run_id"])
    _compare({p.source_id: p for p in reparsed if p.source_id}, "availability")
    _compare({p.source_id: p for p in reparsed if p.source_id}, "categories")


# --- scripts/sandbox_fixtures.py against a local server (tests/loopback.py) ---

UA = "ScrapingStore/test (+https://example.test)"


@pytest.fixture
def site(monkeypatch) -> Iterator[LoopbackSite]:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # no proxy between the client and 127.0.0.1
    for site in serve(LoopbackSite()):
        site.routes["/page"] = lambda path, count: html("<html>page</html>")
        yield site


def _robots(*lines: str) -> Handler:
    return lambda path, count: (200, {}, "\n".join(lines).encode())


def test_the_fixture_download_does_not_follow_redirects(site):
    """Fourth review: a 302 was saved and logged as the original URL with the target's bytes."""
    site.routes["/source"] = lambda path, count: redirect("/destination")
    fetcher = Fetcher(UA, min_interval=0)
    target = site.url("/destination")
    with pytest.raises(SystemExit, match=f"HTTP 302 redirect to {target}; not saved"):
        fetcher.get(site.url("/source"))
    assert site.paths() == ["/robots.txt", "/source"] and fetcher.log == []
    assert fetcher.get(site.url("/page")) == b"<html>page</html>"
    assert [entry["url"] for entry in fetcher.log] == [site.url("/page")]
    assert site.paths()[2:] == ["/page"]  # robots.txt is read once


def test_the_fixture_download_obeys_robots_txt(site):
    """Issue #16: pages were requested without a look at robots.txt."""
    site.routes["/robots.txt"] = _robots("User-agent: *", "Disallow: /", "Allow: /page$")
    fetcher = Fetcher(UA, min_interval=0)
    assert fetcher.get(site.url("/page")) == b"<html>page</html>"
    with pytest.raises(SystemExit, match="/products/1: forbidden by .*/robots.txt; not requested"):
        fetcher.get(site.url("/products/1"))
    assert site.paths() == ["/robots.txt", "/page"]


@pytest.mark.parametrize("status", [302, 429, 500, 507])
def test_the_fixture_download_stops_when_robots_txt_cannot_be_read(site, status):
    site.routes["/robots.txt"] = lambda path, count: (status, {"Location": "/rules.txt"}, b"")
    with pytest.raises(SystemExit, match=f"/robots.txt: HTTP {status}; rules unknown"):
        Fetcher(UA, min_interval=0).get(site.url("/page"))
    assert site.paths() == ["/robots.txt"]


def test_the_fixture_download_stops_at_a_robots_txt_it_cannot_decode(site):
    """Review of #26: gzipped rules forbidding /products read as no rules."""
    rules = gzip.compress(b"User-agent: *\nDisallow: /page")
    site.routes["/robots.txt"] = lambda path, count: (200, {"Content-Encoding": "gzip"}, rules)
    with pytest.raises(SystemExit, match="/robots.txt: sent as gzip; rules unknown"):
        Fetcher(UA, min_interval=0).get(site.url("/page"))
    assert site.paths() == ["/robots.txt"]


@pytest.mark.parametrize("value", ["1", "2.5", ".35", "2.", "0", "-1", "x", "nan", ""])
def test_the_fixture_download_reads_a_crawl_delay_as_the_scraper_does(value):
    text = f"User-agent: *\nCrawl-delay: {value}"
    assert robots_rules(text, UA)[1] == (RobotsRules.parse(text, UA).crawl_delay or 0)


def test_the_fixture_download_stops_at_a_very_long_crawl_delay(site):
    site.routes["/robots.txt"] = _robots("User-agent: *", "Crawl-delay: 1e9")
    with pytest.raises(SystemExit, match="asks for 1e\\+09 s between requests; stopped"):
        Fetcher(UA, min_interval=0).get(site.url("/page"))


def test_the_fixture_download_keeps_a_crawl_delay_and_a_retry_after(site):
    """Issue #16: after a response with Retry-After: 4 the next request left 0.051 s later."""
    site.routes["/robots.txt"] = _robots("User-agent: scrapingstore", "Crawl-delay: 0.3")
    site.routes["/slow"] = lambda path, count: (200, {"Retry-After": "1"}, b"slow down")
    fetcher = Fetcher(UA, min_interval=0.05)
    for path in ("/page", "/slow", "/page"):
        fetcher.get(site.url(path))
    gaps = site.gaps()
    assert min(gaps[:2]) >= 0.3 - 0.03 and gaps[2] >= 1.0
    assert fetcher.min_interval == 0.3
    assert fetcher.robots[site.base] == {
        "url": site.url("/robots.txt"),
        "status": 200,
        "crawl_delay": 0.3,
    }


@pytest.mark.parametrize("status", [429, 503, 507])
def test_the_fixture_download_stops_at_a_throttled_page(site, status):
    site.routes["/page"] = lambda path, count: (status, {"Retry-After": "0"}, b"")
    fetcher = Fetcher(UA, min_interval=0)
    with pytest.raises(SystemExit, match=f"HTTP {status}; not saved"):
        fetcher.get(site.url("/page"))
    assert site.paths() == ["/robots.txt", "/page"] and fetcher.log == []


def test_the_fixture_download_does_not_sit_out_a_very_long_retry_after(site):
    site.routes["/page"] = lambda path, count: (200, {"Retry-After": "86400"}, b"busy")
    with pytest.raises(SystemExit, match="HTTP 200 asks to wait 86400 s; stopped"):
        Fetcher(UA, min_interval=0).get(site.url("/page"))


@pytest.mark.parametrize(
    "lines, allowed",
    [
        ([], True),
        (["User-agent: *", "Disallow:"], True),
        (["User-agent: *", "Disallow: /"], False),
        (["User-agent: other", "Disallow: /"], True),
        (["User-agent: *", "Disallow: /", "User-agent: ScrapingStore", "Disallow: /x"], True),
        (["User-agent: ScrapingStore/9", "User-agent: other", "Disallow: /products"], False),
        (["User-agent: *", "Allow: /", "Disallow: /products"], False),  # longest, not first
        (["User-agent: *", "Disallow: /products", "Allow: /products?page="], True),
        (["User-agent: *", "Disallow: /%70roducts", "Allow: /products"], True),  # a tie
        (["User-agent: *", "Disallow: /*?page=2$"], False),
        (["User-agent: *", "Disallow: /products$"], True),
        (["User-agent: *", "Crawl-delay: 1", "User-agent: other", "Disallow: /"], False),
    ],
)
def test_the_fixture_download_reads_robots_txt_as_the_scraper_does(lines, allowed):
    """Its reader is its own (the script imports nothing from scrapingstore), but the two must
    agree on what they may fetch."""
    url, text = "https://shop.test/products?page=2", "\n".join(lines)
    assert robots_allow(robots_rules(text, UA)[0], url) is allowed
    assert RobotsRules.parse(text, UA).allows(url) is allowed
