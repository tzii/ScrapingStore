"""Score one saved ScrapingStore run against the sandbox ground truth, field by field.

Reads the run's rows straight from SQLite with the standard library (it does not import
scrapingstore), matches them to tests/fixtures/oxylabs_sandbox/expected.json by product id,
and prints a Markdown table. With --archive it also scores the ground truth itself against
an independent record, the December 2025 CSV export kept in git:

    git show d2c1500:data/products_raw.csv > archive.csv

Run from the repository root:
    python scripts/sandbox_accuracy.py --db data/products.db [--run RUN_ID] [--archive archive.csv]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXPECTED = REPO_ROOT / "tests" / "fixtures" / "oxylabs_sandbox" / "expected.json"
FIELDS = ("id", "name", "price_minor", "currency", "availability", "categories")
STOCK = ("In Stock", "Out of Stock")


def load_run(db: Path, run_id: str | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        if run_id is None:
            row = connection.execute(
                "SELECT id FROM collectionrun ORDER BY started_at DESC, id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise SystemExit(f"{db} has no saved runs")
            run_id = str(row[0])
        else:
            matches = connection.execute(
                "SELECT id FROM collectionrun WHERE id LIKE ? || '%'", (run_id,)
            ).fetchall()
            if len(matches) != 1:
                raise SystemExit(f"run {run_id!r} matched {len(matches)} runs")
            run_id = str(matches[0][0])
        manifest = json.loads(
            connection.execute(
                "SELECT manifest_json FROM collectionrun WHERE id = ?", (run_id,)
            ).fetchone()[0]
        )
        rows = [
            json.loads(snapshot)
            for (snapshot,) in connection.execute(
                "SELECT snapshot_json FROM productobservation WHERE run_id = ? ORDER BY position",
                (run_id,),
            )
        ]
    finally:
        connection.close()
    return manifest, rows


def observed_categories(row: dict[str, Any]) -> list[str] | None:
    """The run's category list: the `categories` field when saved, else the single string."""
    if isinstance(row.get("categories"), list):
        return [str(c) for c in row["categories"]]
    category = row.get("category")
    return [str(category)] if category else None


def score(expected: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {str(r.get("source_id")): r for r in rows if r.get("source_id")}
    result: dict[str, Any] = {
        field: {"correct": 0, "wrong": 0, "unknown": 0, "missing": 0} for field in FIELDS
    }
    page_one_stock = {"correct": 0, "wrong": 0, "unknown": 0, "missing": 0}
    mismatches: list[str] = []
    for truth in expected:
        row = by_id.get(truth["id"])
        for field in FIELDS:
            bucket = result[field]
            if row is None:
                bucket["missing"] += 1
                continue
            if field == "id":
                ok = row.get("product_url") == truth["url"]
                got: Any = row.get("product_url")
                want: Any = truth["url"]
            elif field == "categories":
                got = observed_categories(row)
                want = truth["categories"]
                if got is None:
                    bucket["unknown"] += 1
                    continue
                ok = set(got) == set(want)
            elif field == "availability":
                got = row.get("availability")
                want = truth["availability"]
                if got not in STOCK:
                    bucket["unknown"] += 1
                    if truth["page"] == 1:
                        page_one_stock["unknown"] += 1
                    continue
                ok = got == want
                if truth["page"] == 1:
                    page_one_stock["correct" if ok else "wrong"] += 1
            else:
                got, want = row.get(field), truth[field]
                ok = got == want
            bucket["correct" if ok else "wrong"] += 1
            if not ok:
                mismatches.append(f"id {truth['id']} {field}: got {got!r}, expected {want!r}")
    extra = sorted(set(by_id) - {t["id"] for t in expected})
    return {
        "fields": result,
        "page_one_stock": page_one_stock,
        "mismatches": mismatches,
        "unexpected_ids": extra,
        "rows": len(rows),
    }


def score_archive(expected: list[dict[str, Any]], archive_csv: Path) -> dict[str, int]:
    """Compare the ground truth with the archive by listing position (it has no ids)."""
    with archive_csv.open(encoding="utf-8", newline="") as handle:
        archive = list(csv.DictReader(handle))[: len(expected)]

    def minor(text: str) -> int | None:
        match = re.fullmatch(r"(\d+),(\d{2}) ?€", text.strip())
        return int(match.group(1)) * 100 + int(match.group(2)) if match else None

    pairs = list(zip(expected, archive, strict=True))
    return {
        "compared": len(pairs),
        "name": sum(t["name"] == a["name"] for t, a in pairs),
        "price_minor": sum(t["price_minor"] == minor(a["price"]) for t, a in pairs),
        "availability": sum(t["availability"] == a["availability"] for t, a in pairs),
    }


def render(manifest: dict[str, Any], report: dict[str, Any], total: int) -> str:
    lines = [
        f"Run {manifest['run_id']} ({manifest.get('status')}, parser "
        f"{manifest.get('parser_version')}, started {manifest.get('started_at')}): "
        f"{report['rows']} rows saved, {total} products in the ground truth.",
        "",
        "| Field | Correct | Wrong | Unknown | Missing |",
        "|---|---|---|---|---|",
    ]
    labels = {
        "id": "ID (product URL)",
        "categories": "categories (as sets)",
        "availability": "stock",
    }
    for field in FIELDS:
        b = report["fields"][field]
        lines.append(
            f"| {labels.get(field, field)} | {b['correct']}/{total} | {b['wrong']} "
            f"| {b['unknown']} | {b['missing']} |"
        )
    p1 = report["page_one_stock"]
    page_one_total = sum(p1.values())
    lines.append(
        f"| stock, page 1 only | {p1['correct']}/{page_one_total} | {p1['wrong']} "
        f"| {p1['unknown']} | {p1['missing']} |"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--run", default=None, help="run id or prefix (default: latest)")
    parser.add_argument("--expected", type=Path, default=DEFAULT_EXPECTED)
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="print the raw report as JSON")
    parser.add_argument("--show", type=int, default=5, help="mismatches to list")
    args = parser.parse_args(argv)

    expected = json.loads(args.expected.read_text(encoding="utf-8"))["products"]
    manifest, rows = load_run(args.db, args.run)
    report = score(expected, rows)
    if args.archive:
        report["archive"] = score_archive(expected, args.archive)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(render(manifest, report, len(expected)))
    if args.archive:
        a = report["archive"]
        print(
            f"\nGround truth vs {args.archive.name} (by position, {a['compared']} rows): "
            f"names {a['name']}/{a['compared']}, prices {a['price_minor']}/{a['compared']}, "
            f"stock {a['availability']}/{a['compared']}"
        )
    if report["mismatches"]:
        shown = report["mismatches"][: args.show]
        print(f"\nFirst {len(shown)} of {len(report['mismatches'])} mismatches:")
        print("\n".join(f"- {m}" for m in shown))
    if report["unexpected_ids"]:
        print(f"\nRows not in the ground truth: {', '.join(report['unexpected_ids'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
