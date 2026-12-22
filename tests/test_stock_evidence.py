"""Stock must come from explicit evidence: smells, detail-page lookup and gate baselines."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from typer.testing import CliRunner

from scrapingstore.cli.app import app
from scrapingstore.ledger.database import HISTORY_VERSION
from scrapingstore.ledger.models import Product
from scrapingstore.quality.gates import evaluate_quality_gate
from scrapingstore.quality.smells import detect_smells
from scrapingstore.sources.oxylabs import OxylabsAdapter, parse_card
from scrapingstore.sources.results import PageResult, ScrapeRunResult
from scrapingstore.transport.details import (
    HttpDetailFetcher,
    collect_detail_stock,
    detail_page_count,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "oxylabs_sandbox"
LISTING = "https://sandbox.oxylabs.io/products"


def v30_listing_rows(count: int = 64) -> List[Product]:
    """What ScrapingStore 3.0 saved for the sandbox listing (checked against a real run):
    every product In Stock, with the 'Add to Basket' button text as the only evidence."""
    return [
        Product(
            name=f"Game {i}",
            price=91.99,
            source_id=str(i),
            source_url=LISTING,
            product_url=f"https://sandbox.oxylabs.io/products/{i}",
            availability="In Stock",
            availability_raw="Add to Basket",
            parser_version="3.0",
        )
        for i in range(1, count + 1)
    ]


def codes(products: List[Product]) -> List[str]:
    return [smell.code for smell in detect_smells(products)]


def test_smells_flag_stock_read_from_button_text():
    smell = next(s for s in detect_smells(v30_listing_rows()) if s.code == "stock_from_button_text")
    assert smell.severity == "warn"
    assert smell.metric == "100%"
    assert "64 of 64 stock values" in smell.detail
    assert "'Add to Basket'" in smell.detail


def test_smells_flag_button_text_joined_with_other_controls():
    rows = v30_listing_rows(10)
    for row in rows:
        row.availability_raw = "Add to Basket View details"
    assert "stock_from_button_text" in codes(rows)
    for row in rows:
        row.availability_raw = "Currently unavailable. Add to basket"
        row.availability = "Out of Stock"
    assert "stock_from_button_text" not in codes(rows)


def test_smells_need_most_stock_values_to_come_from_buttons():
    rows = v30_listing_rows(10)
    for row in rows[:5]:
        row.availability_raw = "In stock"
    assert "stock_from_button_text" not in codes(rows)
    rows[4].availability_raw = "Add to cart"
    assert "stock_from_button_text" in codes(rows)


def test_smells_stay_quiet_for_explicit_or_unknown_stock():
    explicit = v30_listing_rows()
    for row in explicit:
        row.availability_raw = "og:availability=InStock; text=In stock"
    assert "stock_from_button_text" not in codes(explicit)

    unknown = v30_listing_rows()
    for row in unknown:
        row.availability, row.availability_raw = "Unknown", None
    assert "stock_from_button_text" not in codes(unknown)


def _saved_run(db, products: List[Product], parser_version: str) -> str:
    run = ScrapeRunResult(LISTING, 2, "static")
    run.pages.append(PageResult(1, LISTING, status="success", products=products))
    run.finish("page_limit")
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    manifest = {
        **run.manifest(),
        "history_version": HISTORY_VERSION,
        "parser_version": parser_version,
    }
    db.save_collection(products, manifest)
    return run.run_id


def test_smells_command_flags_a_saved_v30_run(db_manager):
    run_id = _saved_run(db_manager, v30_listing_rows(), "3.0")
    with (
        patch("scrapingstore.cli.app.DatabaseManager", return_value=db_manager),
        patch.object(db_manager, "close"),
    ):
        result = CliRunner().invoke(app, ["smells", "--run-id", run_id])
    assert result.exit_code == 0, result.output
    assert "[WARN] Stock read from button text (100%)" in result.output


def test_gate_baseline_ignores_runs_from_another_parser_version():
    prior = [
        {
            "status": "complete",
            "parser_version": "3.0",
            "quality_gate": {
                "metrics": {
                    "count": 64.0,
                    "known_price_rate": 1.0,
                    "known_availability_rate": 1.0,
                    "real_image_rate": 0.0,
                    "strong_identity_rate": 1.0,
                }
            },
        }
    ]
    now = v30_listing_rows()
    for row in now:
        row.availability, row.availability_raw = "Unknown", None
    assert evaluate_quality_gate(now, prior_runs=prior)["status"] == "degraded"
    gate = evaluate_quality_gate(now, prior_runs=prior, parser_version="3.1")
    assert gate["status"] == "ok"
    assert gate["baseline"]["known_availability_rate"] is None
    # Price and identity history still count across parser versions.
    assert gate["baseline"]["known_price_rate"] == 1.0


def _prior_run(parser: str, stock_source: Optional[str], **metrics: float) -> Dict[str, Any]:
    base = {
        "count": 64.0,
        "known_price_rate": 1.0,
        "known_availability_rate": 1.0,
        "real_image_rate": 0.0,
        "strong_identity_rate": 1.0,
    }
    return {
        "status": "complete",
        "parser_version": parser,
        "configuration": {"stock_source": stock_source} if stock_source else {},
        "quality_gate": {"metrics": {**base, **metrics}},
    }


def test_gate_compares_stock_only_with_runs_that_read_stock_the_same_way():
    prior = [_prior_run("3.1", "detail_pages")]
    listing_only = v30_listing_rows()
    for row in listing_only:
        row.availability, row.availability_raw = "Unknown", None
    gate = evaluate_quality_gate(
        listing_only, prior_runs=prior, parser_version="3.1", stock_source="listing"
    )
    assert gate["status"] == "ok", gate["reasons"]
    gate = evaluate_quality_gate(
        listing_only, prior_runs=prior, parser_version="3.1", stock_source="detail_pages"
    )
    assert any(r.startswith("availability_selector_drift") for r in gate["reasons"])


def test_gate_still_catches_price_drift_after_a_parser_upgrade():
    prior = [_prior_run("3.0", None)]
    now = v30_listing_rows(10)
    for row in now[:4]:
        row.price = None
    gate = evaluate_quality_gate(now, prior_runs=prior, parser_version="3.1")
    assert any(r.startswith("price_selector_drift") for r in gate["reasons"])


class FakeSession:
    def __init__(self, statuses: Optional[Dict[str, int]] = None, swap: Optional[Dict] = None):
        self.headers: Dict[str, str] = {}
        self.statuses = statuses or {}
        self.swap = swap or {}
        self.starts: List[float] = []

    def get(self, url: str, timeout: float, **kwargs: Any) -> Any:
        self.starts.append(time.monotonic())
        product_id = self.swap.get(url.rsplit("/", 1)[-1], url.rsplit("/", 1)[-1])
        response = type("Response", (), {})()
        response.status_code = self.statuses.get(url, 200)
        response.content = (FIXTURES / "products" / f"{product_id}.html").read_bytes()
        response.headers = {}
        return response


def listing_run(page: int = 1) -> ScrapeRunResult:
    raw = (FIXTURES / "listing" / f"page-{page}.html").read_bytes()
    run = ScrapeRunResult(LISTING, 1, "static")
    run.pages.append(OxylabsAdapter().parse_page(raw, LISTING, page))
    return run.finish("page_limit")


def test_detail_lookup_failure_leaves_stock_unknown_and_marks_the_run_partial():
    run = listing_run()
    broken = "https://sandbox.oxylabs.io/products/2"
    session = FakeSession(statuses={broken: 404})
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session)  # type: ignore[arg-type]
    product = next(p for p in run.products if p.product_url == broken)
    assert product.availability == "Unknown"
    assert product.availability_reason == "detail page fetch failed: HTTP 404"
    assert run.status == "partial"
    assert run.manifest()["detail_pages"]["failed"] == 1
    assert sum(p.availability != "Unknown" for p in run.products) == 31


def test_detail_lookup_rejects_a_page_for_another_product():
    run = listing_run()
    collect_detail_stock(
        run,
        OxylabsAdapter(),
        delay=0,
        session=FakeSession(swap={"1": "3"}),  # type: ignore[arg-type]
    )
    first = run.products[0]
    assert first.availability == "Unknown"
    assert "not 'The Legend of Zelda: Ocarina of Time'" in str(first.availability_reason)


def test_detail_requests_are_spaced_by_the_delay():
    run = listing_run()
    run.pages[0].products = run.pages[0].products[:4]
    session = FakeSession()
    started = time.monotonic()
    collect_detail_stock(run, OxylabsAdapter(), delay=0.05, session=session)  # type: ignore[arg-type]
    gaps = [b - a for a, b in zip(session.starts, session.starts[1:], strict=False)]
    assert session.starts[0] - started >= 0.05
    assert len(gaps) == 3 and min(gaps) >= 0.05


def test_stock_from_details_is_refused_for_sources_without_detail_parser():
    result = CliRunner().invoke(app, ["scrape", "--source", "mock", "--stock-from-details"])
    assert result.exit_code == 2
    assert "detail-page parser" in result.output


# --- Review of #11: the detail lookup and its replay must agree on the same evidence ---


class ScriptedSession:
    """Answers each URL from a script: a status, an exception, or a delay before replying."""

    def __init__(self, script: Optional[Dict[str, Any]] = None, *, sleep: float = 0.0):
        self.headers: Dict[str, str] = {}
        self.script = script or {}
        self.sleep = sleep
        self.calls: List[Dict[str, Any]] = []

    def close(self) -> None:
        pass

    def get(self, url: str, timeout: float, **kwargs: Any) -> Any:
        self.calls.append({"url": url, "at": time.monotonic(), "timeout": timeout, **kwargs})
        if self.sleep:
            time.sleep(self.sleep)
        action = self.script.get(url, 200)
        if isinstance(action, BaseException):
            raise action
        status, headers = action if isinstance(action, tuple) else (action, {})
        response = type("Response", (), {})()
        response.status_code = status
        product_id = url.rsplit("/", 1)[-1]
        response.content = (FIXTURES / "products" / f"{product_id}.html").read_bytes()
        response.headers = headers
        return response


def few_products(count: int) -> ScrapeRunResult:
    run = listing_run()
    run.pages[0].products = run.pages[0].products[:count]
    return run


def test_detail_redirects_are_not_followed():
    run = few_products(1)
    url = run.products[0].product_url
    session = ScriptedSession({url: (301, {"Location": "https://elsewhere.example/x"})})
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session)  # type: ignore[arg-type]
    assert session.calls[0]["allow_redirects"] is False
    assert run.products[0].availability == "Unknown"
    assert "redirect to https://elsewhere.example/x not followed" in str(
        run.products[0].availability_reason
    )
    assert run.status == "partial"


def test_metadata_alone_does_not_set_stock():
    class MetaOnly(ScriptedSession):
        def get(self, url: str, timeout: float, **kwargs: Any) -> Any:
            response = super().get(url, timeout, **kwargs)
            response.content = b'<html><meta property="og:availability" content="InStock"></html>'
            return response

    run = few_products(1)
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=MetaOnly())  # type: ignore[arg-type]
    assert run.products[0].availability == "Unknown"
    assert run.products[0].availability_reason == "detail page has no product title to match"

    unconfirmed = OxylabsAdapter().parse_detail_availability(
        b'<meta property="og:availability" content="InStock">'
        b'<div class="product-info-wrapper"><h2 class="title">X</h2></div>'
    )
    assert unconfirmed.availability == "Unknown"
    assert unconfirmed.reason == "detail page shows no availability text to confirm it"


def test_a_response_that_arrives_after_the_deadline_is_not_used():
    run = few_products(2)
    session = ScriptedSession(sleep=0.15)
    collect_detail_stock(
        run,
        OxylabsAdapter(),
        delay=0,
        deadline=time.monotonic() + 0.05,
        session=session,  # type: ignore[arg-type]
    )
    # The deadline less the clock can round to just over 0.05.
    assert session.calls[0]["timeout"] <= 0.05 + 1e-6
    assert len(session.calls) == 1
    first, second = run.products
    assert first.availability == second.availability == "Unknown"
    assert first.availability_reason == "run deadline exceeded while the detail page was fetched"
    assert second.availability_reason == "run deadline exceeded before the detail page was fetched"
    assert run.status == "partial"


def test_a_broken_body_fails_one_product_and_the_rest_continue(monkeypatch):
    import requests

    monkeypatch.setattr("scrapingstore.transport.details.retry_delay", lambda *a, **k: 0.0)
    run = few_products(2)
    first_url = run.products[0].product_url
    session = ScriptedSession({first_url: requests.exceptions.ChunkedEncodingError("cut off")})
    collect_detail_stock(run, OxylabsAdapter(), delay=0, max_attempts=2, session=session)  # type: ignore[arg-type]
    assert [c["url"] for c in session.calls] == [first_url, first_url, run.products[1].product_url]
    assert run.products[0].availability == "Unknown"
    assert "ChunkedEncodingError" in run.detail_pages[0].errors[0]
    assert run.products[1].availability in ("In Stock", "Out of Stock")


def test_retry_after_on_the_last_attempt_delays_the_next_request():
    run = few_products(2)
    first_url = run.products[0].product_url
    session = ScriptedSession({first_url: (429, {"Retry-After": "0.3"})})
    collect_detail_stock(run, OxylabsAdapter(), delay=0.01, max_attempts=1, session=session)  # type: ignore[arg-type]
    assert len(session.calls) == 2
    assert session.calls[1]["at"] - session.calls[0]["at"] >= 0.3


def test_reparse_of_a_partial_listing_reads_no_stock_it_never_looked_up(db_manager):
    run = few_products(2)  # 2 of the archived page's 32 products had their page read
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=ScriptedSession())  # type: ignore[arg-type]
    _save(db_manager, run)
    replay = _replayed(db_manager, run)
    assert replay["manifest"]["status"] == "partial"
    others = [
        p for k, p in replay["products"].items() if k not in {q.source_key for q in run.products}
    ]
    assert len(others) == 30
    assert {p.availability for p in others} == {"Unknown"}
    assert {p.availability_reason for p in others} == {
        "the original run did not read this product's detail page"
    }


def test_duplicate_cards_share_one_lookup():
    run = few_products(2)
    original = run.pages[0].products[0]
    run.pages[0].products[1] = Product(**original.model_dump())
    session = ScriptedSession()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=session)  # type: ignore[arg-type]
    assert len(session.calls) == 1 and len(run.detail_pages) == 1
    assert run.products[0].availability == run.products[1].availability != "Unknown"


def test_detail_progress_includes_skipped_products():
    run = few_products(2)
    run.pages[0].products[1].product_url = "https://elsewhere.example/game"
    seen: List[str] = []
    collect_detail_stock(
        run,
        OxylabsAdapter(),
        delay=0,
        session=ScriptedSession(),  # type: ignore[arg-type]
        on_detail=lambda d, r: seen.append(d.status),
    )
    assert seen == ["success", "skipped"]


# --- Second review of #11 ---


def _detail_page(availability_html: str, title: str = "X") -> bytes:
    return (
        '<meta property="og:availability" content="InStock">'
        f'<div class="product-info-wrapper"><h2 class="title">{title}</h2>'
        f"{availability_html}</div>"
    ).encode()


def test_hidden_availability_text_does_not_confirm_the_metadata():
    hidden = [
        '<p class="availability" hidden>In Stock</p>',
        '<p class="availability" aria-hidden="true">In Stock</p>',
        '<p class="availability" style="color: red; display: none">In Stock</p>',
        '<p class="availability" style="visibility:hidden !important">In Stock</p>',
        '<div hidden><p class="availability">In Stock</p></div>',
        '<template><p class="availability">In Stock</p></template>',
        '<noscript><p class="availability">In Stock</p></noscript>',
    ]
    for markup in hidden:
        facts = OxylabsAdapter().parse_detail_availability(_detail_page(markup))
        assert facts.availability == "Unknown", markup
        assert facts.reason == "detail page shows no availability text to confirm it", markup

    shown = OxylabsAdapter().parse_detail_availability(
        _detail_page('<p class="availability" style="display:block">In Stock</p>')
    )
    assert shown.availability == "In Stock"


def test_text_inside_a_hidden_descendant_does_not_count():
    # A visible element whose only text is hidden confirms nothing.
    for markup in (
        '<p class="availability"><span hidden>In Stock</span></p>',
        '<p class="availability"><span style="display:none">In Stock</span></p>',
        '<p class="availability"><!-- In Stock --></p>',
        '<p class="availability"><script>"In Stock"</script></p>',
    ):
        facts = OxylabsAdapter().parse_detail_availability(_detail_page(markup))
        assert facts.availability == "Unknown", markup
        assert facts.reason == "detail page shows no availability text to confirm it", markup

    # Hidden words inside shown text are dropped, so they cannot change what it says.
    facts = OxylabsAdapter().parse_detail_availability(
        _detail_page('<p class="availability"><span hidden>Out of Stock</span> In Stock</p>')
    )
    assert facts.availability == "In Stock"
    assert facts.raw == "og:availability=InStock; text=In Stock"


def test_a_title_is_read_without_its_hidden_parts():
    adapter = OxylabsAdapter()
    assert (
        adapter.parse_detail_availability(_detail_page("", "Real<span hidden> Decoy</span>")).title
        == "Real"
    )
    facts = adapter.parse_detail_availability(
        _detail_page('<p class="availability">In Stock</p>', "<span hidden>Decoy</span>")
    )
    assert facts.title is None


def test_listing_cards_ignore_hidden_text():
    card = (
        '<div class="product-card" data-product-id="7">'
        '<a class="card-header" href="/products/7"><h4 class="title">Game<span hidden> Decoy</span></h4></a>'
        '<div class="price-wrapper">10,00 €</div>'
        '<p class="availability" hidden>Out of Stock</p>'
        '<p class="availability"><span style="display:none">Out of Stock</span>In Stock</p>'
        "</div>"
    )
    soup = BeautifulSoup(card, "html.parser")
    product = parse_card(soup.select_one(".product-card"), "https://sandbox.oxylabs.io/products")
    assert product.name == "Game"
    assert product.availability == "In Stock"
    assert product.availability_raw == "In Stock"


def _card(inner: str) -> Product:
    html = f'<div class="product-card" data-product-id="7">{inner}<div class="price-wrapper">10,00 €</div></div>'
    soup = BeautifulSoup(html, "html.parser")
    return parse_card(soup.select_one(".product-card"), "https://sandbox.oxylabs.io/products")


def test_a_card_is_named_by_its_first_shown_title():
    """Fourth review: a hidden <h4> before the shown one named the product."""
    shown = '<a class="card-header" href="/products/7"><h4>Shown</h4></a>'
    for hidden in (
        "<h4 hidden>Invisible</h4>",
        '<h4 style="display:none">Invisible</h4>',
        "<h4> </h4>",
    ):
        assert _card(hidden + shown).name == "Shown", hidden
    with pytest.raises(ValueError, match="missing product title"):
        _card('<h4 hidden>Invisible</h4><p class="availability">In Stock</p>')


def test_important_with_a_space_still_hides():
    """Fourth review: Chromium hides `display:none ! important`; the parser read it."""
    hidden = '<span style="display:none ! important">In Stock</span>'
    card = '<h4>Game</h4><p class="availability" style="display: none !  IMPORTANT">In Stock</p>'
    assert _card(card).availability == "Unknown"
    facts = OxylabsAdapter().parse_detail_availability(
        _detail_page(f'<p class="availability">{hidden}</p>')
    )
    assert facts.availability == "Unknown"


@pytest.mark.parametrize(
    ("signals", "availability", "reason"),
    [
        (
            '<span class="availability">In Stock</span><span class="availability">Out of Stock</span>',
            "Unknown",
            "conflicting availability signals",
        ),
        (
            '<meta itemprop="availability" content="OutOfStock"><span class="availability">In Stock</span>',
            "Unknown",
            "conflicting availability signals",
        ),
        (
            '<span class="availability">In Stock</span><span class="availability">In Stock</span>',
            "In Stock",
            None,
        ),
        (
            '<span class="availability">Ships in 2 days</span><span class="availability">In Stock</span>',
            "In Stock",
            None,
        ),
    ],
)
def test_every_stock_signal_on_a_card_must_agree(signals, availability, reason):
    product = _card(f"<h4>Game</h4>{signals}")
    assert (product.availability, product.availability_reason) == (availability, reason)


def test_every_visible_availability_text_must_agree():
    facts = OxylabsAdapter().parse_detail_availability(
        _detail_page('<p class="availability">In Stock</p><p class="availability">Out of Stock</p>')
    )
    assert facts.availability == "Unknown"
    assert facts.reason == "detail page availability fields disagree"
    assert facts.raw == "og:availability=InStock; text=In Stock; Out of Stock"


def test_a_hidden_title_does_not_identify_the_product():
    facts = OxylabsAdapter().parse_detail_availability(
        b'<meta property="og:availability" content="InStock">'
        b'<div class="product-info-wrapper"><h2 class="title" hidden>Decoy</h2>'
        b'<h2 class="title">Real</h2><p class="availability">In Stock</p></div>'
    )
    assert facts.title == "Real"


class FakeClock:
    """A monotonic clock whose sleep() overshoots, like a loaded machine."""

    def __init__(self, oversleep: float) -> None:
        self.now = 0.0
        self.oversleep = oversleep

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds + self.oversleep


def test_no_request_starts_after_the_deadline_even_if_the_wait_overshoots(monkeypatch):
    clock = FakeClock(oversleep=0.2)
    monkeypatch.setattr("scrapingstore.transport.details.time", clock)
    monkeypatch.setattr("scrapingstore.transport.rate_limit.time", clock)  # the pacer's clock
    session = ScriptedSession()
    fetch = HttpDetailFetcher(session, delay=0.5, deadline=0.6)  # next request at 0.5
    outcome = fetch("https://sandbox.oxylabs.io/products/1")
    assert clock.now == 0.7  # the wait ended past the deadline
    assert session.calls == []
    assert outcome.reason == "run deadline exceeded before the detail page was fetched"


def test_a_conflicting_duplicate_card_does_not_rewrite_the_detail_record():
    run = few_products(2)
    original = run.pages[0].products[0]
    impostor = Product(**original.model_dump())
    impostor.name = "Some Other Game"
    run.pages[0].products[1] = impostor
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=ScriptedSession())  # type: ignore[arg-type]
    first, second = run.products
    assert first.availability in ("In Stock", "Out of Stock")
    assert second.availability == "Unknown"
    assert second.availability_reason == (
        f"detail page is titled {original.name!r}, not 'Some Other Game'"
    )
    assert len(run.detail_pages) == 1
    assert run.detail_pages[0].availability == first.availability
    assert run.manifest()["detail_pages"]["pages"][0]["availability"] == first.availability


def test_progress_total_matches_the_detail_events():
    run = few_products(5)
    products = run.pages[0].products
    products[1] = Product(**products[0].model_dump())  # identical card, same URL
    products[2].product_url = "https://elsewhere.example/game"
    products[3] = Product(**products[2].model_dump())  # same off-host URL again
    products[4].product_url = None
    events: List[str] = []
    collect_detail_stock(
        run,
        OxylabsAdapter(),
        delay=0,
        session=ScriptedSession(),  # type: ignore[arg-type]
        on_detail=lambda d, r: events.append(d.status),
    )
    assert events == ["success", "skipped", "skipped"]
    assert detail_page_count(run) == len(events) == len(run.detail_pages)


def test_unarchived_detail_pages_have_a_checksum_but_no_archive_reference():
    run = few_products(1)
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=ScriptedSession())  # type: ignore[arg-type]
    detail = run.detail_pages[0]
    detail.archived = False
    entry = run.manifest()["detail_pages"]["pages"][0]
    assert entry["content_sha256"] and entry["raw_blob_sha256"] is None
    assert run.raw_detail_pages == {}


def _save(db, run: ScrapeRunResult) -> None:
    from scrapingstore.sources.results import clean_products

    products = clean_products(run.products, warnings=run.errors)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    db.save_collection(
        products,
        {**run.manifest(), "history_version": HISTORY_VERSION},
        raw_pages=run.raw_pages,
        extra_blobs=run.raw_detail_pages,
    )


def _replayed(db, run: ScrapeRunResult) -> Dict[str, Any]:
    from scrapingstore.transport.archive import reparse_run

    result = reparse_run(db, run.run_id, apply=True)
    return {
        "result": result,
        "manifest": db.get_run(result["new_run_id"]),
        "products": {p.source_key: p for p in db.get_run_products(result["new_run_id"])},
    }


def test_reparse_keeps_a_recorded_detail_failure(db_manager):
    run = listing_run()  # the whole archived page, so replay sees the same 32 products
    broken = run.products[1].product_url
    collect_detail_stock(
        run,
        OxylabsAdapter(),
        delay=0,
        session=ScriptedSession({broken: 404}),  # type: ignore[arg-type]
    )
    assert run.status == "partial"
    _save(db_manager, run)
    replay = _replayed(db_manager, run)
    assert replay["result"]["parser_diff"]["availability_changed"] == 0
    assert replay["manifest"]["status"] == "partial"
    assert replay["manifest"]["errors"] == run.errors
    assert run.errors == ["detail_pages: 1 of 32 product pages failed; their stock is Unknown"]
    product = replay["products"][run.products[1].source_key]
    assert product.availability == "Unknown"
    assert product.availability_reason == "detail page fetch failed: HTTP 404"


def test_reparse_reports_a_detail_page_missing_from_the_archive(db_manager):
    run = listing_run()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=ScriptedSession())  # type: ignore[arg-type]
    assert run.status == "complete"
    run.detail_pages[0].archived = False  # read but not kept, like --no-archive-html
    _save(db_manager, run)
    replay = _replayed(db_manager, run)
    assert replay["manifest"]["status"] == "partial"
    assert replay["manifest"]["errors"] == [
        "detail_pages: 1 of 32 product pages failed; their stock is Unknown"
    ]
    product = replay["products"][run.products[0].source_key]
    assert product.availability == "Unknown"
    assert product.availability_reason == "archived detail page missing"
    other = replay["products"][run.products[1].source_key]
    assert other.availability == run.products[1].availability


def test_scrape_streams_detail_progress_as_ndjson(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    for name in ("DATA_DIR", "DOCS_DIR", "DB_URL", "DB_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("scrapingstore.transport.details.requests.Session", ScriptedSession)
    listing = few_products(2)

    class ListingOnly:
        timeout, max_attempts, last_run = 5.0, 1, listing

        def scrape(self, max_pages: Optional[int] = None) -> ScrapeRunResult:
            return listing

        def close(self) -> None:
            pass

    scraper = ListingOnly()
    with patch("scrapingstore.cli.app.StaticScraper", return_value=scraper):
        result = CliRunner().invoke(
            app,
            ["scrape", "--type", "static", "--pages", "1", "--delay", "0", "--stock-from-details"]
            + ["--json-progress", "--no-dashboard", "--no-export"],
        )
    assert result.exit_code == 0, result.output
    events = [json.loads(line) for line in result.output.splitlines() if line.startswith("{")]
    details = [e for e in events if e["event"] == "detail"]
    assert [e["status"] for e in details] == ["success", "success"]
    assert all(e["availability"] in ("In Stock", "Out of Stock") for e in details)


def test_primary_category_is_the_first_normalized_tag():
    product = Product(
        name="X", source_url=LISTING, category="Action", categories=["  Action   Adventure ", "X"]
    )
    assert product.categories == ["Action Adventure", "X"]
    assert product.category == "Action Adventure"
    legacy = Product(name="X", source_url=LISTING, category="Action")
    assert legacy.category == "Action" and legacy.categories is None


@pytest.mark.parametrize(
    "signals",
    [
        '<span class="availability" data-availability="InStock">Out of Stock</span>',
        '<span class="availability" itemprop="availability" content="OutOfStock">In Stock</span>',
    ],
)
def test_a_machine_value_and_the_text_shown_beside_it_must_agree(signals):
    """Fifth review: data-availability="InStock" on an element that shows "Out of Stock"
    was saved as In Stock, because the attribute stood in for the element's text."""
    product = _card(f"<h4>Game</h4>{signals}")
    assert product.availability == "Unknown"
    assert product.availability_reason == "conflicting availability signals"


