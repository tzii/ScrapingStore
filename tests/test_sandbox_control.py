"""The daily sandbox control passes only when two runs agree and match the ground truth."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import pytest

from scrapingstore.ledger.database import HISTORY_VERSION, DatabaseManager
from scrapingstore.ledger.models import Product
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import clean_products
from scrapingstore.transport.details import collect_detail_stock
from scripts.export_raw_pages import export
from scripts.sandbox_control import control
from tests.test_sandbox_ground_truth import FIXTURES, FixtureSession, _listing_run

DAY_ONE = datetime(2026, 12, 11, 7, 23, tzinfo=timezone.utc)


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "products.db"
    db = DatabaseManager(f"sqlite:///{path}")
    db.init_db()
    yield db, path
    db.close()


def _collect(
    db: DatabaseManager,
    started: datetime,
    *,
    details: bool = True,
    tweak: Optional[Callable[[Product], None]] = None,
    scraper_type: str = "static",
) -> str:
    run = _listing_run()
    run.started_at = started
    run.scraper_type = scraper_type
    if details:
        collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
        if tweak is not None:
            tweak(product)
    run.accepted_products = len(products)
    db.save_collection(
        products,
        {**run.manifest(), "history_version": HISTORY_VERSION},
        raw_pages=run.raw_pages,
    )
    return run.run_id


def test_two_identical_runs_a_day_apart_pass(ledger):
    db, path = ledger
    _collect(db, DAY_ONE)
    _collect(db, DAY_ONE + timedelta(days=1))
    ok, text = control(path, FIXTURES / "expected.json")
    assert ok, text
    assert "| stock | 64/64 | 0 | 0 | 0 |" in text
    assert "24.0 hours earlier): 64 products in both." in text
    assert "| price_minor | 0 |" in text and "| availability | 0 |" in text


def test_a_price_or_stock_difference_fails(ledger):
    db, path = ledger
    _collect(db, DAY_ONE)

    def cheaper(product: Product) -> None:
        if product.source_id == "3":
            product.price, product.price_minor = 9.99, 999
        if product.source_id == "4":
            product.availability = "In Stock"

    _collect(db, DAY_ONE + timedelta(days=1), tweak=cheaper)
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "| price_minor | 1 |" in text and "| availability | 1 |" in text
    assert "- price_minor: id 3:" in text and "-> 999" in text
    assert "- availability: id 4: 'Out of Stock' -> 'In Stock'" in text


def test_a_short_gap_is_shown_in_minutes(ledger):
    db, path = ledger
    _collect(db, DAY_ONE)
    _collect(db, DAY_ONE + timedelta(minutes=2, seconds=26))
    ok, text = control(path, FIXTURES / "expected.json")
    assert ok, text
    assert "2 minutes earlier): 64 products in both." in text


def test_the_first_run_is_checked_against_the_ground_truth_only(ledger):
    db, path = ledger
    _collect(db, DAY_ONE)
    ok, text = control(path, FIXTURES / "expected.json")
    assert ok, text
    assert "No earlier run yet" in text


def test_a_listing_only_run_is_not_an_exact_match(ledger):
    db, path = ledger
    _collect(db, DAY_ONE, details=False)
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "| stock | 0/64 | 0 | 64 | 0 |" in text


def test_reparsed_copies_are_not_counted_as_collections(ledger):
    db, path = ledger
    _collect(db, DAY_ONE)
    _collect(db, DAY_ONE, scraper_type="archive_reparse", details=False)
    ok, text = control(path, FIXTURES / "expected.json")
    assert ok, text
    assert "No earlier run yet" in text


def test_raw_pages_are_exported_byte_for_byte(ledger, tmp_path):
    db, path = ledger
    _collect(db, DAY_ONE)
    written = export(path, tmp_path / "raw", "products", "html")
    assert [p.name for p in written] == ["products-page-1.html", "products-page-2.html"]
    for page, out in zip((1, 2), written, strict=True):
        fixture = Path(FIXTURES / "listing" / f"page-{page}.html").read_bytes()
        assert hashlib.sha256(out.read_bytes()).digest() == hashlib.sha256(fixture).digest()
