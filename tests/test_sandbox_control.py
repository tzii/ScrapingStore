"""The daily sandbox control passes only when two runs agree and match the ground truth."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Optional

import pytest

from scrapingstore.ledger.database import HISTORY_VERSION, DatabaseManager
from scrapingstore.ledger.models import Product
from scrapingstore.sources.oxylabs import OxylabsAdapter, parse_detail_availability
from scrapingstore.sources.results import clean_products
from scrapingstore.transport.details import collect_detail_stock
from scripts.export_raw_pages import export
from scripts.sandbox_control import control
from tests.test_sandbox_ground_truth import FIXTURES, FixtureSession, _listing_run

_parse_detail = lru_cache(maxsize=None)(parse_detail_availability)
DAY_ONE = datetime(2026, 12, 11, 7, 23, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _parse_each_detail_page_once(monkeypatch):
    """These tests collect the same 64 saved pages again and again. Each distinct page is
    parsed once: the parser is a pure function of the page and is checked field by field in
    test_sandbox_ground_truth.py. A page whose bytes changed is parsed anew."""
    monkeypatch.setattr(
        OxylabsAdapter, "parse_detail_availability", lambda self, content: _parse_detail(content)
    )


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
    run_error: Optional[str] = None,
) -> str:
    run = _listing_run()
    run.started_at = started
    run.scraper_type = scraper_type
    if details:
        collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    if run_error is not None:
        run.errors.append(run_error)  # every product exact, but the run itself is partial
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
        extra_blobs=run.raw_detail_pages,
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


def test_an_earlier_run_that_is_not_exact_fails_the_control(ledger):
    db, path = ledger

    def moved(product: Product) -> None:
        if product.source_id == "3":  # same id, price and stock; a different product URL
            product.product_url = "https://sandbox.oxylabs.io/products/3-renamed"

    _collect(db, DAY_ONE, tweak=moved)
    _collect(db, DAY_ONE + timedelta(days=1))
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "| product_url | 1 |" in text
    assert "is not a complete, exact match with the ground truth" in text
    assert "products/3-renamed" in text


def test_an_earlier_run_without_detail_stock_fails_the_control(ledger):
    db, path = ledger
    _collect(db, DAY_ONE, details=False)  # stock Unknown: not an exact match
    _collect(db, DAY_ONE + timedelta(days=1))
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "so this pair shows nothing about stability" in text


def test_an_exact_but_partial_earlier_run_fails_the_control(ledger):
    """Third review: the earlier test seeded a complete run that failed only for accuracy.
    Here every product of the earlier run is exact; only its status is wrong."""
    db, path = ledger
    earlier = _collect(db, DAY_ONE, run_error="cleanup_error: browser did not close")
    assert db.get_run(earlier)["status"] == "partial"
    _collect(db, DAY_ONE + timedelta(days=1))
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "| stock | 64/64 |" in text
    assert f"The earlier run `{earlier[:8]}` (partial) is not a complete" in text
    assert "| price_minor | 0 |" in text and "| availability | 0 |" in text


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
    run_id = _collect(db, DAY_ONE)
    written = export(path, tmp_path / "raw", "products", "html")
    assert [p.name for p in written] == [
        "products-page-1.html",
        "products-page-2.html",
        "products-run.json",
    ]
    for page, out in zip((1, 2), written, strict=False):
        fixture = Path(FIXTURES / "listing" / f"page-{page}.html").read_bytes()
        assert hashlib.sha256(out.read_bytes()).digest() == hashlib.sha256(fixture).digest()
    index = json.loads(written[-1].read_text(encoding="utf-8"))
    assert index["run_id"] == run_id and index["status"] == "complete"
    assert [p["file"] for p in index["pages"]] == ["products-page-1.html", "products-page-2.html"]


def test_the_export_mirrors_only_the_latest_run(ledger, tmp_path):
    db, path = ledger
    _collect(db, DAY_ONE)
    out = tmp_path / "raw"
    export(path, out, "products", "html")
    (out / "products-page-7.html").write_text("left over from an older layout")

    one_page = _listing_run()
    one_page.pages = one_page.pages[:1]
    one_page.started_at = DAY_ONE + timedelta(days=1)
    products = clean_products(one_page.products)
    for product in products:
        product.last_run_id = one_page.run_id
    one_page.accepted_products = len(products)
    db.save_collection(
        products,
        {**one_page.manifest(), "history_version": HISTORY_VERSION},
        raw_pages=one_page.raw_pages,
    )
    export(path, out, "products", "html")
    assert sorted(p.name for p in out.iterdir()) == ["products-page-1.html", "products-run.json"]
    index = json.loads((out / "products-run.json").read_text(encoding="utf-8"))
    assert index["run_id"] == one_page.run_id


def test_the_export_fails_when_an_archived_page_is_missing(ledger, tmp_path):
    import sqlite3

    db, path = ledger
    _collect(db, DAY_ONE)
    db.close()
    connection = sqlite3.connect(path)
    try:
        connection.execute("DELETE FROM rawpageblob")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(SystemExit, match="page 1: archived page .* is missing"):
        export(path, tmp_path / "raw", "products", "html")


def test_a_run_saved_without_html_has_no_dangling_archive_references(ledger, tmp_path):
    """The daily control saves with --no-archive-html: checksums stay, references do not."""
    import sqlite3

    from scrapingstore.cli.app import _persist_collection

    db, path = ledger
    run = _listing_run()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    _persist_collection(db, run, data_dir=tmp_path / "data", archive_html=False)
    manifest = json.loads((tmp_path / "data" / "runs" / f"{run.run_id}.json").read_text())
    assert "persistence_error" not in json.dumps(manifest["errors"])
    pages = manifest["pages"] + manifest["detail_pages"]["pages"]
    assert len(pages) == 2 + 64
    assert all(p["content_sha256"] and p["raw_blob_sha256"] is None for p in pages)
    db.close()
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM rawpageblob").fetchone() == (0,)
        assert connection.execute(
            "SELECT COUNT(*) FROM pagerecord WHERE raw_blob_sha256 IS NOT NULL"
        ).fetchone() == (0,)
    finally:
        connection.close()


def test_saving_a_reference_to_html_that_is_not_archived_is_refused(ledger):
    db, path = ledger
    run = _listing_run()
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    with pytest.raises(ValueError, match="refers to 2 raw page\\(s\\) that are not archived"):
        db.save_collection(products, {**run.manifest(), "history_version": HISTORY_VERSION})
    assert db.list_runs(limit=5) == []


def test_the_manifest_must_name_the_html_saved_for_each_page(ledger):
    """Third review: the manifest is what reparse reads, so it must match the stored bytes."""
    db, path = ledger
    run = _listing_run()
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    manifest = {**run.manifest(), "history_version": HISTORY_VERSION}
    raw = run.raw_pages

    wrong = json.loads(json.dumps(manifest))
    wrong["pages"][0]["raw_blob_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="page 1: the manifest refers to ffffffffffff but its raw"):
        db.save_collection(products, wrong, raw_pages=raw)

    missing = json.loads(json.dumps(manifest))
    missing["pages"] = missing["pages"][1:]
    with pytest.raises(ValueError, match="raw HTML was given for page 1, not in the manifest"):
        db.save_collection(products, missing, raw_pages=raw)
    assert db.list_runs(limit=5) == []

    db.save_collection(products, manifest, raw_pages=raw)
    assert [r.raw_blob_sha256 for r in db.get_run_pages(run.run_id)] == [
        p["raw_blob_sha256"] for p in manifest["pages"]
    ]


def _detail_run_to_save():
    run = _listing_run()
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    return (
        run,
        products,
        json.loads(json.dumps({**run.manifest(), "history_version": HISTORY_VERSION})),
    )


def test_every_checksum_in_the_manifest_must_agree(ledger):
    """Fourth review: a wrong content_sha256 was saved next to a correct archive reference,
    and swapping two detail pages' references was saved and changed a product on replay."""
    db, path = ledger
    run, products, manifest = _detail_run_to_save()

    wrong_listing = json.loads(json.dumps(manifest))
    wrong_listing["pages"][0]["content_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="page 1: content_sha256 ffffffffffff and raw_blob"):
        db.save_collection(
            products, wrong_listing, raw_pages=run.raw_pages, extra_blobs=run.raw_detail_pages
        )

    details = manifest["detail_pages"]["pages"]
    first, second = details[0], details[1]

    reference_only = json.loads(json.dumps(manifest))
    a, b = reference_only["detail_pages"]["pages"][:2]
    a["raw_blob_sha256"], b["raw_blob_sha256"] = b["raw_blob_sha256"], a["raw_blob_sha256"]
    with pytest.raises(ValueError, match=f"detail page {first['url']}: content_sha256"):
        db.save_collection(
            products, reference_only, raw_pages=run.raw_pages, extra_blobs=run.raw_detail_pages
        )

    both = json.loads(json.dumps(manifest))
    a, b = both["detail_pages"]["pages"][:2]
    for key in ("raw_blob_sha256", "content_sha256"):
        a[key], b[key] = b[key], a[key]
    with pytest.raises(ValueError, match=f"detail page {first['url']}: the manifest refers to"):
        db.save_collection(
            products, both, raw_pages=run.raw_pages, extra_blobs=run.raw_detail_pages
        )
    assert db.list_runs(limit=5) == []
    assert first["url"] != second["url"]

    db.save_collection(
        products, manifest, raw_pages=run.raw_pages, extra_blobs=run.raw_detail_pages
    )
    assert len(db.list_runs(limit=5)) == 1


def test_a_stored_page_whose_bytes_changed_is_neither_reused_nor_replayed(ledger):
    """Fifth review: valid gzip of another page stored under a page's digest was reused by
    the next run without a check, and replay turned that product's In Stock into Unknown."""
    import sqlite3

    from scrapingstore.ledger.database import RawBlobMismatch
    from scrapingstore.transport.archive import ArchiveTransport

    db, path = ledger
    first = _collect(db, DAY_ONE)
    a, b = db.get_run(first)["detail_pages"]["pages"][:2]
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE rawpageblob SET content_gz = "
            "(SELECT content_gz FROM rawpageblob WHERE sha256 = ?) WHERE sha256 = ?",
            (b["raw_blob_sha256"], a["raw_blob_sha256"]),
        )
    connection.close()
    with pytest.raises(RawBlobMismatch, match="does not match its checksum"):
        db.get_raw_blob(a["raw_blob_sha256"])
    replay = ArchiveTransport(db).replay(first)
    corrupt = next(d for d in replay.detail_pages if d.url == a["url"])
    assert corrupt.errors and corrupt.errors[0].startswith("raw_blob_corrupt:")
    assert replay.status == "partial"

    # A run that references the page without bringing its bytes is refused...
    run, products, manifest = _detail_run_to_save()
    without = {url: html for url, html in run.raw_detail_pages.items() if url != a["url"]}
    with pytest.raises(ValueError, match="no longer match their checksum"):
        db.save_collection(products, manifest, raw_pages=run.raw_pages, extra_blobs=without)
    # ...and one that brings them repairs the stored copy.
    second = _collect(db, DAY_ONE + timedelta(days=1))
    assert (
        hashlib.sha256(db.get_raw_blob(a["raw_blob_sha256"]) or b"").hexdigest()
        == a["raw_blob_sha256"]
    )
    assert ArchiveTransport(db).replay(second).status == "complete"