def test_the_product_is_the_one_the_shown_title_links_to():
    """Fifth review: a hidden header link to /products/99 placed before the shown title's
    link to /products/7 gave the shown name the wrong product."""
    product = _card(
        '<a class="card-header" hidden href="/products/99"><h4>Other</h4></a>'
        '<a class="card-header" href="/products/7"><h4>Shown</h4></a>'
    )
    assert (product.name, product.product_url) == (
        "Shown",
        "https://sandbox.oxylabs.io/products/7",
    )
    # With no link around the title, only a rendered header link counts...
    product = _card(
        '<a class="card-header" style="display:none" href="/products/99"></a>'
        '<h4>Shown</h4><a class="card-header" href="/products/7">More</a>'
    )
    assert product.product_url == "https://sandbox.oxylabs.io/products/7"
    # ...and two that disagree do not pick one.
    with pytest.raises(ValueError, match="more than one product"):
        _card(
            '<h4>Shown</h4><a class="card-header" href="/products/7">A</a>'
            '<a class="card-header" href="/products/2">B</a>'
        )


def test_a_hidden_link_inside_the_shown_title_does_not_identify_the_product():
    """Sixth review: <h4><a hidden href="/products/99">Old</a><a href="/products/7">...
    gave the shown name ID 99."""
    product = _card('<h4><a hidden href="/products/99">Old</a><a href="/products/7">Shown</a></h4>')
    assert (product.name, product.source_id, product.product_url) == (
        "Shown",
        "7",
        "https://sandbox.oxylabs.io/products/7",
    )
    with pytest.raises(ValueError, match="more than one product"):
        _card('<h4><a href="/products/7">Sho</a><a href="/products/8">wn</a></h4>')


