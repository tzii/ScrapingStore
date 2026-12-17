"""Exit 1 unless the ledger's latest collection is complete and saved enough products.

The daily workflow runs this after collecting itch.io top sellers: the feed always lists
games, so a run that is empty, partial or failed is not published as the day's data even
when the scrape itself exited 0 (an empty channel is a valid end of a paginated feed).
With --pages N, each of pages 1..N must also have succeeded with at least one product, so
a run that stopped early on an empty page is not taken for the full collection.

Reads the SQLite ledger with the standard library only (it does not import scrapingstore):
    python scripts/check_latest_run.py --db collected/itch/data/products.db --min-products 1 \
        --pages 2
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Tuple


def check(db: Path, min_products: int, pages: int = 0) -> Tuple[bool, str]:
    if not db.exists():
        return False, f"no ledger at {db}"
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT id, manifest_json FROM collectionrun "
            "WHERE scraper_type != 'archive_reparse' ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return False, "the ledger has no collection run"
    run_id, manifest = str(row[0]), json.loads(row[1])
    status = manifest.get("status")
    products = manifest.get("products_accepted")
    summary = f"latest run {run_id[:8]}: {status}, {products} products"
    if status != "complete":
        return False, f"{summary}; it must be complete"
    if type(products) is not int or products < min_products:
        return False, f"{summary}; at least {min_products} expected"
    recorded = {page.get("page"): page for page in manifest.get("pages") or []}
    for number in range(1, pages + 1):
        page = recorded.get(number)
        if page is None:
            return False, f"{summary}; page {number} was not collected"
        if page.get("status") != "success" or not page.get("products"):
            return False, (
                f"{summary}; page {number} is {page.get('status')} with "
                f"{page.get('products') or 0} products"
            )
    return True, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--min-products", type=int, default=1)
    parser.add_argument(
        "--pages", type=int, default=0, help="pages 1..N must each have succeeded with products"
    )
    args = parser.parse_args(argv)
    ok, message = check(args.db, args.min_products, args.pages)
    print(message, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
