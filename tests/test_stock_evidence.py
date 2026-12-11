"""Stock must come from explicit evidence: smells, detail-page lookup and gate baselines."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from typer.testing import CliRunner

from scrapingstore.cli.app import app
from scrapingstore.ledger.database import HISTORY_VERSION
from scrapingstore.ledger.models import Product
from scrapingstore.quality.gates import evaluate_quality_gate
from scrapingstore.quality.smells import detect_smells
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import PageResult, ScrapeRunResult
from scrapingstore.transport.details import collect_detail_stock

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
    assert gate["status"] == "ok" and gate["baseline"] is None


class FakeSession:
    def __init__(self, statuses: Optional[Dict[str, int]] = None, swap: Optional[Dict] = None):
        self.headers: Dict[str, str] = {}
        self.statuses = statuses or {}
        self.swap = swap or {}
        self.starts: List[float] = []

    def get(self, url: str, timeout: float) -> Any:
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
