"""Oxylabs Sandbox E-commerce source adapter with lazy-image & genre recovery."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import List, Optional, Union
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, NavigableString, Tag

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
    shown_titles = [
        (element, text)
        for element in card.find_all("h4")
        if _rendered(element) and (text := _visible_text(element))
    ]
    if not shown_titles:
        raise ValueError("missing product title")
    names = list(dict.fromkeys(text for _, text in shown_titles))
    if len(names) > 1:
        raise ValueError("card shows more than one product title")
    name = names[0]
    price = extract_price(card)
    # The product is the one the shown titles and the card's shown header links point to:
    # the link around each title, the shown links inside it, and every shown header link,
    # taken together. Links that disagree identify no product, so the card is rejected
    # rather than given one of them.
    candidates: List[Tag] = _shown_links(card.select("a.card-header[href]"))
    for title, _ in shown_titles:
        enclosing = title.find_parent("a", href=True)
        if enclosing is not None:
            candidates.append(enclosing)
        candidates.extend(_shown_links(title.find_all("a", href=True)))
    targets = {
        urlunsplit(urlsplit(urljoin(listing_url, str(a["href"]).strip()))._replace(fragment=""))
        for a in candidates
    }
    if len(targets) > 1:
        raise ValueError("card links to more than one product")
    product_url = None
    stated_id = str(card.get("data-product-id") or "").strip() or None
    source_id = stated_id
    if targets:
        parsed = urlsplit(targets.pop())
        if parsed.scheme in ("https", "http"):
            product_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
            native = re.fullmatch(r"/products/(\d+)", parsed.path)
            # The ID in the link's path is checked against the card's own ID first, query
            # string or not: /products/1?ref=top on a card that says 99 names no product.
            if native and stated_id is not None and stated_id != native.group(1):
                raise ValueError(
                    f"card's data-product-id {stated_id} and its product link "
                    f"(ID {native.group(1)}) disagree"
                )
            if native and not parsed.query:
                source_id = native.group(1)
            if parsed.query:
                source_id = None

    # Machine-readable values are read as given; text counts only where it is shown. Each is
    # a signal of its own (an element's data-availability does not stand in for the text it
    # shows), and every stock signal on the card must agree.
    # The card's own attributes count too (only its machine-readable ones: its text is
    # everything on the card).
    stated: List[str] = [str(card.get("data-availability") or "").strip()]
    if str(card.get("itemprop") or "").strip() == "availability":
        stated.append(str(card.get("content") or "").strip())
    for el in card.select("[data-availability], .availability, [itemprop='availability']"):
        stated.extend(str(el.get(attr) or "").strip() for attr in ("data-availability", "content"))
        if _rendered(el):
            stated.append(_visible_text(el))
    values = list(dict.fromkeys(value for value in stated if value))
    raw_availability = "; ".join(values)
    if values:
        signals = {availability_signal(value) for value in values}
        definite = {verdict for verdict, _ in signals if verdict != "Unknown"}
        if len(definite) > 1:
            availability, reason = "Unknown", "conflicting availability signals"
        elif definite and all(
            verdict != "Unknown" or why == "no explicit availability signal"
            for verdict, why in signals
        ):
            availability, reason = definite.pop(), None
        else:
            availability, reason = availability_signal(raw_availability)
    else:
        # No stock field on the card. Purchase buttons are shown whether or not the item
        # is in stock, so they are not evidence: record Unknown rather than guess.
        availability, reason = "Unknown", "listing card shows no availability"
    image_url = extract_image_url(card, listing_url)
    categories = _extract_categories(card, image_url)
    rating = _extract_rating(card)

    return Product(
        name=name,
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
    r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse))\s*(?:!\s*important)?\s*(?:;|$)",
    re.IGNORECASE,
)
_NOT_RENDERED = {"template", "noscript", "script", "style", "head", "title"}


def _hides(tag: Tag) -> bool:
    """True when the markup hides this element (and so everything inside it).

    Covers the `hidden` attribute, aria-hidden="true", inline display:none or
    visibility:hidden, and content of <template>, <noscript>, <script> and the like.
    Stylesheets and classes are not evaluated, so this rules out what the HTML hides, not
    everything CSS could.
    """
    if tag.name in _NOT_RENDERED or tag.has_attr("hidden"):
        return True
    if str(tag.get("aria-hidden") or "").strip().casefold() == "true":
        return True
    return bool(_HIDING_STYLE.search(str(tag.get("style") or "")))


def _shown_links(links: List[Tag]) -> List[Tag]:
    """The links among `links` that are rendered and have a non-empty href."""
    return [a for a in links if _rendered(a) and str(a.get("href") or "").strip()]


def _rendered(element: Tag) -> bool:
    """False when the markup hides the element or one of its ancestors."""
    node: Optional[Tag] = element
    while node is not None and node.name != "[document]":
        if _hides(node):
            return False
        node = node.parent
    return True


def _visible_text(element: Tag) -> str:
    """The element's text without anything a hidden descendant (or a comment) holds."""
    parts: List[str] = []

    def walk(tag: Tag) -> None:
        for child in tag.children:
            if isinstance(child, Tag):
                if not _hides(child):
                    walk(child)
            elif type(child) is NavigableString:  # not Comment, CData, Script, Stylesheet...
                parts.append(str(child))

    walk(element)
    return " ".join(" ".join(parts).split())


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
    the markup does not hide counts as visible, and every such availability text must agree,
    in every shown product block on the page; the shown titles must all name one product.
    """
    raw_bytes = content if isinstance(content, bytes) else content.encode("utf-8")
    soup = BeautifulSoup(raw_bytes.decode("utf-8", errors="replace"), "html.parser")
    infos = [el for el in soup.select(".product-info-wrapper") if _rendered(el)]
    titles = list(
        dict.fromkeys(
            text
            for info in infos
            for el in info.select("h2.title")
            if _rendered(el) and (text := _visible_text(el))
        )
    )
    title = titles[0] if titles else None
    metas = soup.select("meta[property='og:availability']")
    meta_raw = str(metas[0].get("content") or "").strip() if len(metas) == 1 else ""
    shown = [
        text
        for info in infos
        for el in info.select("p.availability")
        if _rendered(el) and (text := _visible_text(el))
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
    if len(titles) > 1:
        return DetailAvailability(
            "Unknown", evidence or None, "detail page shows more than one product title", title
        )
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
