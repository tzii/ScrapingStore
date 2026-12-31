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
from scrapingstore.sources.base import PURCHASE_PHRASE, availability_signal

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _product_link(value: str | None) -> str | None:
    if not value:
        return None
    try:
        url = urlsplit(value)
        if url.scheme in ("http", "https") and url.hostname and not url.username:
            return value
    except ValueError:
        pass
    return None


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
        if self.product_url and not _product_link(self.product_url):
            raise ValueError("product_url must be an absolute HTTP(S) URL without credentials")
        if self.target_minor is not None and not self.currency:
            raise ValueError("target_minor requires a currency such as EUR")
        if not self.price_drop and (self.currency or self.min_drop_percent or not self.restock):
            raise ValueError("a stock-only rule needs restock = true and no price filters")
        return self

    def matches(self, product: Product) -> bool:
        if self.title:
            return fnmatchcase(product.name.casefold(), self.title.casefold())
        if self.product_url:
            return self.product_url == product.product_url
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
        # Apply the same page coverage rule as the published daily feed report.
        requested = scope["requested_pages"]
        if requested is not None and (type(requested) is not int or requested < 1):
            raise ValueError("Invalid collection scope")
        if run["source_name"] == "itch" and (gap := coverage_gap(run, requested or 0)):
            raise ValueError(f"Incomplete feed coverage: {gap}")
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


def _button_only(product: Product) -> bool:
    # Old listing parsers could infer stock from a purchase button alone.
    text = product.availability_raw or ""
    return bool(PURCHASE_PHRASE.search(text)) and availability_signal(text)[0] == "Unknown"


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
        len(index) != run["products_accepted"]
        for index, run in ((before, old_run), (after, new_run))
    ):
        raise ValueError("Saved observations do not match the accepted product counts")
    diff = compare_observations(old_run, new_run, old_products, new_products)
    stock_sources = [
        (run.get("configuration") or {}).get("stock_source", "listing")
        for run in (old_run, new_run)
    ]
    alerts = []
    for change in diff["changes"]:
        key = change["source_key"]
        old, new = before[key], after[key]
        matching = [rule for rule in rules if rule.matches(new)]
        drop = any(rule.crossed(old, new) for rule in matching)
        restock = (
            old.availability == "Out of Stock"
            and new.availability == "In Stock"
            and old.parser_version == new.parser_version
            and not _button_only(old)
            and not _button_only(new)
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
                        product_url=_product_link(new.product_url),
                    )
                )
    return alerts
