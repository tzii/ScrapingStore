"""Daily control on a source that never changes: the sandbox must look identical every day.

sandbox.oxylabs.io is static, so two collections a day apart must agree on every price and
every stock value, and each must match the committed ground truth exactly. A difference
means the collector, not the store, changed: this is the check that a change reported for
a real source is real.

Reads the SQLite ledger with the standard library only (it does not import scrapingstore):

    python scripts/sandbox_control.py --db collected/sandbox/data/products.db \\
        [--summary "$GITHUB_STEP_SUMMARY"]

Exit status: 0 when the latest run is complete and matches the ground truth exactly and,
if there is an earlier run, that run is complete and exact too and the two agree on every
product (name, price, currency, stock, URL, categories); 1 otherwise.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("sandbox_accuracy", HERE / "sandbox_accuracy.py")
assert _spec is not None and _spec.loader is not None
accuracy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(accuracy)

COMPARED = ("name", "price_minor", "currency", "availability", "product_url")


def collected_runs(db: Path) -> List[Tuple[str, Dict[str, Any]]]:
    """Runs that fetched the site, oldest first (reparsed copies of a run are left out)."""
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT id, manifest_json FROM collectionrun "
            "WHERE scraper_type != 'archive_reparse' ORDER BY started_at, id"
        ).fetchall()
    finally:
        connection.close()
    return [(str(run_id), json.loads(manifest)) for run_id, manifest in rows]


def by_product(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    keyed: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        keyed.setdefault(str(row.get("source_id")), row)
    return keyed


def compare(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> Dict[str, Any]:
    before, after = by_product(old), by_product(new)
    changes: Dict[str, List[str]] = {field: [] for field in (*COMPARED, "categories")}
    for key in sorted(before.keys() & after.keys(), key=lambda k: (len(k), k)):
        a, b = before[key], after[key]
        for field in COMPARED:
            if a.get(field) != b.get(field):
                changes[field].append(f"id {key}: {a.get(field)!r} -> {b.get(field)!r}")
        if set(accuracy.observed_categories(a) or []) != set(accuracy.observed_categories(b) or []):
            changes["categories"].append(f"id {key}")
    return {
        "matched": len(before.keys() & after.keys()),
        "only_before": sorted(before.keys() - after.keys()),
        "only_after": sorted(after.keys() - before.keys()),
        "changes": changes,
    }


def _parsed_all_once(manifest: Dict[str, Any], expected: int) -> bool:
    """The run parsed exactly the sandbox's products: a repeated card (even one that was
    dropped as a duplicate) means the source looked different."""
    return manifest.get("products_parsed") == expected


def _started(manifest: Dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(manifest["started_at"]).replace("Z", "+00:00"))


def control(db: Path, expected_path: Path) -> Tuple[bool, str]:
    expected = json.loads(expected_path.read_text(encoding="utf-8"))["products"]
    runs = collected_runs(db)
    if not runs:
        return False, f"{db} has no collected runs."
    latest_id, latest = runs[-1]
    _, rows = accuracy.load_run(db, latest_id)
    report = accuracy.score(expected, rows)
    exact = accuracy.exact(report, len(expected))
    lines = [
        "## Sandbox control",
        "",
        f"Latest run `{latest_id[:8]}` ({latest.get('status')}, started "
        f"{latest.get('started_at')}), checked against the ground truth:",
        "",
        accuracy.render(latest, report, len(expected)),
        "",
    ]
    parsed_ok = _parsed_all_once(latest, len(expected))
    ok = exact and latest.get("status") == "complete" and parsed_ok
    if not exact:
        lines.append("**Not an exact match with the ground truth.**")
        lines.extend(f"- {m}" for m in report["mismatches"][:10])
    if latest.get("status") != "complete":
        lines.append(f"**The run is {latest.get('status')}, not complete.**")
    if not parsed_ok:
        lines.append(
            f"**The run parsed {latest.get('products_parsed')} product cards; the sandbox "
            f"shows {len(expected)}, each once.**"
        )

    if len(runs) < 2:
        lines.append("No earlier run yet, so there is nothing to compare it with.")
        return ok, "\n".join(lines)

    previous_id, previous = runs[-2]
    _, previous_rows = accuracy.load_run(db, previous_id)
    previous_report = accuracy.score(expected, previous_rows)
    previous_ok = (
        accuracy.exact(previous_report, len(expected))
        and previous.get("status") == "complete"
        and _parsed_all_once(previous, len(expected))
    )
    diff = compare(previous_rows, rows)
    gap = (_started(latest) - _started(previous)).total_seconds()
    gap_text = f"{gap / 3600:.1f} hours" if gap >= 3600 else f"{gap / 60:.0f} minutes"
    counts = {field: len(found) for field, found in diff["changes"].items()}
    lines += [
        "",
        f"Compared with run `{previous_id[:8]}` (started {previous.get('started_at')}, "
        f"{gap_text} earlier): {diff['matched']} products in both.",
        "",
        "| Field | Changes |",
        "|---|---|",
        *(f"| {field} | {count} |" for field, count in counts.items()),
        f"| only in the earlier run | {len(diff['only_before'])} |",
        f"| only in the latest run | {len(diff['only_after'])} |",
    ]
    stable = (
        not any(counts.values())
        and not diff["only_before"]
        and not diff["only_after"]
        and diff["matched"] == len(expected)
    )
    if not stable:
        lines.append("")
        lines.append("**The sandbox looked different between the two runs:**")
        for field, found in diff["changes"].items():
            lines.extend(f"- {field}: {item}" for item in found[:10])
    if not previous_ok:
        lines.append("")
        lines.append(
            f"**The earlier run `{previous_id[:8]}` ({previous.get('status')}) is not a complete, "
            "exact match with the ground truth, so this pair shows nothing about stability.**"
        )
        lines.extend(f"- {m}" for m in previous_report["mismatches"][:10])
    return ok and stable and previous_ok, "\n".join(lines)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--expected", type=Path, default=accuracy.DEFAULT_EXPECTED)
    parser.add_argument("--summary", type=Path, default=None, help="append Markdown here too")
    args = parser.parse_args(argv)
    ok, text = control(args.db, args.expected)
    print(text)
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