def test_a_card_whose_id_and_link_disagree_is_rejected():
    """Sixth review: data-product-id 99 on a card linking to /products/1 kept ID 99.
    Seventh review: a query string on the link (/products/1?ref=top) skipped the check."""
    with pytest.raises(ValueError, match="data-product-id 7 and its product link"):
        _card('<a class="card-header" href="/products/1"><h4>Shown</h4></a>')
    with pytest.raises(ValueError, match="data-product-id 7 and its product link"):
        _card('<a class="card-header" href="/products/1?ref=top"><h4>Shown</h4></a>')
    product = _card('<a class="card-header" href="/products/7?ref=top"><h4>Shown</h4></a>')
    assert product.product_url == "https://sandbox.oxylabs.io/products/7?ref=top"


@pytest.mark.parametrize(
    "inner",
    [
        '<a class="card-header" href="/products/7"><h4>Shown</h4></a>'
        '<a class="card-header" href="/products/2"><h4>Other</h4></a>',
        '<h4><a href="/products/7">Shown</a></h4><a class="card-header" href="/products/2">Other</a>',
        '<a class="card-header" href="/products/7"><h4>Shown</h4></a>'
        '<a class="card-header" href="/products/2"><h4>Shown</h4></a>',
        '<a class="card-header" href="/products/7"><h4>Shown</h4></a><h4>Other</h4>',
    ],
)
def test_every_shown_title_and_header_link_must_name_the_same_product(inner):
    """Seventh review: a second shown card header (its own title, linking to /products/2)
    after the first was ignored, and the card saved as product 1."""
    with pytest.raises(ValueError, match="more than one product"):
        _card(inner)


