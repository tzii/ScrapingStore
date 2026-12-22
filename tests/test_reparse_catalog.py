"""`reparse --apply` corrects what the catalog, the export and @latest say about a run."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from scrapingstore.ledger.database import HISTORY_VERSION
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.results import ScrapeRunResult, clean_products
from scrapingstore.transport.archive import reparse_run

LISTING = "https://sandbox.oxylabs.io/products"
STARTED = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)


def _page(*identities: str) -> bytes:
    cards = "".join(
        f'<div class="product-card"><a href="/products/{i}"><h4>Game {i}</h4></a>'
        f'<div class="price-wrapper">19,99 €</div><button>Add to Basket</button></div>'
        for i in identities
    )
    return f"<html><body>{cards}</body></html>".encode()


def _save(db, started: datetime, *identities: str, stock: str = "In Stock") -> str:
    """Save an archived run whose stock was read as `stock`, as 3.0 did from the button."""
    raw = _page(*identities)
    run = ScrapeRunResult(LISTING, 1, "static", started_at=started)
    run.pages.append(OxylabsAdapter().parse_page(raw, LISTING, 1))
    run.raw_pages[1] = raw
    run.finish("page_limit")
    run.finished_at = started + timedelta(seconds=2)
    products = clean_products(run.products)
    assert len(products) == len(identities)
    for product in products:
        product.last_run_id = run.run_id
        product.availability = stock
        product.scraped_at = started + timedelta(seconds=1)  # read after the run started
    run.accepted_products = len(products)
    db.save_collection(
        products, {**run.manifest(), "history_version": HISTORY_VERSION}, raw_pages=run.raw_pages
    )
    return run.run_id


def _catalog(db):
    return {p.source_id: (p.availability, p.last_run_id) for p in db.get_all_products()}


def test_reparse_corrects_the_catalog_and_the_export(db_manager, tmp_path):
    run_id = _save(db_manager, STARTED, "1", "2")
    reparse_run(db_manager, run_id, apply=False)
    assert _catalog(db_manager) == {"1": ("In Stock", run_id), "2": ("In Stock", run_id)}

    corrected = reparse_run(db_manager, run_id, apply=True)["new_run_id"]
    assert _catalog(db_manager) == {"1": ("Unknown", corrected), "2": ("Unknown", corrected)}
    times = {p.scraped_at for p in db_manager.get_all_products()}
    assert times == {STARTED + timedelta(seconds=1)}  # still when the store was read

    destination = tmp_path / "export.csv"
    assert db_manager.export_for_powerbi(str(destination))
    with destination.open(encoding="utf-8-sig", newline="") as handle:
        assert {row["availability"] for row in csv.DictReader(handle)} == {"Unknown"}


def test_reparsing_an_old_run_leaves_what_a_later_run_saw(db_manager):
    old = _save(db_manager, STARTED, "1", "2")
    later = _save(db_manager, STARTED + timedelta(days=1), "1", stock="Out of Stock")
    corrected = reparse_run(db_manager, old, apply=True)["new_run_id"]
    assert _catalog(db_manager) == {"1": ("Out of Stock", later), "2": ("Unknown", corrected)}
    assert db_manager.resolve_run_id("@latest") == later


@pytest.mark.parametrize("first", ["00000000", "ffffffff"])
def test_a_reparsed_run_is_newer_than_its_original_whatever_its_id(db_manager, monkeypatch, first):
    run_id = _save(db_manager, STARTED, "1")
    new_id = UUID(f"{first}-0000-4000-8000-000000000001")
    monkeypatch.setattr("scrapingstore.transport.archive.uuid4", lambda: new_id)
    reparse_run(db_manager, run_id, apply=True)

    assert db_manager.resolve_run_id("@latest") == str(new_id)
    assert db_manager.resolve_run_id("@prev") == run_id
    assert db_manager.get_catalog_snapshot()[1]["run_id"] == str(new_id)
    assert [m["run_id"] for m, _ in db_manager.get_multi_run_history()] == [run_id, str(new_id)]
    key = db_manager.get_all_products()[0].source_key
    assert [e["run_id"] for e in db_manager.get_product_timeline(key)] == [run_id, str(new_id)]
