"""Write the raw pages a saved run fetched to plain files, for a git-scraping history.

The ledger keeps every fetched page gzipped and content-addressed. Committing the latest
pages as ordinary files as well means `git log -p` on them shows what the source itself
changed, independently of ScrapingStore's parser. Standard library only:

    python scripts/export_raw_pages.py --db collected/itch/data/products.db \\
        --out collected/itch/raw --name top-sellers --ext xml

The output mirrors exactly one run, the latest collected one: <name>-page-N.<ext> for each
archived page, <name>-run.json naming the run and every page (status, HTTP status, SHA-256),
and no page file left over from an earlier run. Exit status 1 if the run refers to a page
whose archived bytes are missing or do not match their checksum.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List


def export(db: Path, out: Path, name: str, ext: str) -> List[Path]:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        run = connection.execute(
            "SELECT id, started_at, status FROM collectionrun "
            "WHERE scraper_type != 'archive_reparse' ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if run is None:
            raise SystemExit(f"{db} has no collected runs")
        pages = connection.execute(
            "SELECT p.page_number, p.url, p.status, p.http_status, p.raw_blob_sha256, "
            "b.content_gz FROM pagerecord p LEFT JOIN rawpageblob b "
            "ON b.sha256 = p.raw_blob_sha256 WHERE p.run_id = ? ORDER BY p.page_number",
            (run[0],),
        ).fetchall()
    finally:
        connection.close()
    contents: Dict[Path, bytes] = {}
    index: List[Dict[str, Any]] = []
    for number, url, status, http_status, sha256, content_gz in pages:
        entry: Dict[str, Any] = {
            "page": number,
            "url": url,
            "status": status,
            "http_status": http_status,
            "sha256": sha256,
            "file": None,
        }
        if sha256:
            if content_gz is None:
                raise SystemExit(f"page {number}: archived page {sha256} is missing")
            content = gzip.decompress(content_gz)
            if hashlib.sha256(content).hexdigest() != sha256:
                raise SystemExit(f"page {number}: archived bytes do not match {sha256}")
            path = out / f"{name}-page-{number}.{ext}"
            contents[path] = content
            entry["file"] = path.name
        index.append(entry)
    out.mkdir(parents=True, exist_ok=True)
    for stale in out.glob(f"{name}-page-*.{ext}"):
        if stale not in contents:
            stale.unlink()
    for path, content in contents.items():
        path.write_bytes(content)
    summary = out / f"{name}-run.json"
    summary.write_text(
        json.dumps(
            {"run_id": run[0], "started_at": str(run[1]), "status": run[2], "pages": index},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return [*contents, summary]


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--ext", default="html")
    args = parser.parse_args(argv)
    for path in export(args.db, args.out, args.name, args.ext):
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