@pytest.mark.parametrize(
    ("meta", "text"),
    [
        ("InStock", "Back in stock Monday"),
        ("OutOfStock", "Notify me if out of stock"),
        ("InStock", "May be in stock"),
    ],
)
def test_a_detail_page_that_hedges_does_not_confirm_its_metadata(meta, text):
    """Seventh review: these sentences were read as In, Out and In Stock, agreeing with the
    page's og:availability, so the stock was saved."""
    page = _detail_page(f'<p class="availability">{text}</p>').replace(
        b'content="InStock"', f'content="{meta}"'.encode()
    )
    facts = OxylabsAdapter().parse_detail_availability(page)
    assert facts.availability == "Unknown"
    assert facts.reason == "detail page availability fields disagree"


def test_stock_stated_on_the_card_element_itself_counts():
    """Sixth review: data-availability="OutOfStock" on the card div, "In Stock" shown in a
    child: saved In Stock with no reason."""
    html = (
        '<div class="product-card" data-availability="OutOfStock"><h4>Game</h4>'
        '<p class="availability">In Stock</p><div class="price-wrapper">10,00 €</div></div>'
    )
    card = BeautifulSoup(html, "html.parser").select_one(".product-card")
    product = parse_card(card, "https://sandbox.oxylabs.io/products")
    assert product.availability == "Unknown"
    assert product.availability_raw == "OutOfStock; In Stock"
    assert product.availability_reason == "conflicting availability signals"


