"""The daily itch.io step publishes only a complete run with products."""

from __future__ import annotations

from typing import Optional

from scrapingstore.ledger.database import HISTORY_VERSION, DatabaseManager
from scrapingstore.sources.itch import DEFAULT_FEED_URL, parse_feed
from scrapingstore.sources.results import ScrapeRunResult, clean_products
from scripts.check_latest_run import check, main

FEED = (
    b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
    b"<link>https://itch.io/games/top-sellers</link>{items}</channel></rss>"
)
ITEM = (
    b"<item><title>Game [$2.00]</title><plainTitle>Game</plainTitle><price>$2.00</price>"
    b"<currency>USD</currency><guid>https://x.itch.io/game</guid>"
    b"<link>https://x.itch.io/game</link></item>"
)


def _save(db: DatabaseManager, items: bytes, error: Optional[str] = None) -> str:
    run = ScrapeRunResult(DEFAULT_FEED_URL, 1, "static", source_name="itch")
    run.pages.append(parse_feed(FEED.replace(b"{items}", items), DEFAULT_FEED_URL, 1))
    if error:
        run.errors.append(error)
    run.finish("page_limit")
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    manifest = {**run.manifest(), "history_version": HISTORY_VERSION}
    db.save_collection(products, manifest, raw_pages=run.raw_pages)
    return run.run_id


def test_only_a_complete_run_with_products_passes(tmp_path):
    path = tmp_path / "products.db"
    db = DatabaseManager(f"sqlite:///{path}")
    db.init_db()
    try:
        assert check(path, 1) == (False, "the ledger has no collection run")
        complete = _save(db, ITEM)
        assert check(path, 1) == (True, f"latest run {complete[:8]}: complete, 1 products")
        assert main(["--db", str(path)]) == 0

        empty = _save(db, b"")  # an empty channel: a valid feed end, but no data for the day
        ok, message = check(path, 1)
        assert not ok and message.startswith(f"latest run {empty[:8]}: ")
        assert main(["--db", str(path)]) == 1

        _save(db, ITEM, error="cleanup_error: session did not close")
        ok, message = check(path, 1)
        assert not ok and "partial, 1 products; it must be complete" in message
    finally:
        db.close()
    assert check(tmp_path / "missing.db", 1) == (False, f"no ledger at {tmp_path / 'missing.db'}")


def test_every_scheduled_page_must_have_succeeded_with_games(tmp_path):
    """Sixth review: an empty page 2 ended the feed early; the run was complete with 36
    games and the daily check passed."""
    path = tmp_path / "products.db"
    db = DatabaseManager(f"sqlite:///{path}")
    db.init_db()
    try:
        run = ScrapeRunResult(DEFAULT_FEED_URL, 2, "static", source_name="itch")
        run.pages.append(parse_feed(FEED.replace(b"{items}", ITEM), DEFAULT_FEED_URL, 1))
        run.pages.append(parse_feed(FEED.replace(b"{items}", b""), DEFAULT_FEED_URL, 2))
        run.finish("source_end")
        products = clean_products(run.products)
        for product in products:
            product.last_run_id = run.run_id
        run.accepted_products = len(products)
        manifest = {**run.manifest(), "history_version": HISTORY_VERSION}
        db.save_collection(products, manifest, raw_pages=run.raw_pages)
        assert check(path, 1)[0]  # complete, with a game
        ok, message = check(path, 1, pages=2)
        assert not ok and message.endswith("page 2 is empty with 0 products")
        assert main(["--db", str(path), "--pages", "2"]) == 1
        ok, message = check(path, 1, pages=3)
        assert not ok and message.endswith("page 2 is empty with 0 products")
        assert check(path, 1, pages=1)[0]
    finally:
        db.close()
