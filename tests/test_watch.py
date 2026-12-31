"""Local watchlists use saved evidence, never the latest catalog or page fetching."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from scrapingstore.analytics.watch import Watch, confirmed_alerts, read_watchlist
from scrapingstore.cli.app import _persist_collection, app
from scrapingstore.cli.watch import _unseen
from scrapingstore.ledger.database import DatabaseManager
from scrapingstore.ledger.models import Product
from scrapingstore.report.generator import render_watch_report
from scrapingstore.sources.mock_market import MockMarket


def run(day, count=1, **overrides):
    return {
        "run_id": f"saved-{day}",
        "started_at": f"2026-03-{day:02d}T12:00:00Z",
        "source_name": "store",
        "source_url": "https://shop.example/games",
        "scope": {"requested_pages": 1, "description": "first page"},
        "status": "complete",
        "quality_gate": {"passed": True},
        "products_accepted": count,
        **overrides,
    }


def product(minor=1000, stock="Unknown", sku="17", **overrides):
    return Product(
        name="Game Deluxe",
        source_id=sku,
        product_url=f"https://shop.example/games/{sku}",
        source_url="https://shop.example/games",
        price_minor=minor,
        availability=stock,
        **overrides,
    )


def compare(old, new, **options):
    return confirmed_alerts(run(1), run(2), [old], [new], [Watch(title="*deluxe", **options)])


@pytest.mark.parametrize(
    ("before", "after", "matches"),
    [
        (2001, 1500, True),
        (2001, 1499, True),
        (1500, 1499, False),
        (1700, 1501, False),
        (1500, 1500, False),
        (1000, 1501, False),
        (None, 1000, False),
        (2001, None, False),
    ],
)
def test_target_is_a_crossing_in_minor_units(before, after, matches):
    alerts = compare(product(before), product(after), target_minor=1500, currency="EUR")
    assert bool(alerts) is matches
    if matches:
        event = alerts[0]
        assert event.kind == "price_drop"
        assert event.source_key == "shop.example:id:17"
        assert (event.before_minor, event.after_minor) == (before, after)
        assert (event.old_run_id, event.new_run_id) == ("saved-1", "saved-2")
        assert event.before_currency == event.after_currency == "EUR"


def test_discount_is_exact_and_combined_filters_must_both_match():
    assert not compare(product(100000), product(80001), min_drop_percent=20)
    assert compare(product(100000), product(80000), min_drop_percent=20)
    assert compare(product(999), product(0), min_drop_percent=100, currency="EUR", target_minor=0)
    assert not compare(
        product(999), product(700), min_drop_percent=50, currency="EUR", target_minor=750
    )
    assert not compare(product(1000), product(700, currency="USD"))
    assert not compare(product(1000), product(700), currency="USD")
    assert not compare(product(1000), product(1000))


@pytest.mark.parametrize("price", [1000, 1100, None])
def test_restock_survives_unknown_unchanged_or_higher_price_and_unmet_filters(price):
    alerts = compare(
        product(1000, "Out of Stock"),
        product(price, "In Stock"),
        target_minor=1,
        currency="USD",
        min_drop_percent=80,
        restock=True,
    )
    assert [a.kind for a in alerts] == ["restock"]
    assert alerts[0].transition == "Out of Stock → In Stock"


def test_restock_needs_explicit_comparable_evidence():
    old, new = product(1000, "Out of Stock"), product(1000, "In Stock")
    assert not compare(old, new)
    assert not compare(product(), new, restock=True)
    assert not compare(old, product(), restock=True)
    assert not compare(
        old, product(1000, "In Stock", availability_raw="Add to basket"), restock=True
    )
    assert not compare(old, product(1000, "In Stock", parser_version="3.0"), restock=True)
    assert not confirmed_alerts(
        run(1),
        run(2, configuration={"stock_source": "detail"}),
        [old],
        [new],
        [Watch(title="*", restock=True)],
    )


def test_returning_listing_weak_key_and_similar_titles_cannot_be_joined():
    other = product(sku="other")
    returning = product(750, "In Stock")
    stock = [Watch(title="*", restock=True)]
    assert not confirmed_alerts(run(1), run(2, 2), [other], [returning, other], stock)
    assert not confirmed_alerts(run(1, 2), run(2), [other, returning], [other], stock)
    assert not compare(product(1000, "Out of Stock", sku="other"), returning, restock=True)
    old = product(1000, "Out of Stock")
    old.identity_kind = returning.identity_kind = "weak"
    assert not compare(old, returning, restock=True)


@pytest.mark.parametrize(
    "selector",
    [
        {"title": "gAme *"},
        {"source_id": "17"},
        {"product_url": "https://shop.example/games/17"},
        {"source_key": "shop.example:id:17"},
    ],
)
def test_match_one_product_by_selector(selector):
    rules = [Watch(**selector), Watch(**selector)]
    alerts = confirmed_alerts(run(1), run(2), [product()], [product(500)], rules)
    assert len(alerts) == 1
    assert alerts[0].transition == "10.00 EUR → 5.00 EUR"


def test_order_independent_of_rules_and_ledger_positions():
    a, b = product(1000, "Out of Stock"), product(2500, sku="99")
    c, d = product(500, "In Stock"), product(2400, sku="99")
    rules = [Watch(title="*"), Watch(source_id="17", restock=True)]
    alerts = confirmed_alerts(run(1, 2), run(2, 2), [a, b], [d, c], rules)
    assert alerts == confirmed_alerts(run(1, 2), run(2, 2), [b, a], [c, d], rules[::-1])
    assert [a.kind for a in alerts] == ["price_drop", "restock", "price_drop"]
    assert [a.source_key for a in alerts] == [a.source_key, a.source_key, b.source_key]


@pytest.mark.parametrize(
    "override",
    [
        {"status": "degraded"},
        {"status": "partial"},
        {"quality_gate": {"passed": False}},
        {"quality_gate": None},
        {"scope": {}},
        {"scope": {"requested_pages": 2}},
        {"source_name": "other"},
        {"source_url": "https://other.example"},
        {"products_accepted": 2},
        {"started_at": "2026-02-25T10:00:00Z"},
        {"started_at": None},
        {"run_id": "saved-1"},
    ],
)
def test_incomparable_or_incomplete_runs_are_refused(override):
    with pytest.raises(ValueError):
        confirmed_alerts(run(1), run(2, **override), [product()], [product(0)], [Watch(title="*")])


def test_daily_feed_needs_products_on_both_requested_pages():
    first = {"page": 1, "status": "success", "products": 1}
    options = {"source_name": "itch", "scope": {"requested_pages": 2}}
    old = run(1, pages=[first, {**first, "page": 2}], **options)
    new = run(2, pages=[first], **options)
    with pytest.raises(ValueError, match="page 2"):
        confirmed_alerts(old, new, [product()], [product(0)], [Watch(title="*")])


@pytest.mark.parametrize(
    "text",
    [
        "",
        "watch=[]",
        "[[watch]",
        "other = 1",
        "[[watch]]",
        '[[watch]]\ntitle=" "',
        '[[watch]]\ntitle="*"\nsource_id="17"',
        '[[watch]]\nproduct_url="relative"',
        '[[watch]]\ntitle="*"\nunknown=2',
        '[[watch]]\ntitle="*"\nprice_drop=false',
        '[[watch]]\ntitle="*"\nmin_drop_percent=101',
        '[[watch]]\ntitle="*"\nrestock="yes"',
        '[[watch]]\ntitle="*"\ntarget_minor=10',
        '[[watch]]\ntitle="*"\ntarget_minor=-1\ncurrency="EUR"',
        '[[watch]]\ntitle="*"\ntarget_minor=true\ncurrency="EUR"',
    ],
)
def test_malformed_watchlist_fails_before_reading_any_runs(tmp_path, text):
    path = tmp_path / "list.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="watch"):
        read_watchlist(path)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCRAPINGSTORE_HOME", str(tmp_path))
    for name in ("DATA_DIR", "DB_URL", "DB_NAME"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "watchlist.toml"
    path.write_text('[[watch]]\ntitle = "*"\nrestock = true\n', encoding="utf-8")
    return tmp_path


def save_runs():
    db = DatabaseManager()
    try:
        db.init_db()
        db.save_collection([product(1200, "Out of Stock")], run(1))
        db.save_collection([product(900, "In Stock")], run(2))
    finally:
        db.close()


def invoke(*args):
    result = CliRunner().invoke(app, ["watch", *args])
    assert result.exit_code == 0, result.output
    return result.stdout


def test_cli_repeats_are_suppressed_but_the_dashboard_retains_the_evidence(workspace):
    save_runs()
    ledger = workspace / "data/products.db"
    original = ledger.read_bytes()
    report = workspace / "dashboard.html"
    receipt = workspace / "watchlist.toml.seen.sqlite3"
    preview = invoke("--preview", "--json")
    assert not receipt.exists()
    assert preview == invoke("saved-1", "saved-2", "--json", "--report", str(report))
    events = json.loads(preview)["events"]
    assert [event["kind"] for event in events] == ["price_drop", "restock"]
    html = report.read_text(encoding="utf-8")
    assert "12.00 EUR → 9.00 EUR" in html and "Out of Stock → In Stock" in html
    assert "saved-1" in html and "saved-2" in html
    assert "shop.example:id:17" in html
    assert 'href="https://shop.example/games/17"' in html
    repeated = json.loads(invoke("--json", "--report", str(report)))
    assert repeated["events"] == [] and repeated["already_seen"] == 2
    assert report.read_text(encoding="utf-8") == html
    assert preview == invoke("--preview", "--json")
    assert ledger.read_bytes() == original


def test_cli_failed_report_does_not_consume_alerts(workspace):
    save_runs()
    with patch("scrapingstore.cli.watch.atomic_write_text", side_effect=OSError("disk full")):
        result = CliRunner().invoke(app, ["watch", "--report", "watch.html"])
    assert result.exit_code == 1 and "disk full" in result.output
    assert "2 alerts" in invoke()


def test_cli_handles_bad_input_without_replacing_files(workspace):
    rules = workspace / "watchlist.toml"
    rules.write_text('[[watch]]\nsource_id="17"\nrestok=true', encoding="utf-8")
    result = CliRunner().invoke(app, ["watch"])
    assert result.exit_code == 1 and "restok" in result.output
    assert not list(workspace.glob("*.seen.sqlite3"))


def test_html_escapes_titles_and_empty_state_is_clear():
    old, new = product(), product(500)
    new.name = '<script>alert("x")</script>'
    new.product_url = "javascript:alert(1)"
    html = render_watch_report(
        run(1), run(2), confirmed_alerts(run(1), run(2), [old], [new], [Watch(title="*")])
    )
    assert "javascript:" not in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "No confirmed changes" in render_watch_report(run(1), run(2), [])


def test_mock_market_has_real_restock_evidence_at_an_unchanged_price(workspace):
    market = MockMarket(seed=42)
    db = DatabaseManager()
    try:
        db.init_db()
        for epoch in (0, 1):
            _persist_collection(db, market.collect_epoch(epoch))
    finally:
        db.close()
    rules = workspace / "stock.toml"
    rules.write_text('[[watch]]\ntitle="*"\nprice_drop=false\nrestock=true', encoding="utf-8")
    events = json.loads(invoke("--file", str(rules), "--json"))["events"]
    assert events and all(event["kind"] == "restock" for event in events)
    assert any(event["before_minor"] == event["after_minor"] for event in events)


def test_cli_does_not_create_a_missing_ledger(workspace):
    result = CliRunner().invoke(app, ["watch"])
    assert result.exit_code == 1 and "No saved ledger" in result.output
    assert not (workspace / "data/products.db").exists()


def test_same_pair_can_deliver_a_new_event_type_after_a_rule_change(workspace):
    save_runs()
    path = workspace / "watchlist.toml"
    path.write_text('[[watch]]\nsource_id="17"\n', encoding="utf-8")
    first = json.loads(invoke("--json"))
    assert [a["kind"] for a in first["events"]] == ["price_drop"]
    path.write_text('[[watch]]\nsource_id="17"\nrestock=true\n', encoding="utf-8")
    second = json.loads(invoke("--json"))
    assert [a["kind"] for a in second["events"]] == ["restock"]


def test_fragment_selector_does_not_consume_another_shirts_receipt(workspace):
    def shirt(color, price):
        item = product(price, sku=color)
        item.name = f"{color} shirt"
        item.product_url = f"https://shop.example/shirt#variant={color}"
        return item

    db = DatabaseManager()
    try:
        db.init_db()
        for day, blue_price in [(1, 2000), (2, 1000)]:
            db.save_collection(
                [shirt("red", 2000), shirt("blue", blue_price)],
                run(day, count=2, source_name="jsonld"),
            )
    finally:
        db.close()

    def watch_color(color):
        (workspace / "watchlist.toml").write_text(
            f'[[watch]]\nproduct_url="https://shop.example/shirt#variant={color}"\n',
            encoding="utf-8",
        )
        return json.loads(invoke("--json"))

    red = watch_color("red")
    blue = watch_color("blue")
    assert red["events"] == []
    assert [event["name"] for event in blue["events"]] == ["blue shirt"]
    assert blue["already_seen"] == 0
    assert watch_color("blue")["already_seen"] == 1


def test_url_only_identity_is_matched_across_a_rename():
    old, new = product(1700, sku=None), product(950, sku=None)
    new.name = "Renamed"
    assert old.identity_kind == "url"
    alerts = confirmed_alerts(run(1), run(2), [old], [new], [Watch(title="Renam?d")])
    assert alerts[0].source_key == old.source_key


@pytest.mark.parametrize(
    "selector",
    [
        {"title": "*"},
        {"source_id": "17"},
        {"product_url": "https://shop.example/games/17?variant=standard"},
    ],
)
def test_shared_parent_id_does_not_join_different_variants(selector):
    old, new = product(1800, "Out of Stock"), product(900, "In Stock")
    old.product_url += "?variant=deluxe"
    new.product_url += "?variant=standard"
    assert old.source_key == new.source_key
    assert not confirmed_alerts(run(1), run(2), [old], [new], [Watch(**selector, restock=True)])


@pytest.mark.parametrize(
    "bad_run",
    [
        {"pages_failed": 1},
        {"pages": [{"page": 1, "status": "empty", "products": 0}]},
        {"stop_reason": "cancelled"},
        {"pages_partial": 1},
        {"errors": ["timeout"]},
        {"detail_pages": {"failed": 1}},
        {"pages": [{"page": 1, "status": "partial", "products": 1}]},
        {"pages": [{"page": 1, "status": "success", "products": 1, "errors": ["parse failure"]}]},
        {"pages": [{"page": 2, "status": "success", "products": 1}]},
        {"configuration": "corrupt"},
    ],
)
def test_complete_label_cannot_override_failed_or_missing_evidence(bad_run):
    with pytest.raises(ValueError):
        confirmed_alerts(run(1, **bad_run), run(2), [product()], [product(100)], [Watch(title="*")])


def test_confirmed_source_end_allows_short_catalog_and_ignores_speculative_requests():
    evidence = {
        "scope": {"requested_pages": 3},
        "stop_reason": "source_end",
        "pages": [
            {"page": 1, "status": "success", "products": 1, "source_end": True},
            {"page": 2, "status": "failed", "outside_scope": True},
        ],
    }
    assert confirmed_alerts(
        run(1, **evidence), run(2, **evidence), [product()], [product(100)], [Watch(title="*")]
    )


def test_detail_stock_evidence_requires_the_metadata_and_visible_text_to_agree():
    options = {"configuration": {"stock_source": "detail_pages"}}
    old = product(
        stock="Out of Stock", availability_raw="og:availability=OutOfStock; text=Sold out"
    )
    new = product(stock="In Stock", availability_raw="og:availability=InStock; text=In stock")
    rules = [Watch(title="*", restock=True)]
    assert confirmed_alerts(run(1, **options), run(2, **options), [old], [new], rules)
    new.availability_raw = "og:availability=OutOfStock; text=In stock"
    assert not confirmed_alerts(run(1, **options), run(2, **options), [old], [new], rules)


def test_duplicate_product_cannot_overwrite_the_baseline():
    with pytest.raises(ValueError, match="observations"):
        confirmed_alerts(
            run(1), run(2), [product(100), product(2000)], [product(500)], [Watch(title="*")]
        )


def test_stock_only_uses_comparable_evidence_even_when_prices_change_currency():
    events = compare(
        product(1000, "Out of Stock"), product(500, "In Stock", currency="USD"), restock=True
    )
    assert [event.kind for event in events] == ["restock"]


@pytest.mark.parametrize("raw", ["In stock soon", "Out of stock", "Notify me when back in stock"])
def test_unconfirmed_legacy_stock_text_cannot_establish_a_restock(raw):
    old = product(1000, "Out of Stock")
    new = product(900, "In Stock", availability_raw=raw)
    assert [e.kind for e in compare(old, new, restock=True)] == ["price_drop"]


@pytest.mark.parametrize("contents", ["empty", "damaged", "unrelated", "no_primary_key"])
def test_cli_refuses_damaged_or_incompatible_receipts_without_replaying(workspace, contents):
    save_runs()
    path = workspace / "watchlist.toml.seen.sqlite3"
    if contents in {"empty", "damaged"}:
        path.write_bytes(b"" if contents == "empty" else b"damaged sqlite file")
    else:
        db = sqlite3.connect(path)
        try:
            if contents == "unrelated":
                db.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            else:
                db.execute(
                    "CREATE TABLE delivered (baseline TEXT, target TEXT, source_key TEXT, kind TEXT)"
                )
        finally:
            db.close()
    original = path.read_bytes()
    result = CliRunner().invoke(app, ["watch", "--json", "--report", "events.html"])
    assert result.exit_code == 1
    assert "Watch failed" in result.output
    assert not (workspace / "events.html").exists()
    assert path.read_bytes() == original
    assert len(json.loads(invoke("--preview", "--json"))["events"]) == 2
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("https://STUDIO.itch.io:443/game", "https://studio.itch.io/game"),
        ("https://café.itch.io./game#about", "https://xn--caf-dma.itch.io/game"),
        ("http://studio.itch.io:80?variant=red", "http://STUDIO.itch.io/?variant=red"),
    ],
)
def test_equivalent_itch_page_links_still_match_product_and_url_rule(before, after):
    old, new = product(1200), product(900)
    old.product_url, new.product_url = before, after
    evidence = dict(source_name="itch", pages=[{"page": 1, "status": "success", "products": 1}])
    events = confirmed_alerts(
        run(1, **evidence), run(2, **evidence), [old], [new], [Watch(product_url=before)]
    )
    assert [event.product_url for event in events] == [after]
    assert Watch(product_url=before).matches(new, "itch")


@pytest.mark.parametrize(
    "change", [":8443/game", "/Game", "/game?variant=other", "/game#variant=other"]
)
def test_distinct_pages_remain_distinct(change):
    old, new = product(1200), product(900)
    old.product_url = "https://studio.itch.io/game"
    new.product_url = "https://studio.itch.io" + change
    assert not Watch(product_url=old.product_url).matches(new)
    assert not compare(old, new)


@pytest.mark.parametrize(("limit", "end"), [(1, False), (2, True)])
def test_covered_pages_cannot_continue_beyond_the_limit_or_source_end(limit, end):
    pages = [
        {"page": 1, "status": "success", "products": 1, "source_end": end},
        {"page": 2, "status": "success", "products": 1},
    ]
    options = dict(scope={"requested_pages": limit}, pages=pages)
    with pytest.raises(ValueError):
        confirmed_alerts(
            run(1, **options), run(2, **options), [product()], [product(100)], [Watch(title="*")]
        )


@pytest.mark.parametrize(
    ("source", "requested", "pages"),
    [
        ("store", 1, [{"page": 1, "status": "empty", "products": 1}]),
        ("store", 2, [{"page": 1, "status": "success", "products": 1, "source_end": "false"}]),
        ("store", 1, [{"page": 1, "status": "success", "products": 1, "outside_scope": 0}]),
        (
            "store",
            2,
            [
                {"page": 1, "status": "success", "products": 1},
                {"page": 2, "status": "success", "products": 0},
            ],
        ),
        (
            "itch",
            2,
            [
                {"page": 1, "status": "success", "products": 1, "source_end": True},
                {"page": 2, "status": "success", "products": 1, "outside_scope": True},
            ],
        ),
    ],
)
def test_watch_rejects_contradictory_pages_and_out_of_scope_feed_evidence(source, requested, pages):
    options = dict(source_name=source, scope={"requested_pages": requested}, pages=pages)
    with pytest.raises(ValueError):
        confirmed_alerts(
            run(1, **options), run(2, **options), [product()], [product(100)], [Watch(title="*")]
        )


def test_receipts_reject_an_extra_case_insensitive_unique_index(tmp_path):
    path = tmp_path / "seen.sqlite3"
    alerts = [compare(product(1000, sku=sku), product(500, sku=sku))[0] for sku in ("SKUx", "SKUX")]
    with _unseen(path, alerts[:1], False):
        pass
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE UNIQUE INDEX same_key ON delivered(kind, source_key, target, baseline)")
        with _unseen(path, alerts[:1], False) as fresh:
            assert not fresh
        db.execute(
            "CREATE UNIQUE INDEX folded ON delivered(baseline, target, source_key COLLATE NOCASE, kind)"
        )
    finally:
        db.close()
    with pytest.raises(ValueError, match="Invalid watch receipts"):
        with _unseen(path, alerts, False):
            pass


@pytest.mark.parametrize(
    ("declaration", "key"),
    [
        ("TEXT COLLATE NOCASE", "source_key"),
        ("TEXT", "source_key COLLATE NOCASE"),
        ("INTEGER", "source_key"),
        ("NUMERIC", "source_key"),
    ],
)
def test_receipts_require_text_and_binary_primary_key_comparison(tmp_path, declaration, key):
    path = tmp_path / "seen.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.execute(
            f"CREATE TABLE delivered (baseline TEXT, target TEXT, source_key {declaration}, "
            f"kind TEXT, PRIMARY KEY (baseline, target, {key}, kind))"
        )
    finally:
        db.close()
    original = path.read_bytes()
    alerts = [compare(product(1000, sku=sku), product(500, sku=sku))[0] for sku in ("SKUx", "SKUX")]
    assert alerts[0].source_key != alerts[1].source_key
    with pytest.raises(ValueError, match="Invalid watch receipts"):
        with _unseen(path, alerts, False) as fresh:
            assert len(fresh) == 2
    assert path.read_bytes() == original
    with _unseen(tmp_path / "valid.sqlite3", alerts, False) as fresh:
        assert fresh == alerts