@pytest.mark.parametrize(
    ("text", "og", "availability"),
    [
        ("No longer in stock", "InStock", "Unknown"),
        ("Not currently in stock", "InStock", "Unknown"),
        ("Notify me when back in stock", "InStock", "Unknown"),
        ("No longer in stock", "OutOfStock", "Out of Stock"),
    ],
)
def test_negated_and_conditional_text_does_not_confirm_in_stock(text, og, availability):
    """Fifth review: "No longer in stock" and similar confirmed og:availability=InStock."""
    page = _detail_page(f'<p class="availability">{text}</p>').replace(
        b'content="InStock"', f'content="{og}"'.encode()
    )
    assert OxylabsAdapter().parse_detail_availability(page).availability == availability


@pytest.mark.parametrize("status", [404, 410, 301])
def test_a_retry_after_on_any_detail_response_delays_the_next_request(status):
    """Fifth review: a Retry-After counted only on a 429/5xx."""
    run = few_products(2)
    first_url = run.products[0].product_url
    session = ScriptedSession({first_url: (status, {"Retry-After": "0.3"})})
    collect_detail_stock(run, OxylabsAdapter(), delay=0.01, max_attempts=1, session=session)  # type: ignore[arg-type]
    assert len(session.calls) == 2
    assert session.calls[1]["at"] - session.calls[0]["at"] >= 0.3


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ('<h2 class="title">Different game</h2>', "detail page shows more than one product title"),
        (
            '</div><div class="product-info-wrapper"><p class="availability">Out of Stock</p>',
            "detail page availability fields disagree",
        ),
    ],
)
def test_every_shown_detail_block_must_name_one_product_and_agree(extra, reason):
    """Eighth review: a second shown title ("Different game") on the detail page, or a
    second product block stating the opposite stock, was ignored: the first one won."""
    page = _detail_page(f'<p class="availability">In Stock</p>{extra}')
    facts = OxylabsAdapter().parse_detail_availability(page)
    assert (facts.availability, facts.reason) == ("Unknown", reason)
    hidden = _detail_page(
        '<p class="availability">In Stock</p><h2 class="title" hidden>Different game</h2>'
    )
    assert OxylabsAdapter().parse_detail_availability(hidden).availability == "In Stock"