@pytest.mark.parametrize("second_tag", [None, "Something else"])
def test_a_repeated_card_fails_the_control(ledger, second_tag):
    """Fifth review: a repeated card whose second tag differed gave 65 parsed and 64
    accepted, no warning, and the control passed. A changed repeat now makes the run
    partial, and any repeat (even an identical one) fails the control."""
    from bs4 import BeautifulSoup

    db, path = ledger
    _collect(db, DAY_ONE)
    run = _listing_run()
    run.started_at = DAY_ONE + timedelta(days=1)
    page = run.pages[0]
    card = BeautifulSoup(page.raw_html.decode(), "html.parser").select_one(".product-card")
    if second_tag is not None:
        card.select_one(".category").find_all("span")[-1].string = second_tag
    run.pages[0] = OxylabsAdapter().parse_page(page.raw_html + str(card).encode(), page.url, 1)
    collect_detail_stock(run, OxylabsAdapter(), delay=0, session=FixtureSession())  # type: ignore[arg-type]
    products = clean_products(run.products, warnings=run.errors)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    assert (len(run.products), len(products)) == (65, 64)
    assert run.status == ("complete" if second_tag is None else "partial")
    db.save_collection(
        products,
        {**run.manifest(), "history_version": HISTORY_VERSION},
        raw_pages=run.raw_pages,
        extra_blobs=run.raw_detail_pages,
    )
    ok, text = control(path, FIXTURES / "expected.json")
    assert not ok
    assert "The run parsed 65 product cards; the sandbox shows 64, each once." in text
