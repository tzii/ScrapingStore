"""The accuracy scorer must not hide missing, duplicated or unidentified rows."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List

from scripts.sandbox_accuracy import exact, render, score

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "oxylabs_sandbox"
EXPECTED: List[Dict[str, Any]] = json.loads(
    (FIXTURES / "expected.json").read_text(encoding="utf-8")
)["products"]
TOTAL = len(EXPECTED)


def _perfect_rows() -> List[Dict[str, Any]]:
    return [
        {
            "source_id": t["id"],
            "product_url": t["url"],
            "name": t["name"],
            "price_minor": t["price_minor"],
            "currency": t["currency"],
            "availability": t["availability"],
            "categories": list(t["categories"]),
        }
        for t in EXPECTED
    ]


def test_a_perfect_run_scores_every_field_exactly() -> None:
    report = score(EXPECTED, _perfect_rows())
    assert all(report["fields"][f]["correct"] == TOTAL for f in report["fields"])
    assert report["page_one_stock"]["correct"] == report["page_one_total"] == 32
    assert exact(report, TOTAL)


def test_a_missing_page_one_product_is_counted_against_page_one_stock() -> None:
    rows = _perfect_rows()
    first_page_one = next(i for i, t in enumerate(EXPECTED) if t["page"] == 1)
    del rows[first_page_one]
    report = score(EXPECTED, rows)
    assert report["page_one_stock"] == {"correct": 31, "wrong": 0, "unknown": 0, "missing": 1}
    assert "| stock, page 1 only | 31/32 | 0 | 0 | 1 |" in render({"run_id": "r"}, report, TOTAL)
    assert not exact(report, TOTAL)


def test_a_conflicting_duplicate_counts_as_wrong_and_is_reported() -> None:
    rows = _perfect_rows()
    clone = copy.deepcopy(rows[0])
    clone["name"] = "Something else"
    rows.append(clone)
    report = score(EXPECTED, rows)
    assert report["fields"]["name"]["correct"] == TOTAL - 1
    assert report["fields"]["name"]["wrong"] == 1
    assert report["duplicate_ids"] == {EXPECTED[0]["id"]: 2}
    assert not exact(report, TOTAL)


def test_an_identical_duplicate_and_a_row_without_id_still_fail_the_exact_check() -> None:
    rows = _perfect_rows()
    rows.append(copy.deepcopy(rows[1]))
    rows.append({"source_id": None, "name": "No id"})
    report = score(EXPECTED, rows)
    assert report["fields"]["name"]["correct"] == TOTAL
    assert report["duplicate_ids"] == {EXPECTED[1]["id"]: 2}
    assert report["unkeyed_rows"] == 1
    assert report["rows"] == TOTAL + 2
    assert not exact(report, TOTAL)
    text = render({"run_id": "r"}, report, TOTAL)
    assert "Ids saved more than once" in text and "Rows without a product id: 1" in text
