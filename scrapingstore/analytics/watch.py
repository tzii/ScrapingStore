"""Confirm local watch rules against a directional comparison of saved observations."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from scrapingstore.analytics.comparison import compare_observations
from scrapingstore.io_utils import as_utc
from scrapingstore.ledger.models import Product
from scrapingstore.quality.gates import coverage_gap
from scrapingstore.sources.base import availability_signal
from scrapingstore.sources.itch import product_page_key as itch_page_key

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _product_page_key(value: str | None, source_name: str = "") -> tuple[str | int, ...] | None:
    """Only the itch feed establishes that fragments don't identify variants."""
    if not value:
        return None
    if source_name == "itch":
        return itch_page_key(value)
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        return None
    if (
        url.scheme not in ("http", "https")
        or not host
        or url.username is not None
        or "\\" in url.netloc
        or any(c.isspace() for c in host)
    ):
        return None
    if port is None:
        port = 443 if url.scheme == "https" else 80
    return url.scheme, host, port, url.path or "/", url.query, url.fragment


class Watch(BaseModel):
    """One exact identity or title glob, with independent price and stock switches."""

    model_config = ConfigDict(
        extra="forbid", strict=True, str_strip_whitespace=True, str_min_length=1
    )

    source_key: str | None = None
    source_id: str | None = None
    product_url: str | None = None
    title: str | None = None
    price_drop: bool = True
    target_minor: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    min_drop_percent: int = Field(default=0, ge=0, le=100)
    restock: bool = False

    @model_validator(mode="after")
    def check_rule(self) -> Watch:
        if (
            sum(bool(v) for v in (self.source_key, self.source_id, self.product_url, self.title))
            != 1
        ):
            raise ValueError("choose exactly one of source_key, source_id, product_url or title")
        if self.product_url and not _product_page_key(self.product_url):
            raise ValueError("product_url must be an absolute HTTP(S) URL without credentials")
        if self.target_minor is not None and not self.currency:
            raise ValueError("target_minor requires a currency such as EUR")
        if not self.price_drop and (self.currency or self.min_drop_percent or not self.restock):
            raise ValueError("a stock-only rule needs restock = true and no price filters")
        return self

    def matches(self, product: Product, source_name: str = "") -> bool:
        if self.title:
            return fnmatchcase(product.name.casefold(), self.title.casefold())
        if self.product_url:
            selected = _product_page_key(self.product_url, source_name)
            return selected is not None and selected == _product_page_key(
                product.product_url, source_name
            )
        if self.source_id:
            return self.source_id == product.source_id
        return self.source_key == product.source_key

    def crossed(self, old: Product, new: Product) -> bool:
        before, after = old.price_minor, new.price_minor
        if (
            not self.price_drop
            or before is None
            or after is None
            or old.price_status != "known"
            or new.price_status != "known"
            or not old.currency
            or old.currency != new.currency
            or (self.currency and self.currency != new.currency)
            or after >= before
        ):
            return False
        if self.target_minor is not None and not (after <= self.target_minor < before):
            return False
        # Compare integers. A displayed, rounded percentage can overstate the actual discount.
        return (before - after) * 100 >= before * self.min_drop_percent


def read_watchlist(path: Path) -> list[Watch]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read watchlist {path}: {exc}") from exc
    rows = data.get("watch")
    if set(data) != {"watch"} or not isinstance(rows, list) or not rows:
        raise ValueError("Expected one or more [[watch]] tables and no other top-level keys")
    rules = []
    for number, row in enumerate(rows, start=1):
        try:
            rules.append(Watch.model_validate(row))
        except ValidationError as exc:
            error = exc.errors()[0]
            field = ".".join(map(str, error["loc"]))
            location = f"watch #{number} {field}".strip()
            raise ValueError(f"Invalid {location}: {error['msg']}") from exc
    return rules


@dataclass(frozen=True)
class Alert:
    kind: str
    source_key: str
    name: str
    old_run_id: str
    new_run_id: str
    before_minor: int | None
    after_minor: int | None
    before_currency: str
    after_currency: str
    before_stock: str
    after_stock: str
    product_url: str | None = None

    @property
    def transition(self) -> str:
        if self.kind == "restock":
            return f"{self.before_stock} → {self.after_stock}"
        return (
            f"{_money(self.before_minor, self.before_currency)} → "
            f"{_money(self.after_minor, self.after_currency)}"
        )


def _money(minor: int | None, currency: str) -> str:
    if minor is None:
        return "Unknown"
    return f"{minor // 100}.{minor % 100:02d} {currency}"


