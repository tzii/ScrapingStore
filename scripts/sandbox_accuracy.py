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
                "SELECT id FROM collectionrun ORDER BY started_at DESC, finished_at DESC, id DESC LIMIT 1"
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


def _field_matches(field: str, row: dict[str, Any], truth: dict[str, Any]) -> tuple[str, Any]:
    """Bucket one observed field: correct, wrong or unknown (stock or categories not stated)."""
    if field == "id":
        got: Any = row.get("product_url")
        return ("correct" if got == truth["url"] else "wrong"), got
    if field == "categories":
        got = observed_categories(row)
        if got is None:
            return "unknown", got
        return ("correct" if set(got) == set(truth["categories"]) else "wrong"), got
    if field == "availability":
        got = row.get("availability")
        if got not in STOCK:
            return "unknown", got
        return ("correct" if got == truth["availability"] else "wrong"), got
    got = row.get(field)
    return ("correct" if got == truth[field] else "wrong"), got


def score(expected: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Match rows to the ground truth by product id and bucket every field.

    Nothing is hidden by the matching: rows without an id, ids saved more than once and ids
    outside the ground truth are reported, and a product saved more than once counts as
    correct only if every one of its rows is.
    """
    by_id: dict[str, list[dict[str, Any]]] = {}
    unkeyed = 0
    for row in rows:
        key = row.get("source_id")
        if key:
            by_id.setdefault(str(key), []).append(row)
        else:
            unkeyed += 1
    result: dict[str, Any] = {
        field: {"correct": 0, "wrong": 0, "unknown": 0, "missing": 0} for field in FIELDS
    }
    page_one_stock = {"correct": 0, "wrong": 0, "unknown": 0, "missing": 0}
    mismatches: list[str] = []
    rank = {"correct": 0, "unknown": 1, "wrong": 2}
    for truth in expected:
        matched = by_id.get(truth["id"], [])
        for field in FIELDS:
            if not matched:
                outcome = "missing"
            else:
                outcomes = [_field_matches(field, row, truth) for row in matched]
                outcome = max((o for o, _ in outcomes), key=rank.__getitem__)
                if outcome == "wrong":
                    got = [g for o, g in outcomes if o == "wrong"][0]
                    want = truth["url"] if field == "id" else truth[field]
                    mismatches.append(f"id {truth['id']} {field}: got {got!r}, expected {want!r}")
            result[field][outcome] += 1
            if field == "availability" and truth["page"] == 1:
                page_one_stock[outcome] += 1
    expected_ids = {t["id"] for t in expected}
    return {
        "fields": result,
        "page_one_stock": page_one_stock,
        "page_one_total": sum(t["page"] == 1 for t in expected),
        "mismatches": mismatches,
        "unexpected_ids": sorted(set(by_id) - expected_ids),
        "duplicate_ids": {k: len(v) for k, v in sorted(by_id.items()) if len(v) > 1},
        "unkeyed_rows": unkeyed,
        "rows": len(rows),
    }


def exact(report: dict[str, Any], total: int, fields: tuple[str, ...] = FIELDS) -> bool:
    """True when every listed field is correct for every product and no row is unaccounted."""
    return (
        all(report["fields"][f]["correct"] == total for f in fields)
        and not report["unexpected_ids"]
        and not report["duplicate_ids"]
        and not report["unkeyed_rows"]
        and report["rows"] == total
    )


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
    lines.append(
        f"| stock, page 1 only | {p1['correct']}/{report['page_one_total']} | {p1['wrong']} "
        f"| {p1['unknown']} | {p1['missing']} |"
    )
    if report["duplicate_ids"]:
        dupes = ", ".join(f"{k} ×{n}" for k, n in report["duplicate_ids"].items())
        lines.append(f"\nIds saved more than once: {dupes}")
    if report["unkeyed_rows"]:
        lines.append(f"\nRows without a product id: {report['unkeyed_rows']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--run", default=None, help="run id or prefix (default: latest)")
    parser.add_argument("--expected", type=Path, default=DEFAULT_EXPECTED)
    parser.add_argument("--archive", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="print the raw report as JSON")
    parser.add_argument("--show", type=int, default=5, help="mismatches to list")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 unless every field of every product is correct and no row is unaccounted",
    )
    args = parser.parse_args(argv)

    expected = json.loads(args.expected.read_text(encoding="utf-8"))["products"]
    manifest, rows = load_run(args.db, args.run)
    report = score(expected, rows)
    if args.archive:
        report["archive"] = score_archive(expected, args.archive)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 1 if args.strict and not exact(report, len(expected)) else 0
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
    if args.strict and not exact(report, len(expected)):
        print("\nNot an exact match with the ground truth.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
