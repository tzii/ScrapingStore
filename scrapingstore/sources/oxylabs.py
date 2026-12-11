"""Oxylabs Sandbox E-commerce source adapter with lazy-image & genre recovery."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import List, Optional, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

from scrapingstore import PARSER_VERSION
from scrapingstore.ledger.models import Product
from scrapingstore.sources.base import (
    ParsedPrice,
    availability_signal,
    default_page_url,
    extract_image_url,
    infer_genre_from_image_url,
    parse_price,
)
from scrapingstore.sources.results import PageResult

CARD_SELECTOR = "div.product-card"
EMPTY_TEXT = "Sorry there are no products in the list."
READY_SELECTOR = CARD_SELECTOR + ", [data-empty='true']"


def extract_price(card: Tag) -> ParsedPrice:
    for selector in (
        "[data-current-price]",
        "[itemprop='price']",
        ".current-price",
        ".price-wrapper",
        ".price",
    ):
        elements = card.select(selector)
        if elements:
            if len(elements) != 1:
                return ParsedPrice(
                    None,
                    " | ".join(e.get_text(" ", strip=True) for e in elements),
                    "ambiguous",
                )
            element = elements[0]
            raw = (
                element.get("data-current-price")
                or element.get("content")
                or element.get_text(" ", strip=True)
            )
            return parse_price(str(raw))
    return ParsedPrice(None, None, "missing")


def _extract_categories(card: Tag, image_url: Optional[str]) -> Optional[List[str]]:
    """Every category tag on the card, in order; the image-path genre only as a fallback."""
    if card.get("data-category"):
        raw = str(card.get("data-category")).strip()
        if raw:
            return [raw]
    cat_el = card.select_one("[data-category], .category, .genre, .category-wrapper")
    if cat_el:
        if cat_el.get("data-category"):
            return [str(cat_el.get("data-category")).strip()]
        # The sandbox renders each tag as its own child element: <p class="category">
        # <span>Action</span><span>Platformer</span></p>. Joining their text would turn
        # three tags into one ("Action Platformer").
        tags = [
            child.get_text(" ", strip=True)
            for child in cat_el.find_all(True, recursive=False)
            if child.name not in ("style", "script") and child.get_text(strip=True)
        ]
        if tags:
            return tags
        raw = cat_el.get_text(" ", strip=True)
        if raw:
            return [raw]
    genre = infer_genre_from_image_url(image_url)
    return [genre] if genre else None


def _extract_rating(card: Tag) -> Optional[float]:
    raw_attr = card.get("data-rating")
    raw: Optional[str] = str(raw_attr).strip() if raw_attr is not None else None
    if not raw:
        rating_el = card.select_one("[data-rating], [itemprop='ratingValue'], .rating-value")
        if rating_el:
            raw = str(
                rating_el.get("data-rating")
                or rating_el.get("content")
                or rating_el.get_text(" ", strip=True)
            ).strip()
    if raw:
        match = re.search(r"(\d+(?:\.\d+)?)", raw)
        if match:
            try:
                val = float(match.group(1))
                if 0.0 <= val <= 5.0:
                    return val
            except ValueError:
                pass
    return None


def parse_card(card: Tag, listing_url: str) -> Product:
    title = card.find("h4")
    if title is None or not title.get_text(strip=True):
        raise ValueError("missing product title")
    price = extract_price(card)
    link = card.select_one("a.card-header[href]") or title.find_parent("a", href=True)
    product_url = None
    source_id = card.get("data-product-id")
    if link and link.get("href"):
        parsed = urlsplit(urljoin(listing_url, str(link["href"])))
        if parsed.scheme in ("https", "http"):
            product_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
            native = re.fullmatch(r"/products/(\d+)", parsed.path)
            if native and not parsed.query:
                source_id = source_id or native.group(1)
            if parsed.query:
                source_id = None

    availability_element = card.select_one(
        "[data-availability], .availability, [itemprop='availability']"
    )
    if availability_element:
        raw_availability = str(
            availability_element.get("data-availability")
            or availability_element.get("content")
            or availability_element.get_text(" ", strip=True)
        )
        availability, reason = availability_signal(raw_availability)
    else:
        # No stock field on the card. Purchase buttons are shown whether or not the item
        # is in stock, so they are not evidence: record Unknown rather than guess.
        raw_availability = ""
        availability, reason = "Unknown", "listing card shows no availability"
    image_url = extract_image_url(card, listing_url)
    categories = _extract_categories(card, image_url)
    rating = _extract_rating(card)

    return Product(
        name=title.get_text(" ", strip=True),
        price=price.value,
        price_raw=price.raw,
        price_status=price.status,
        currency=price.currency,
        availability=availability,
        availability_raw=raw_availability or None,
        availability_reason=reason,
        source_url=listing_url,
        source_id=str(source_id) if source_id else None,
        product_url=product_url,
        image_url=image_url,
        category=categories[0] if categories else None,
        categories=categories,
        rating=rating,
        parser_version=PARSER_VERSION,
    )


def parse_page(content: Union[str, bytes], url: str, number: int) -> PageResult:
    raw_bytes = content if isinstance(content, bytes) else content.encode("utf-8")
    soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "html.parser")
    cards = soup.select(CARD_SELECTOR)
    next_link = soup.select_one("a[rel~='next']")
    end = bool(next_link and next_link.get("aria-disabled") == "true")
    empty = bool(soup.select_one("[data-empty='true']")) or EMPTY_TEXT in soup.get_text(
        " ", strip=True
    )
    result = PageResult(number, url, source_end=end or (not cards and empty))
    result.set_raw_html(raw_bytes)
    if not cards:
        result.status = "empty" if empty else "failed"
        if not empty:
            result.errors.append("layout_unrecognized: no product cards or confirmed empty state")
        return result
    for index, card in enumerate(cards):
        try:
            result.products.append(parse_card(card, url))
        except (ValueError, TypeError) as exc:
            result.errors.append(f"card {index + 1}: {exc}")
            result.rejected_cards += 1
    result.status = (
        "partial" if result.errors and result.products else "failed" if result.errors else "success"
    )
    evidence = [(p.source_id, p.product_url, p.name, p.price_raw) for p in result.products]
    if evidence:
        result.fingerprint = hashlib.sha256(
            json.dumps(evidence, sort_keys=True).encode()
        ).hexdigest()
    return result


_SCHEMA_AVAILABILITY = {"instock": "In Stock", "outofstock": "Out of Stock"}
_HIDING_STYLE = re.compile(
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\s*(?:!important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_NOT_RENDERED = {"template", "noscript", "script", "style", "head", "title"}


def _rendered(element: Tag) -> bool:
    """False when the markup itself hides the element or one of its ancestors.

    Covers the `hidden` attribute, aria-hidden="true", inline display:none or
    visibility:hidden, and content inside <template>/<noscript>. Stylesheets and classes are
    not evaluated, so this rules out what the HTML hides, not everything CSS could.
    """
    node: Optional[Tag] = element
    while node is not None and node.name != "[document]":
        if node.name in _NOT_RENDERED or node.has_attr("hidden"):
            return False
        if str(node.get("aria-hidden") or "").strip().casefold() == "true":
            return False
        if _HIDING_STYLE.search(str(node.get("style") or "")):
            return False
        node = node.parent
    return True


@dataclass(frozen=True)
class DetailAvailability:
    """Stock read from a product's own detail page."""

    availability: str
    raw: Optional[str]
    reason: Optional[str]
    title: Optional[str]


