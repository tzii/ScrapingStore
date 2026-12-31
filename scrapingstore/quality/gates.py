"""Per-run field-coverage quality gates that turn silent parser drift into `degraded`."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from scrapingstore.ledger.models import Product


def coverage_gap(manifest: Dict[str, Any], require_pages: int = 0) -> Optional[str]:
    """Why a run cannot stand for what its source held (None when it can): it did not
    complete, or one of pages 1..require_pages has no products. Comparing with such a run
    would report its missing products as gone, and their return as new. With require_pages
    (the daily rule, as scripts/check_latest_run.py applies it) a degraded run, one whose
    data failed the quality gate, does not count either."""
    status = manifest.get("status")
    if status != "complete" and (require_pages or status != "degraded"):
        return f"run {status}"
    pages = {page.get("page"): page for page in manifest.get("pages") or []}
    for number in range(1, require_pages + 1):
        page = pages.get(number) or {}
        if page.get("status") != "success" or not page.get("products"):
            return f"page {number} has no products"
    return None


def field_coverage(products: Sequence[Product]) -> Dict[str, float]:
    """Compute fill-rate ratios (0.0–1.0) across key extracted fields."""
    total = len(products)
    if total == 0:
        return {
            "count": 0.0,
            "known_price_rate": 0.0,
            "known_availability_rate": 0.0,
            "real_image_rate": 0.0,
            "strong_identity_rate": 0.0,
            "category_rate": 0.0,
        }
    known_price = sum(1 for p in products if p.price is not None)
    known_avail = sum(1 for p in products if (p.availability or "").strip().casefold() != "unknown")
    real_img = sum(
        1 for p in products if p.image_url and not p.image_url.strip().lower().startswith("data:")
    )
    strong_id = sum(1 for p in products if p.identity_kind in ("native", "url"))
    has_cat = sum(1 for p in products if p.category)
    return {
        "count": float(total),
        "known_price_rate": round(known_price / total, 4),
        "known_availability_rate": round(known_avail / total, 4),
        "real_image_rate": round(real_img / total, 4),
        "strong_identity_rate": round(strong_id / total, 4),
        "category_rate": round(has_cat / total, 4),
    }


def _stock_source(run: Dict[str, Any]) -> str:
    config = run.get("configuration")
    return str(config.get("stock_source", "listing")) if isinstance(config, dict) else "listing"


def _recent_mean(baselines: List[Dict[str, float]], key: str) -> float:
    recent = baselines[:5]
    return round(sum(b.get(key, 0.0) for b in recent) / len(recent), 4)


def evaluate_quality_gate(
    products: Sequence[Product],
    prior_runs: Optional[Sequence[Dict[str, Any]]] = None,
    *,
    min_price_rate_drop: float = 0.25,
    min_identity_rate_drop: float = 0.25,
    absolute_price_collapse: float = 0.20,
    parser_version: Optional[str] = None,
    stock_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare a run's field coverage against rolling baselines to detect silent drift.

    Price, image and identity coverage are compared with every earlier complete run. Stock
    coverage depends on how stock was read, so it is compared only with runs that read it
    the same way: the same parser version (3.1 stops guessing stock from buttons) and the
    same stock source (listing cards or detail pages), when those are given.
    """
    metrics = field_coverage(products)
    reasons: List[str] = []

    baselines: List[Dict[str, float]] = []
    stock_baselines: List[Dict[str, float]] = []
    for run in prior_runs or ():
        if run.get("status") != "complete":
            continue
        qg = run.get("quality_gate")
        if not (isinstance(qg, dict) and isinstance(qg.get("metrics"), dict)):
            continue
        if qg["metrics"].get("count", 0) <= 0:
            continue
        baselines.append(qg["metrics"])
        same_parser = parser_version is None or run.get("parser_version") == parser_version
        same_stock = stock_source is None or _stock_source(run) == stock_source
        if same_parser and same_stock:
            stock_baselines.append(qg["metrics"])

    baseline_summary: Optional[Dict[str, Optional[float]]] = None
    if baselines and len(products) >= 5:
        baseline_summary = {
            key: _recent_mean(baselines, key)
            for key in ("known_price_rate", "real_image_rate", "strong_identity_rate")
        }
        baseline_summary["known_availability_rate"] = (
            _recent_mean(stock_baselines, "known_availability_rate") if stock_baselines else None
        )
        price_base = baseline_summary["known_price_rate"] or 0.0
        if price_base - metrics["known_price_rate"] >= min_price_rate_drop:
            reasons.append(
                f"price_selector_drift: known price rate dropped from "
                f"{price_base:.0%} to {metrics['known_price_rate']:.0%}"
            )
        id_base = baseline_summary["strong_identity_rate"] or 0.0
        if id_base - metrics["strong_identity_rate"] >= min_identity_rate_drop:
            reasons.append(
                f"identity_contract_drift: strong identity rate dropped from "
                f"{id_base:.0%} to {metrics['strong_identity_rate']:.0%}"
            )
        stock_base = baseline_summary["known_availability_rate"]
        if stock_base is not None and stock_base - metrics["known_availability_rate"] >= 0.35:
            reasons.append(
                f"availability_selector_drift: known availability dropped from "
                f"{stock_base:.0%} to {metrics['known_availability_rate']:.0%}"
            )
    elif len(products) >= 10 and metrics["known_price_rate"] < absolute_price_collapse:
        reasons.append(
            f"price_extraction_collapse: only {metrics['known_price_rate']:.0%} "
            f"of {len(products)} products have a usable price"
        )

    return {
        "passed": len(reasons) == 0,
        "status": "ok" if not reasons else "degraded",
        "metrics": metrics,
        "baseline": baseline_summary,
        "reasons": reasons,
    }