def _validate_coverage(run: dict[str, Any], requested: int | None) -> None:
    """Check the saved evidence independently of the summary's 'complete' label."""
    details = run.get("detail_pages", {})
    if (
        run.get("stop_reason", "page_limit") not in ("page_limit", "source_end")
        or run.get("pages_failed")
        or run.get("pages_partial")
        or run.get("errors")
        or run.get("degraded_reasons")
        or not isinstance(details, dict)
        or details.get("failed")
        or not isinstance(run.get("configuration", {}), dict)
    ):
        raise ValueError("Incomplete or invalid collection evidence")

    # Older, non-feed ledgers may only have a summary. When page evidence
    # exists, ignore speculative requests after the confirmed source end.
    covered: list[dict[str, Any]] = []
    if "pages" in run:
        pages = run["pages"]
        if not isinstance(pages, list) or not all(isinstance(p, dict) for p in pages):
            raise ValueError("Invalid collection pages")
        if any(
            type(page.get(flag, False)) is not bool
            for page in pages
            for flag in ("source_end", "outside_scope")
        ):
            raise ValueError("Invalid collection page flags")
        covered = [p for p in pages if not p.get("outside_scope")]
        if not covered or any(
            page.get("status") not in ("success", "empty")
            or page.get("errors")
            or type(page.get("page")) is not int
            or type(page.get("products")) is not int
            or page["products"] < 0
            or (page["status"] == "empty") != (page["products"] == 0)
            for page in covered
        ):
            raise ValueError("Incomplete collection pages")
        if sum(page["products"] for page in covered) < run["products_accepted"]:
            raise ValueError("Too few products on the saved pages")
        covered.sort(key=lambda p: p["page"])
        if any(page["page"] != i for i, page in enumerate(covered, 1)):
            raise ValueError("Missing or repeated collection pages")
        if (requested and len(covered) > requested) or any(
            p.get("source_end") for p in covered[:-1]
        ):
            raise ValueError("Collection pages exceed the requested scope or confirmed source end")
        if requested and len(covered) < requested and not covered[-1].get("source_end"):
            raise ValueError(f"Incomplete collection coverage: page {len(covered) + 1} missing")
    if run["source_name"] == "itch" and (
        gap := coverage_gap({**run, "pages": covered}, requested or 0)
    ):
        raise ValueError(f"Incomplete feed coverage: {gap}")


def _validate_pair(old: dict[str, Any], new: dict[str, Any]) -> None:
    for run in (old, new):
        scope = run.get("scope")
        if (
            run.get("status") != "complete"
            or not isinstance(run.get("quality_gate"), dict)
            or run["quality_gate"].get("passed") is not True
            or type(run.get("products_accepted")) is not int
            or run["products_accepted"] <= 0
            or not run.get("run_id")
            or not run.get("source_name")
            or not run.get("source_url")
            or not isinstance(scope, dict)
            or "requested_pages" not in scope
        ):
            raise ValueError(
                "Watch needs two complete runs with accepted products, scope and a passing quality gate"
            )
        requested = scope["requested_pages"]
        if requested is not None and (type(requested) is not int or requested < 1):
            raise ValueError("Invalid collection scope")
        _validate_coverage(run, requested)
    if any(old.get(key) != new.get(key) for key in ("source_name", "source_url", "scope")):
        raise ValueError("Watch needs runs from the same source and collection scope")
    try:
        start, end = (
            as_utc(datetime.fromisoformat(str(run.get("started_at")).replace("Z", "+00:00")))
            for run in (old, new)
        )
    except ValueError as exc:
        raise ValueError("Watch needs dated runs") from exc
    if old["run_id"] == new["run_id"] or start >= end:
        raise ValueError("Give two different runs in chronological order, older first")


def _confirmed_stock(product: Product) -> bool:
    # Older parsers could infer stock from buttons or forward-looking text.
    text = product.availability_raw
    if not text:
        return True
    if text.startswith("og:availability="):
        # The detail parser saves two independent signals in this format.
        metadata, separator, text = text.removeprefix("og:availability=").partition("; text=")
        if not separator or availability_signal(metadata)[0] != product.availability:
            return False
    return availability_signal(text)[0] == product.availability


def confirmed_alerts(
    old_run: dict[str, Any],
    new_run: dict[str, Any],
    old_products: list[Product],
    new_products: list[Product],
    rules: list[Watch],
) -> list[Alert]:
    """Only matched stable identities from diff are candidates. Never join on a title."""
    _validate_pair(old_run, new_run)
    before = {p.source_key: p for p in old_products}
    after = {p.source_key: p for p in new_products}
    if any(
        len(index) != len(products) or len(index) != run["products_accepted"]
        for index, products, run in (
            (before, old_products, old_run),
            (after, new_products, new_run),
        )
    ):
        raise ValueError("Saved observations do not match the accepted product counts")
    diff = compare_observations(old_run, new_run, old_products, new_products)
    stock_sources = [
        (run.get("configuration") or {}).get("stock_source", "listing")
        for run in (old_run, new_run)
    ]
    source_name = new_run["source_name"]
    alerts = []
    for change in diff["changes"]:
        key = change["source_key"]
        old, new = before[key], after[key]
        # A store can reuse a parent ID for several variants. Conflicting
        # product links make the pair ambiguous even under an exact ID rule.
        old_page = _product_page_key(old.product_url, source_name)
        new_page = _product_page_key(new.product_url, source_name)
        if old_page and new_page and old_page != new_page:
            continue
        matching = [rule for rule in rules if rule.matches(new, source_name)]
        drop = any(rule.crossed(old, new) for rule in matching)
        restock = (
            old.availability == "Out of Stock"
            and new.availability == "In Stock"
            and old.parser_version == new.parser_version
            and _confirmed_stock(old)
            and _confirmed_stock(new)
            and stock_sources[0] == stock_sources[1]
            and any(rule.restock for rule in matching)
        )
        for kind, confirmed in (("price_drop", drop), ("restock", restock)):
            if confirmed:
                alerts.append(
                    Alert(
                        kind=kind,
                        source_key=key,
                        name=new.name,
                        old_run_id=old_run["run_id"],
                        new_run_id=new_run["run_id"],
                        before_minor=old.price_minor,
                        after_minor=new.price_minor,
                        before_currency=old.currency,
                        after_currency=new.currency,
                        before_stock=old.availability,
                        after_stock=new.availability,
                        product_url=new.product_url if new_page else None,
                    )
                )
    return alerts
