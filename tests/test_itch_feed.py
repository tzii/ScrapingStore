"""itch.io RSS feeds: every item parsed, checked against an independent reading of the XML."""

from __future__ import annotations

import hashlib
import html
import re
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from scrapingstore.ledger.models import Product
from scrapingstore.sources.itch import (
    DEFAULT_FEED_URL,
    NO_STOCK_REASON,
    ItchFeedAdapter,
    feed_price,
    itch_source_id,
    parse_feed,
)
from scrapingstore.sources.oxylabs import OxylabsAdapter
from scrapingstore.sources.registry import adapter_for_source

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "itch"
FEEDS = {
    "top-sellers-page-1.xml": (DEFAULT_FEED_URL, 1),
    "top-sellers-page-2.xml": (DEFAULT_FEED_URL + "?page=2", 2),
    "on-sale-page-1.xml": ("https://itch.io/games/on-sale.xml", 1),
}
HASHES = {
    "top-sellers-page-1.xml": "58b464d73fc7f93b37adf2b5f8a9c2e2ebcae9862383e80f533cd708b8d2d960",
    "top-sellers-page-2.xml": "d133dd7e7a4217b4fb4a083edf3fae6ea1bef01df5a627d97cf97b3358fc7630",
    "on-sale-page-1.xml": "ca9702a787c3b752b029747cf5d94738a278c347ea48b4fd5159eabfb5f4362d",
}


def _parsed(name: str) -> List[Product]:
    url, number = FEEDS[name]
    result = parse_feed((FIXTURES / name).read_bytes(), url, number)
    assert result.status == "success", result.errors
    return result.products