def parse_detail_availability(content: Union[str, bytes]) -> DetailAvailability:
    """Read stock from a sandbox detail page.

    The page states it twice: machine-readable in <meta property="og:availability"
    content="InStock|OutOfStock"> and as visible text in <p class="availability">. Both
    must be present and agree; anything else is Unknown with the reason recorded. Only text
    the markup does not hide counts as visible, and every such availability text must agree.
    """
    raw_bytes = content if isinstance(content, bytes) else content.encode("utf-8")
    soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "html.parser")
    info = soup.select_one(".product-info-wrapper")
    titles = [el for el in info.select("h2.title") if _rendered(el)] if info else []
    title = titles[0].get_text(" ", strip=True) if titles else None
    metas = soup.select("meta[property='og:availability']")
    meta_raw = str(metas[0].get("content") or "").strip() if len(metas) == 1 else ""
    shown = [
        text
        for el in (info.select("p.availability") if info else [])
        if _rendered(el) and (text := el.get_text(" ", strip=True))
    ]
    visible_raw = "; ".join(dict.fromkeys(shown))
    evidence = "; ".join(
        part
        for part in (
            f"og:availability={meta_raw}" if meta_raw else "",
            f"text={visible_raw}" if visible_raw else "",
        )
        if part
    )
    from_meta = _SCHEMA_AVAILABILITY.get(meta_raw.casefold())
    from_text = {availability_signal(text)[0] for text in shown}
    if from_meta is None:
        return DetailAvailability(
            "Unknown", evidence or None, "detail page has no og:availability", title
        )
    if not visible_raw:
        return DetailAvailability(
            "Unknown", evidence, "detail page shows no availability text to confirm it", title
        )
    if from_text != {from_meta}:
        return DetailAvailability(
            "Unknown", evidence, "detail page availability fields disagree", title
        )
    return DetailAvailability(from_meta, evidence, None, title)


class OxylabsAdapter:
    """Default adapter for Oxylabs Sandbox E-commerce."""

    name = "oxylabs"
    ready_selector = READY_SELECTOR
    empty_text = EMPTY_TEXT

    def page_url(self, base_url: str, number: int) -> str:
        return default_page_url(base_url, number)

    def parse_page(self, content: Union[str, bytes], url: str, number: int) -> PageResult:
        return parse_page(content, url, number)

    def parse_detail_availability(self, content: Union[str, bytes]) -> DetailAvailability:
        return parse_detail_availability(content)