def _independent(name: str) -> List[Dict[str, Optional[str]]]:
    """Read each <item> with regular expressions only, not with the adapter's XML parser."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    items = []
    for block in re.findall(r"<item>(.*?)</item>", text, re.S):

        def field(tag: str, block: str = block) -> Optional[str]:
            match = re.search(rf"<{tag}>(.*?)</{tag}>", block, re.S)
            return html.unescape(match.group(1)).strip() if match else None

        items.append({t: field(t) for t in ("guid", "plainTitle", "price", "currency")})
    return items


def _minor(price: str) -> int:
    whole, cents = re.search(r"(\d+)\.(\d{2})", price).groups()  # type: ignore[union-attr]
    return int(whole) * 100 + int(cents)


@pytest.mark.parametrize("name", sorted(FEEDS))
def test_fixture_bytes_are_unchanged(name):
    assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == HASHES[name]


@pytest.mark.parametrize("name", sorted(FEEDS))
def test_every_item_matches_an_independent_reading(name):
    products = _parsed(name)
    truth = _independent(name)
    assert len(products) == len(truth) == 36
    for product, item in zip(products, truth, strict=True):
        creator = re.match(r"https://([^.]+)\.itch\.io/(.+)$", item["guid"] or "")
        assert creator, item["guid"]
        assert product.product_url == item["guid"]
        assert product.source_id == f"{creator.group(1)}/{creator.group(2)}"
        assert product.identity_kind == "native"
        assert product.name == item["plainTitle"]
        assert product.currency == item["currency"]
        assert product.price_status == "known"
        assert product.price_minor == _minor(item["price"] or "")
        assert product.availability == "Unknown"
        assert product.availability_reason == NO_STOCK_REASON


def test_ids_are_unique_and_pages_do_not_overlap():
    first = {p.source_key for p in _parsed("top-sellers-page-1.xml")}
    second = {p.source_key for p in _parsed("top-sellers-page-2.xml")}
    assert len(first) == len(second) == 36
    assert not first & second


def _by_name(name: str) -> Dict[str, Product]:
    return {p.name: p for p in _parsed(name)}


@pytest.mark.parametrize(
    ("feed", "game", "price_minor", "currency", "categories"),
    [
        # Regular price.
        ("top-sellers-page-1.xml", "DummyWar", 200, "USD", ["Shooter"]),
        # On sale: <price> is the price paid now; the title also carries "[20% Off]".
        ("top-sellers-page-1.xml", "Trench Engr.", 1999, "USD", ["Strategy"]),
        # Free game: the title says [Free], <price> says $0.00.
        ("top-sellers-page-1.xml", "Sorting Order", 0, "USD", ["Simulation"]),
        # <platforms> says html, the title still lists Windows/macOS/Android.
        (
            "top-sellers-page-1.xml",
            "Flopbox – Gore Ragdoll Physics Sandbox",
            499,
            "USD",
            ["Simulation"],
        ),
        # No genre token at all.
        ("top-sellers-page-1.xml", "PocketMulator", 299, "USD", None),
        # Euro price written with a trailing symbol.
        ("top-sellers-page-2.xml", "Love Protocol - Feminization", 1500, "EUR", None),
        # Pound price, on sale.
        (
            "top-sellers-page-2.xml",
            "Dead Dating - Your Gay Summer Horror Bromance",
            1750,
            "GBP",
            ["Adventure"],
        ),
        # A bracket in the game's own name is not a tag.
        ("top-sellers-page-2.xml", "14 Days With You [DEMO]", 0, "USD", ["Visual Novel"]),
        # "[0% Off]" is a discount token like any other.
        ("on-sale-page-1.xml", "Night of the Nun... aka Nun Massacre", 495, "USD", ["Survival"]),
    ],
)
def test_known_cases(feed, game, price_minor, currency, categories):
    product = _by_name(feed)[game]
    assert product.price_minor == price_minor
    assert product.currency == currency
    assert product.categories == categories
    assert product.category == (categories[0] if categories else None)


def test_a_dtd_is_refused():
    raw = b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss><channel></channel></rss>'
    result = parse_feed(raw, DEFAULT_FEED_URL, 1)
    assert result.status == "failed"
    assert "DTD" in result.errors[0]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-8-sig", "utf-32"])
def test_a_dtd_is_refused_in_any_encoding(encoding):
    text = (
        f'<?xml version="1.0" encoding="{encoding.split("-sig")[0]}"?>'
        "<!-- a comment first --><!DOCTYPE rss><rss><channel></channel></rss>"
    )
    raw = text.encode(encoding)
    if encoding in ("utf-16-le", "utf-16-be"):  # no BOM: expat must detect it from "<?"
        raw = text.replace(f' encoding="{encoding}"', ' encoding="utf-16"').encode(encoding)
    result = parse_feed(raw, DEFAULT_FEED_URL, 1)
    if encoding == "utf-32":  # expat cannot read UTF-32 at all: refused as not XML
        assert result.status == "failed" and "not XML" in result.errors[0]
        return
    assert result.status == "failed"
    assert result.errors == ["layout_unrecognized: feed declares a DTD; refused"]


def test_a_utf16_feed_without_a_dtd_is_read():
    raw = (FIXTURES / "top-sellers-page-1.xml").read_bytes().decode("utf-8")
    raw = raw.replace('encoding="UTF-8"', 'encoding="UTF-16"').replace(
        "encoding='UTF-8'", "encoding='UTF-16'"
    )
    result = parse_feed(raw.encode("utf-16"), DEFAULT_FEED_URL, 1)
    assert result.status == "success", result.errors
    assert len(result.products) == 36


def test_html_instead_of_rss_is_a_layout_failure():
    result = parse_feed(b"<html><body>Rate limited</body></html>", DEFAULT_FEED_URL, 1)
    assert result.status == "failed"
    assert result.errors[0].startswith("layout_unrecognized")


def test_a_channel_without_items_is_the_end_of_the_feed():
    raw = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
        b"<link>https://itch.io/games/top-sellers</link></channel></rss>"
    )
    result = parse_feed(raw, DEFAULT_FEED_URL + "?page=99", 99)
    assert result.status == "empty" and result.source_end


@pytest.mark.parametrize(
    ("link", "accepted"),
    [
        ("https://itch.io/games/top-sellers", True),
        ("https://itch.io/games/top-sellers/", True),
        ("https://itch.io/games/on-sale", False),
        ("https://example.test/games/top-sellers", False),
        (None, False),
    ],
)
def test_a_feed_must_be_the_one_that_was_asked_for(link, accepted):
    """Sixth review: the on-sale feed served for top-sellers page 1 was saved as top sellers
    (complete, 71 games) and the daily check passed."""
    channel = f"<link>{link}</link>" if link else ""
    raw = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    raw = raw.replace(b"<link>https://itch.io/games/top-sellers</link>", channel.encode(), 1)
    result = parse_feed(raw, DEFAULT_FEED_URL, 1)
    if accepted:
        assert result.status == "success" and len(result.products) == 36
    else:
        assert result.status == "failed" and not result.products
        assert result.errors[0].startswith("wrong_feed: the channel is ")
    on_sale = parse_feed((FIXTURES / "on-sale-page-1.xml").read_bytes(), DEFAULT_FEED_URL, 1)
    assert on_sale.errors == [
        "wrong_feed: the channel is https://itch.io/games/on-sale, not "
        "https://itch.io/games/top-sellers"
    ]


@pytest.mark.parametrize(
    ("price", "currency", "status"),
    [
        ("$2.00", "USD", "known"),
        ("15.00€", "EUR", "known"),
        ("2.00", "USD", "known"),
        ("$2.00", "EUR", "ambiguous"),
        ("CA$5.00", "CAD", "unsupported"),
        ("CA$5.00", "USD", "unsupported"),
        ("¥500", "JPY", "unsupported"),
        ("5.00", "CAD", "unsupported"),
        ("2.00", "", "ambiguous"),
        ("$2.00", "", "ambiguous"),
        ("2.00", "usd", "known"),
        (None, "USD", "missing"),
    ],
)
def test_feed_price_checks_the_symbol_against_the_currency(price, currency, status):
    parsed = feed_price(price, currency)
    assert parsed.status == status
    assert parsed.raw == price  # the feed's own text, never the string built to parse it
    if status != "known":
        assert parsed.value is None


def test_feed_price_never_invents_a_currency():
    assert feed_price("2.00", "").currency == ""
    assert feed_price("5.00", "CAD").currency == "CAD"
    assert feed_price("CA$5.00", "CAD").currency == "CAD"
    assert feed_price(None, "").currency == ""
    assert feed_price("2.00", "usd").currency == "USD"


def test_reparse_finds_the_adapter_from_the_run_manifest():
    assert isinstance(adapter_for_source("itch"), ItchFeedAdapter)
    assert type(adapter_for_source(None)) is OxylabsAdapter
    with pytest.raises(ValueError, match="custom-recipe"):
        adapter_for_source("custom-recipe")


def test_an_itch_run_is_reproduced_by_reparse(db_manager):
    from scrapingstore.ledger.database import HISTORY_VERSION
    from scrapingstore.sources.results import ScrapeRunResult, clean_products
    from scrapingstore.transport.archive import reparse_run

    adapter = ItchFeedAdapter()
    run = ScrapeRunResult(DEFAULT_FEED_URL, 2, "static", source_name="itch")
    for name in ("top-sellers-page-1.xml", "top-sellers-page-2.xml"):
        url, number = FEEDS[name]
        run.pages.append(adapter.parse_page((FIXTURES / name).read_bytes(), url, number))
    run.finish("page_limit")
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    db_manager.save_collection(
        products, {**run.manifest(), "history_version": HISTORY_VERSION}, raw_pages=run.raw_pages
    )

    result = reparse_run(db_manager, run.run_id, apply=True)

    assert result["reparsed_products"] == result["original_products"] == 72
    assert result["parser_diff"]["prices_changed"] == 0
    assert result["parser_diff"]["categories_changed"] == 0
    reparsed = {
        p.source_key: p.price_minor for p in db_manager.get_run_products(result["new_run_id"])
    }
    assert reparsed == {p.source_key: p.price_minor for p in products}


def _save_feed_run(db, raw: bytes, started: str) -> str:
    from datetime import datetime

    from scrapingstore.ledger.database import HISTORY_VERSION
    from scrapingstore.sources.results import ScrapeRunResult, clean_products

    run = ScrapeRunResult(
        DEFAULT_FEED_URL,
        1,
        "static",
        source_name="itch",
        started_at=datetime.fromisoformat(started),
    )
    run.pages.append(ItchFeedAdapter().parse_page(raw, DEFAULT_FEED_URL, 1))
    run.finish("page_limit")
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
    run.accepted_products = len(products)
    db.save_collection(
        products, {**run.manifest(), "history_version": HISTORY_VERSION}, raw_pages=run.raw_pages
    )
    return run.run_id


def test_a_sale_ending_is_a_price_change_that_diff_blame_and_reparse_agree_on(db_manager):
    """The evidence chain the scheduled runs will need, on a controlled change."""
    from scrapingstore.analytics.comparison import compare_observations, format_diff_summary
    from scrapingstore.transport.archive import reparse_run

    before = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    # Trench Engr. is on sale at $19.99 (20% off $24.99 in the feed); end the sale.
    assert b"<price>$19.99</price>" in before
    after = before.replace(b"<price>$19.99</price>", b"<price>$24.99</price>", 1)
    old_id = _save_feed_run(db_manager, before, "2026-12-11T07:23:00+00:00")
    new_id = _save_feed_run(db_manager, after, "2026-12-12T07:23:00+00:00")

    payload = compare_observations(
        db_manager.get_run(old_id),
        db_manager.get_run(new_id),
        db_manager.get_run_products(old_id),
        db_manager.get_run_products(new_id),
    )
    assert payload["summary"]["price_rises"] == 1
    assert payload["summary"]["price_drops"] == 0
    (change,) = payload["changes"]
    assert change["source_key"] == "itch.io:id:turkraftgames/trench-engr"
    assert change["changes"]["price"]["delta_minor"] == 500
    assert "price $19.99 -> $24.99 (+25.0%)" in format_diff_summary(payload)

    timeline = db_manager.get_product_timeline("itch.io:id:turkraftgames/trench-engr")
    assert [row["price_minor"] for row in timeline] == [1999, 2499]

    for run_id, minor in ((old_id, 1999), (new_id, 2499)):
        result = reparse_run(db_manager, run_id, apply=False)
        assert result["parser_diff"]["prices_changed"] == 0
        product = next(p for p in db_manager.get_run_products(run_id) if p.name == "Trench Engr.")
        assert product.price_minor == minor


def test_report_scope_names_the_date_range_of_the_runs_shown(db_manager, tmp_path):
    from scrapingstore.cli.app import _generate_pipeline_dashboard

    raw = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    _save_feed_run(db_manager, raw, "2026-12-11T07:23:00+00:00")
    _save_feed_run(db_manager, raw, "2026-12-25T07:23:00+00:00")
    out = tmp_path / "site" / "index.html"
    out.parent.mkdir()
    _generate_pipeline_dashboard(
        db_manager,
        str(out),
        scope="itch.io top sellers, {first} to {last} ({runs} runs)",
    )
    assert "itch.io top sellers, 2026-12-11 to 2026-12-25 (2 runs)" in out.read_text("utf-8")
    with pytest.raises(ValueError, match="unknown placeholder"):
        _generate_pipeline_dashboard(db_manager, str(out), scope="{start}")


def test_a_single_run_report_uses_the_scope_too(db_manager, tmp_path):
    from scrapingstore.cli.app import _generate_pipeline_dashboard

    raw = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    run_id = _save_feed_run(db_manager, raw, "2026-12-11T07:23:00+00:00")
    out = tmp_path / "one" / "index.html"
    out.parent.mkdir()
    _generate_pipeline_dashboard(
        db_manager, str(out), run_id=run_id, scope="itch.io top sellers on {first} ({runs} run)"
    )
    assert "itch.io top sellers on 2026-12-11 (1 run)" in out.read_text("utf-8")


# --- Seventh review: the page asked for, a page already seen, and opaque guids ---

PAGE_1 = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
PAGE_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()


@pytest.mark.parametrize(
    ("raw", "number", "error"),
    [
        (PAGE_2, 2, None),
        (PAGE_1, 1, None),
        (PAGE_2.replace(b"- Page 2 -", b"- Page 3 -", 1), 2, "page 3, not page 2"),
        (PAGE_1, 2, "page 1, not page 2"),  # page 1 again
        (PAGE_2, 1, "page 2, not page 1"),  # the two pages swapped
    ],
)
def test_a_page_must_be_the_one_that_was_asked_for(raw, number, error):
    """Seventh review: page 3 served for page 2, page 1 served twice and the two real pages
    swapped were all saved, and the daily check passed."""
    url = DEFAULT_FEED_URL + (f"?page={number}" if number > 1 else "")
    result = parse_feed(raw, url, number)
    if error is None:
        assert result.status == "success" and len(result.products) == 36
    else:
        assert result.status == "failed" and not result.products
        assert result.errors == [f"wrong_page: the channel is {error}"]


def test_a_page_of_games_already_seen_is_a_repeat_in_any_order():
    """Seventh review: page 1 served again for page 2 with two items swapped had a new
    fingerprint, so it was not taken for a repeat (36 games saved, run complete)."""
    from scrapingstore.sources.results import ScrapeRunResult
    from scrapingstore.transport.collector import BaseScraper

    items = re.findall(rb"<item>.*?</item>", PAGE_1, re.S)
    swapped = PAGE_1.replace(items[0], b"\0", 1).replace(items[1], items[0], 1)
    swapped = swapped.replace(b"\0", items[1], 1)
    swapped = swapped.replace(
        b"<title>Top selling games - itch.io", b"<title>Top selling games - Page 2 - itch.io", 1
    )
    run = ScrapeRunResult(DEFAULT_FEED_URL, 2, "static", source_name="itch")
    first = parse_feed(PAGE_1, DEFAULT_FEED_URL, 1)
    again = parse_feed(swapped, DEFAULT_FEED_URL + "?page=2", 2)
    assert again.status == "success" and again.fingerprint != first.fingerprint
    run.pages.append(first)
    seen: set[str] = set()
    assert BaseScraper.stopping_reason(run, seen, first) is None
    run.pages.append(again)
    assert BaseScraper.stopping_reason(run, seen, again) == "repeated_page"
    assert run.finish("repeated_page").status == "partial"


def _one_item(guid: str, link: Optional[str]) -> bytes:
    items = re.findall(rb"<item>.*?</item>", PAGE_1, re.S)
    item = items[0].replace(
        b"<guid>https://smilingsnailstudios.itch.io/dummy-warfare</guid>", guid.encode(), 1
    )
    real_link = b"<link>https://smilingsnailstudios.itch.io/dummy-warfare</link>"
    item = item.replace(real_link, f"<link>{link}</link>".encode() if link else b"", 1)
    head = PAGE_1[: PAGE_1.index(items[0])]
    return head + item + b"</channel></rss>"


@pytest.mark.parametrize(
    ("guid", "link", "url"),
    [
        (
            '<guid isPermaLink="false">itch-game-123</guid>',
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        (
            "<guid>itch-game-123</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        (
            "<guid>https://smilingsnailstudios.itch.io/dummy-warfare</guid>",
            None,
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        ('<guid isPermaLink="false">itch-game-123</guid>', None, None),
        (
            "<guid>https://other.itch.io/another-game</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        # Eighth review: a link with no host, a host with a space, or a second link to
        # another game passed beside an opaque guid, as ":443/game" or "bad host/game".
        ('<guid isPermaLink="false">itch-game-123</guid>', "https://:443/game", None),
        ('<guid isPermaLink="false">itch-game-123</guid>', "https://bad host/game", None),
        ('<guid isPermaLink="false">itch-game-123</guid>', "https://h.itch.io:99999/g", None),
        (
            '<guid isPermaLink="false">itch-game-123</guid>',
            "https://other.itch.io/another-game</link><link>"
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        (
            '<guid isPermaLink="false">itch-game-123</guid>',
            "https://smilingsnailstudios.itch.io/dummy-warfare</link><link>"
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        # Ninth review: an empty second <link>, and a guid marked as a permalink (or written
        # as an http address) that is not a valid one, make the item unusable too.
        (
            '<guid isPermaLink="false">itch-game-123</guid>',
            "https://smilingsnailstudios.itch.io/dummy-warfare</link><link>",
            None,
        ),
        (
            '<guid isPermaLink="true">https://bad host/game</guid>',
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        (
            '<guid isPermaLink="true">itch-game-123</guid>',
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        (
            "<guid>https://bad host/game</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        # Tenth review: a link and a permalink guid spelling one host two ways name one page.
        (
            "<guid>https://smilingsnailstudios.itch.io./dummy-warfare</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        (
            "<guid>https://SmilingSnailStudios.itch.io\u3002/dummy-warfare</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        (
            "<guid>https://smilingsnailstudios.itch.io:443/dummy-warfare</guid>",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
            "https://smilingsnailstudios.itch.io/dummy-warfare",
        ),
        # Eleventh review: a port written out as 0, a user name, or a backslash (which a
        # browser reads as "/") makes another page.
        (
            "<guid>https://smilingsnailstudios.itch.io/dummy-warfare</guid>",
            "https://smilingsnailstudios.itch.io:0/dummy-warfare",
            None,
        ),
        (
            "<guid>https://smilingsnailstudios.itch.io/dummy-warfare</guid>",
            "https://other.itch.io@smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
        (
            "<guid>https://smilingsnailstudios.itch.io/dummy-warfare</guid>",
            "https://other.itch.io\\@smilingsnailstudios.itch.io/dummy-warfare",
            None,
        ),
    ],
)
def test_the_game_url_is_a_web_address_from_the_link_or_a_permalink_guid(guid, link, url):
    """Seventh review: an opaque <guid isPermaLink="false"> was saved as the game URL and
    identity (url:itch-game-123), next to a valid <link>."""
    result = parse_feed(_one_item(guid, link), DEFAULT_FEED_URL, 1)
    if url is None:
        assert not result.products and result.rejected_cards == 1, result.errors
        return
    assert result.status == "success", result.errors
    (game,) = result.products
    assert game.product_url == url
    assert game.source_id == "smilingsnailstudios/dummy-warfare"


@pytest.mark.parametrize(
    ("guid", "link", "same_page"),
    [
        ("https://name@h.itch.io/g", "https://name:@h.itch.io/g", True),
        ("https://caf%C3%A9@h.itch.io/g", "https://caf\u00e9@h.itch.io/g", True),
        ("https://a%40b@h.itch.io/g", "https://a@b@h.itch.io/g", True),
        ("https://h.itch.io/g", "https://:@h.itch.io/g", True),
        ("https://h.itch.io/g", "https://@h.itch.io/g", True),
        ("https://name@h.itch.io/g", "https://other@h.itch.io/g", False),
        ("https://name@h.itch.io/g", "https://name:pw@h.itch.io/g", False),
        ("https://name@h.itch.io/g", "https://h.itch.io/g", False),
        ("https://caf%c3%a9@h.itch.io/g", "https://caf\u00e9@h.itch.io/g", False),
        # Thirteenth review: a bracket in the user name or password is written "%5B" or
        # "%5D" by a browser, while Python's urlsplit refused the address.
        ("https://user%5B1%5D@h.itch.io/g", "https://user[1]@h.itch.io/g", True),
        ("https://u:pass%5B1%5D@h.itch.io/g", "https://u:pass[1]@h.itch.io/g", True),
        ("https://u%5B@h.itch.io/g", "https://u[@h.itch.io/g", True),
        ("https://u%5D@h.itch.io/g", "https://u]@h.itch.io/g", True),
        ("https://u%5B@h.itch.io/g", "https://v[@h.itch.io/g", False),
        ("https://u@[::1]/g", "https://u@[0:0::1]/g", True),
    ],
)
def test_credentials_compare_as_a_browser_writes_them_back(guid, link, same_page):
    """Twelfth review: "name:@" and "name@", or "caf\u00e9@" and "caf%C3%A9@", are written
    back alike by a browser, yet made the item unusable."""
    result = parse_feed(_one_item(f"<guid>{guid}</guid>", link), DEFAULT_FEED_URL, 1)
    if not same_page:
        assert not result.products and result.rejected_cards == 1, result.errors
        return
    assert result.status == "success", result.errors
    (game,) = result.products
    assert game.product_url == link


@pytest.mark.parametrize(
    ("link", "source_id"),
    [
        # Ninth review: an IPv4 address out of range was accepted as a host, while a host
        # written in Unicode, or ending in a dot, was refused.
        ("https://999.999.999.999/game", None),
        ("https://games.256/game", None),
        ("https://0x7f.0.0.1/game", None),
        ("https://smilingsnailstudios.itch.io../dummy-warfare", None),
        ("https://1.2.3.4/game", "1.2.3.4/game"),
        ("https://caf\u00e9.itch.io/dummy-warfare", "xn--caf-dma/dummy-warfare"),
        ("https://smilingsnailstudios.itch.io./dummy-warfare", "smilingsnailstudios/dummy-warfare"),
        # Tenth review: hosts Chromium refuses (a joiner out of place, a leading combining
        # mark) were accepted, and an ideographic full stop as the root dot was refused.
        ("https://a\u200db.itch.io/game", None),
        ("https://\u0301a.itch.io/game", None),
        ("https://xn--a.itch.io/game", "xn--a/game"),
        ("https://caf\u00e9.itch.io\u3002/dummy-warfare", "xn--caf-dma/dummy-warfare"),
        ("https://xn--caf-dma.itch.io/dummy-warfare", "xn--caf-dma/dummy-warfare"),
        ("https://CAF\u00c9.itch.io/dummy-warfare", "xn--caf-dma/dummy-warfare"),
        # Eleventh review: hosts Chromium accepts (an emoji, "_" in a Unicode label) were
        # refused.
        ("https://\U0001f3ae.itch.io/dummy-warfare", "xn--fl8h/dummy-warfare"),
        ("https://caf\u00e9_games.itch.io/dummy-warfare", "xn--caf_games-d4a/dummy-warfare"),
        (
            "https://smilingsnailstudios.itch.io:443/dummy-warfare",
            "smilingsnailstudios/dummy-warfare",
        ),
        ("https://other.itch.io\\@smilingsnailstudios.itch.io/dummy-warfare", None),
        # Twelfth review: emoji newer than Python's Unicode data were refused for want of a
        # bidi direction, and so was a backslash in the query or fragment, where a browser
        # keeps it; one in the path is still refused. A right-to-left label keeps the rule.
        ("https://\U0001fae9.itch.io/g", "xn--b39h/g"),
        ("https://\U0001fabe.itch.io/g", "xn--219h/g"),
        ("https://studio.itch.io/g?q=a\\b", "studio/g"),
        ("https://studio.itch.io/g#tab\\one", "studio/g"),
        ("https://studio.itch.io/g\\h", None),
        ("https://\u05d0\u05d1.itch.io/g", "xn--4dbc/g"),
        ("https://a\u05d0.itch.io/g", None),
    ],
)
def test_a_game_host_is_a_valid_name_or_address(link, source_id):
    result = parse_feed(
        _one_item('<guid isPermaLink="false">itch-game-123</guid>', link), DEFAULT_FEED_URL, 1
    )
    if source_id is None:
        assert not result.products and result.rejected_cards == 1, result.errors
        return
    assert result.status == "success", result.errors
    (game,) = result.products
    assert (game.product_url, game.source_id) == (link, source_id)


@pytest.mark.parametrize(
    "spellings",
    [
        (
            "https://caf\u00e9.itch.io/g",
            "https://xn--caf-dma.itch.io/g",
            "https://CAF\u00c9.itch.io/g",
        ),
        ("https://studio.itch.io:443/g", "https://studio.itch.io/g", "http://studio.itch.io:80/g"),
        ("https://studio\u3002itch.io/g", "https://studio.itch.io./g", "https://STUDIO.itch.io/g"),
        ("https://name:@studio.itch.io/g", "https://studio.itch.io/g"),
        ("https://user[1]@studio.itch.io/g", "https://studio.itch.io/g"),
    ],
)
def test_every_spelling_of_one_game_has_one_id(spellings):
    """Twelfth review: a feed that wrote one game's host as "caf\u00e9" one day and as
    "xn--caf-dma" the next (or with ":443", or "\u3002" between labels) made it two games:
    one new, one missing."""
    ids = {itch_source_id(url) for url in spellings}
    assert len(ids) == 1 and None not in ids, ids
