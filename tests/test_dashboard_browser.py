"""Real Chromium tests for the offline HTML report (run with --run-browser)."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from scrapingstore.analytics.watch import Alert
from scrapingstore.ledger.models import Product
from scrapingstore.report.generator import generate_dashboard, render_watch_report
from scrapingstore.report.snapshot import ReportSnapshot


@pytest.fixture
def report_page(request, tmp_path):
    if not request.config.getoption("--run-browser"):
        pytest.skip("Use --run-browser to run the browser regressions")

    external_requests: list[str] = []

    def respond(route):
        url = route.request.url
        if url.startswith("https://reports.test/"):
            path = tmp_path / unquote(urlsplit(url).path.lstrip("/"))
            route.fulfill(path=path, content_type="text/html")
        else:
            external_requests.append(url)
            route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            reduced_motion="reduce",
            viewport={"width": 1440, "height": 1000},
            locale="en-GB",
            timezone_id="UTC",
        )
        context.route("**/*", respond)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        yield page
        context.close()
        browser.close()
        assert errors == [], f"JS page errors: {errors}"
        assert external_requests == [], f"Unexpected external requests: {external_requests}"


def render(tmp_path, snapshot, name="dashboard.html"):
    generate_dashboard(snapshot, str(tmp_path / name))
    return "https://reports.test/" + name


def download_rows(page):
    with page.expect_download() as download:
        page.get_by_role("button", name="Export matching products as CSV").click()
    text = Path(download.value.path()).read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def item(key, price, availability="In Stock"):
    return Product(
        name=f"Product {key}",
        source_id=key,
        source_url="https://example.test",
        product_url=f"https://example.test/products/{key}",
        price=price,
        availability=availability,
        category="Games",
    )


def three_runs():
    """A drops, B rises, C changes across an unreadable price, D restocks, F is new, G vanishes."""
    run_products = [
        [
            item("A", 20),
            item("B", 10),
            item("C", 30),
            item("D", 40, "Out of Stock"),
            item("E", 50),
            item("G", 60),
        ],
        [
            item("A", 20),
            item("B", 10),
            item("C", None),
            item("D", 40, "Out of Stock"),
            item("E", 50),
            item("G", 60),
        ],
        [item("A", 15), item("B", 12), item("C", 25), item("D", 40), item("E", 50), item("F", 70)],
    ]
    statuses = ["complete", "degraded", "complete"]
    history = [
        (
            {
                "run_id": f"run-{i}",
                "started_at": f"2026-09-{1 + 7 * i:02d}T10:00:00+00:00",
                "status": statuses[i],
            },
            products,
        )
        for i, products in enumerate(run_products)
    ]
    catalog = run_products[2] + [run_products[1][5]]
    return ReportSnapshot.from_products(
        catalog,
        run=history[-1][0],
        history=history,
        generated_at=datetime(2026, 9, 15, 12, tzinfo=timezone.utc),
    )


def test_headline_counts_filter_the_table_and_the_export(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    lede = page.locator("#lede")
    expect(lede).to_have_text(
        "On 15 Sep, ▼1 price dropped, ▲1 rose, 1 product came back in stock, "
        "1 new product appeared and 1 wasn't seen."
    )
    expect(page.locator("#status")).to_have_text("6 of 7 products changed over these 3 runs")
    expect(page.locator("#grid tbody tr")).to_have_count(6)
    expect(page.locator("#grid thead")).to_contain_text("83% read")

    drop = lede.locator('button[data-ev="drop"]')
    drop.click()
    expect(drop).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#status")).to_contain_text("1 product whose price dropped on 15 Sep")
    expect(page.locator("#grid tbody tr")).to_have_count(1)
    expect(page.locator("#grid tbody")).to_contain_text("Product A")
    assert [row["name"] for row in download_rows(page)] == ["Product A"]

    page.get_by_role("button", name="Show all changes").click()
    expect(page.locator("#grid tbody tr")).to_have_count(6)
    page.get_by_role("button", name="Show the 1 product that didn't change").click()
    expect(page.locator("#grid tbody tr")).to_have_count(7)
    assert len(download_rows(page)) == 7

    page.get_by_label("Search products").fill("zzz")
    expect(page.locator("#grid")).to_contain_text("No products match.")
    page.keyboard.press("Escape")
    expect(page.locator("#grid tbody tr")).to_have_count(7)


def test_gap_changes_are_marked_and_explained(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    row = page.locator("#grid tbody tr", has_text="Product C")
    expect(row.locator('td[data-i="2"] .v')).to_have_text("▽25.00")
    row.locator('td[data-i="2"]').hover()
    expect(page.locator("#tip")).to_contain_text("Down €5.00 since 1 Sep")
    expect(page.locator("#tip")).to_contain_text("the run it changed in is unknown")
    notes = page.locator("#notes")
    expect(notes).to_contain_text("8 Sep run was degraded.")
    expect(notes).to_contain_text("1 last seen on 8 Sep in the runs shown: Product G.")
    expect(page.locator("#legend")).to_contain_text("Changed, run unknown")


def hover_run(page, chart, run_index):
    svg = page.locator(f"#{chart}")
    box = svg.bounding_box()
    band = page.locator(f'#{chart} rect.band[data-i="{run_index}"]').bounding_box()
    svg.hover(position={"x": band["x"] - box["x"] + band["width"] / 2, "y": 4})


def test_charts_summarise_the_runs(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    expect(page.locator("#overview")).to_be_visible()
    # A 20→15 and B 10→12 between the last two runs that read their prices; D and E held.
    expect(page.locator("#index-title")).to_have_text("Prices down 2.6% since 1 Sep")
    expect(page.locator("#changes-title")).to_have_text("3 price changes since 1 Sep")
    expect(page.locator("#changes-key")).to_contain_text("Run unknown")
    expect(page.locator("#stock-title")).to_have_text("6 of 6 in stock on 15 Sep")
    expect(page.locator("#chart-index circle.pt.hollow")).to_have_count(1)
    expect(page.locator("#chart-changes path.gap")).to_have_count(1)

    hover_run(page, "chart-changes", 2)
    tip = page.locator("#tip")
    expect(tip).to_contain_text("1 dropped, 1 rose since the previous run")
    expect(tip).to_contain_text("1 more changed across a run that couldn't read them")
    expect(page.locator('#chart-stock rect.band.on[data-i="2"]')).to_have_count(1)

    expect(page.locator("#prices-title")).to_have_text("Prices on 15 Sep")
    expect(page.locator("#chart-prices circle.dot")).to_have_count(6)
    expect(page.locator("#restock-title")).to_have_text("Restocks took about 2 weeks")

    page.locator('#lede button[data-ev="drop"]').click()
    expect(page.locator("#chart-prices circle.dot:not(.dim)")).to_have_count(1)

    page.set_viewport_size({"width": 390, "height": 844})
    # The report redraws shortly after a resize; wait for it rather than for a fixed time.
    page.wait_for_function("document.documentElement.scrollWidth <= 390")
    assert page.evaluate("document.getElementById('chart-stock').viewBox.baseVal.width") <= 358


def test_single_run_freshness_csv_theme_and_mobile(report_page, tmp_path):
    observed = Product(
        name="Older observation",
        price=0,
        availability="In Stock",
        category="Action",
        source_url="https://example.test",
        scraped_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
    )
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products([observed])))
    expect(page.locator("#lede")).to_have_text("1 product, 1 in stock.")
    expect(page.locator("#overview")).to_be_hidden()
    expect(page.locator("#restock")).to_be_hidden()
    expect(page.locator("#prices")).to_be_hidden()
    expect(page.locator("#freshness")).to_contain_text("days old")
    expect(page.locator("#grid tbody")).to_contain_text("0.00")
    row = download_rows(page)[0]
    assert row["freshness"] == "stale" and row["availability"] == "In Stock"
    assert row["price"] == "0"

    page.get_by_role("button", name="Switch theme").click()
    theme = page.evaluate("document.documentElement.dataset.theme")
    assert theme in ("light", "dark")
    page.reload()
    assert page.evaluate("document.documentElement.dataset.theme") == theme

    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_hostile_text_zero_price_and_missing_price_separation(report_page, tmp_path):
    hostile = '=1+1, "quoted" </script><script>window.pwned=true</script>'
    products = [
        Product(name=hostile, price=0, availability="Unknown", source_url="https://example.test"),
        Product(name="Unknown price", price=None, source_url="https://example.test"),
        Product(name="Paid product", price=10, source_url="https://example.test"),
    ]
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products(products)))
    expect(page.locator("#facts")).to_contain_text("Median price €5.00.")
    unknown = page.locator("#grid tbody tr", has_text="Unknown price")
    expect(unknown.locator(".v")).to_have_text("?")
    assert page.evaluate("window.pwned === undefined")

    exported = download_rows(page)
    assert next(p for p in exported if p["name"] == "Unknown price")["price"] == ""
    assert next(p for p in exported if "quoted" in p["name"])["name"] == "'" + hostile


def test_prices_use_the_stores_main_currency(report_page, tmp_path):
    products = [
        Product(
            name=f"Item {n}",
            price=n * 10,
            currency="USD",
            category="Tools",
            source_url="https://example.test",
        )
        for n in range(1, 5)
    ] + [
        Product(
            name="Import",
            price=99,
            currency="GBP",
            category="Tools",
            source_url="https://example.test",
        )
    ]
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products(products)))
    expect(page.locator("#facts")).to_contain_text("Median price 25.00 USD.")
    expect(page.locator("#prices")).to_be_visible()
    expect(page.locator("#chart-prices circle.dot")).to_have_count(4)
    expect(page.locator("#chart-prices")).to_contain_text("Median of all")


def test_empty_report_says_so(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products([])))
    expect(page.get_by_text("No data yet.")).to_be_visible()
    expect(page.locator("#report")).to_be_hidden()


def _history_snapshot(run_products, day0=8, statuses=None):
    history = [
        (
            {
                "run_id": f"run-{i}",
                "started_at": f"2026-12-{day0 + i:02d}T07:00:00+00:00",
                "status": statuses[i] if statuses else "complete",
            },
            products,
        )
        for i, products in enumerate(run_products)
    ]
    return ReportSnapshot.from_products(
        run_products[-1],
        run=history[-1][0],
        history=history,
        generated_at=datetime(2026, 12, day0 + len(run_products), tzinfo=timezone.utc),
    )


def test_stock_nobody_observed_is_reported_as_unknown(report_page, tmp_path):
    """Fifth review: a feed without stock (every value Unknown) read "36 products, 0 in
    stock." and "0 of 36 in stock"."""
    unknown = [item(str(i), 10 + i, "Unknown") for i in range(3)]
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products(unknown), "one.html"))
    expect(page.locator("#lede")).to_have_text("3 products, stock unknown.")
    page.goto(render(tmp_path, _history_snapshot([unknown, unknown]), "two.html"))
    expect(page.locator("#facts")).to_contain_text("3 products seen, stock unknown.")
    expect(page.locator("#stock")).to_be_hidden()
    expect(page.locator("#listing-title")).to_have_text("No new products since 8 Dec")
    known = [item(str(i), 10 + i) for i in range(3)]
    page.goto(render(tmp_path, _history_snapshot([known, unknown]), "lost.html"))
    expect(page.locator("#listing")).to_be_hidden()
    expect(page.locator("#stock-title")).to_have_text("Stock unknown on 9 Dec")
    some = [item("0", 10), item("1", 11, "Out of Stock"), item("2", 12, "Unknown")]
    page.goto(render(tmp_path, _history_snapshot([some, some]), "some.html"))
    expect(page.locator("#facts")).to_contain_text("3 products seen, 1 in stock (1 unknown).")
    expect(page.locator("#stock-title")).to_have_text("1 of 3 in stock on 9 Dec (1 unknown)")


def test_a_source_without_stock_shows_which_products_appeared(report_page, tmp_path):
    """A feed that never states stock (itch.io) drew a chart of unknown stock in every run."""

    def listed(*keys):
        return [item(key, 10, "Unknown") for key in keys]

    runs = [listed("A", "B", "C"), listed("A", "B", "D"), listed("A", "C", "E")]
    page = report_page
    page.goto(render(tmp_path, _history_snapshot(runs)))
    expect(page.locator("#stock")).to_be_hidden()
    expect(page.locator("#listing")).to_be_visible()
    expect(page.locator("#listing-title")).to_have_text("2 new products since 8 Dec")
    expect(page.locator("#listing-key")).to_have_text("NewSeen againNot seen")
    # C has identical endpoints but disappears between them. A never changed.
    expect(page.locator("#grid tbody tr", has_text="Product C")).to_have_count(1)
    expect(page.locator("#grid tbody tr", has_text="Product A")).to_have_count(0)
    bars = page.locator("#chart-listing path.bar")
    drawn = bars.evaluate_all("els => els.map(e => [e.dataset.i, e.classList[1]])")
    assert drawn == [["1", "b-in"], ["1", "b-gone"], ["2", "b-in"], ["2", "b-out"], ["2", "b-gone"]]
    # "Appeared" bars end above the zero line, "not seen" bars below it, all inside the plot.
    boxes = bars.evaluate_all(
        "els => els.map(e => { const b = e.getBBox(); return [b.y, b.height]; })"
    )
    zero = float(page.locator("#chart-listing line.zero").get_attribute("y1"))
    for (_, kind), (y, height) in zip(drawn, boxes, strict=True):
        assert height > 1
        assert (y > zero) if kind == "b-gone" else (y + height < zero)
        assert y >= 0 and y + height <= 160

    tip = page.locator("#tip")
    hover_run(page, "chart-listing", 2)
    expect(tip).to_contain_text("1 new, 1 seen again, 2 not seen")
    expect(page.locator('#chart-changes rect.band.on[data-i="2"]')).to_have_count(1)
    hover_run(page, "chart-listing", 1)
    expect(tip).to_contain_text("1 new, 1 not seen")
    hover_run(page, "chart-listing", 0)
    expect(tip).to_contain_text("First run, nothing to compare")
    # The headline counts the same products: C is back, so it is not new.
    expect(page.locator("#lede")).to_have_text(
        "On 10 Dec, 1 new product appeared and 2 weren't seen."
    )

    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_function("document.documentElement.scrollWidth <= 390")
    assert page.evaluate("document.getElementById('chart-listing').viewBox.baseVal.width") <= 358


def test_products_without_a_stable_id_are_not_counted_as_new(report_page, tmp_path):
    def unnamed(name):
        return Product(
            name=name, price=5, availability="Unknown", source_url="https://example.test"
        )

    page = report_page
    runs = [[unnamed("One")], [unnamed("Two")]]
    page.goto(render(tmp_path, _history_snapshot(runs)))
    expect(page.locator("#listing-title")).to_have_text("No products to match between runs")
    expect(page.locator("#chart-listing path.bar")).to_have_count(0)


def test_each_price_keeps_its_currency_and_same_currency_prices_are_compared(report_page, tmp_path):
    """Fifth review: USD 19.99, EUR 18.99, EUR 15.99. The first tooltip said EUR 19.99 and
    the headline said there were no changes, while the CLI reported a drop."""

    def game(price, currency):
        product = item("T", price)
        product.currency = currency
        return product

    runs = [[game(19.99, "USD")], [game(18.99, "EUR")], [game(15.99, "EUR")]]
    page = report_page
    page.goto(render(tmp_path, _history_snapshot(runs)))
    expect(page.locator("#lede")).to_contain_text("1 price dropped")
    cell = page.locator("tr").filter(has_text="Product T").locator('td[data-i="0"]')
    cell.dispatch_event("mousemove")
    expect(page.locator("#tip")).to_contain_text("19.99 USD")
    page.locator("tr").filter(has_text="Product T").locator('td[data-i="2"]').dispatch_event(
        "mousemove"
    )
    expect(page.locator("#tip")).to_contain_text("Down €3.00 from")


def test_the_price_index_starts_where_prices_can_first_be_compared(report_page, tmp_path):
    """Sixth review: USD 19.99, EUR 18.99, EUR 15.99 read "1 price dropped" and "Prices
    unchanged since 8 Dec": nothing links the USD run to the EUR runs, and the index fell
    back to zero."""

    def game(key, price, currency):
        product = item(key, price)
        product.currency = currency
        return product

    runs = [[game("T", 19.99, "USD")], [game("T", 18.99, "EUR")], [game("T", 15.99, "EUR")]]
    page = report_page
    page.goto(render(tmp_path, _history_snapshot(runs), "rebased.html"))
    expect(page.locator("#lede")).to_contain_text("1 price dropped")
    expect(page.locator("#index-title")).to_have_text("Prices down 15.8% since 9 Dec")
    apart = [[game("A", 10, "EUR")], [game("B", 12, "EUR")]]  # no product in both runs
    page.goto(render(tmp_path, _history_snapshot(apart), "apart.html"))
    expect(page.locator("#index-title")).to_have_text("No prices to compare between runs")


def test_an_unreadable_latest_price_keeps_the_earlier_currency(report_page, tmp_path):
    def game(price, currency):
        product = item("T", price)
        product.currency = currency
        return product

    page = report_page
    page.goto(render(tmp_path, _history_snapshot([[game(19.99, "USD")], [game(None, "JPY")]])))
    page.get_by_label("Search products").fill("Product T")  # unchanged rows are hidden
    page.locator("tr").filter(has_text="Product T").locator('td[data-i="0"]').dispatch_event(
        "mousemove"
    )
    expect(page.locator("#tip")).to_contain_text("19.99 USD")


# --- Seventh review: days the daily check rejects, an index that cannot reach the latest
# run, and an unknown currency ---


def _save_itch_day(db, pages, started, degraded=False):
    from scrapingstore.ledger.database import HISTORY_VERSION
    from scrapingstore.sources.itch import DEFAULT_FEED_URL, parse_feed
    from scrapingstore.sources.results import ScrapeRunResult, clean_products

    run = ScrapeRunResult(
        DEFAULT_FEED_URL,
        len(pages),
        "static",
        source_name="itch",
        started_at=datetime.fromisoformat(started),
    )
    for number, raw in enumerate(pages, start=1):
        url = DEFAULT_FEED_URL + (f"?page={number}" if number > 1 else "")
        if raw is None:  # the page could not be fetched
            from scrapingstore.sources.results import PageResult

            run.pages.append(PageResult(number, url, errors=["HTTP 404"]))
        else:
            run.pages.append(parse_feed(raw, url, number))
    if degraded:  # the quality gate failed
        run.degraded_reasons.append("readable prices dropped")
    run.finish("page_limit")
    products = clean_products(run.products)
    for product in products:
        product.last_run_id = run.run_id
        product.scraped_at = run.started_at  # on the run's day, as in a real collection
    run.accepted_products = len(products)
    db.save_collection(
        products, {**run.manifest(), "history_version": HISTORY_VERSION}, raw_pages=run.raw_pages
    )


def test_a_day_the_daily_check_rejects_is_left_out_of_the_report(report_page, tmp_path, db_manager):
    """Seventh review: a day whose page 2 was empty (the check rejected it), then a full day,
    read "36 new products appeared"; after a failed day, "72 new"."""
    import re

    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_1 = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    empty_2 = re.sub(rb"<item>.*?</item>", b"", page_2, flags=re.S)
    _save_itch_day(db_manager, [None, None], "2026-12-09T07:23:00+00:00")  # failed day
    _save_itch_day(db_manager, [page_1, page_2], "2026-12-10T07:23:00+00:00")
    _save_itch_day(db_manager, [page_1, empty_2], "2026-12-11T07:23:00+00:00")  # rejected
    _save_itch_day(db_manager, [page_1, page_2], "2026-12-12T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager,
        str(tmp_path / "daily.html"),
        history_runs=30,
        require_pages=2,
        scope="itch.io top sellers, {first} to {last} ({runs} runs)",
    )
    page = report_page
    page.goto("https://reports.test/daily.html")
    expect(page.locator("body")).to_contain_text(
        "itch.io top sellers, 2026-12-10 to 2026-12-12 (2 runs) "
        "(1 incomplete run left out: page 2 has no products)"
    )
    expect(page.locator("#lede")).to_contain_text(
        "No price or stock changes since 10 Dec (1 run left out)"
    )
    expect(page.locator("#lede")).not_to_contain_text("new")


@pytest.mark.parametrize("day", ["degraded", "partial"])
def test_a_day_left_out_takes_what_only_it_saw_with_it(report_page, tmp_path, db_manager, day):
    """Eighth review: a degraded day (no readable prices, another game in DummyWar's place)
    still counted, so the report read "1 wasn't seen"; a partial day (page 2 failed) was left
    out, but the game only it saw was in the CSV at USD 2."""
    import re

    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_1 = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    other = page_1.replace(b"dummy-warfare", b"another-game").replace(b"DummyWar", b"Other game")
    if day == "degraded":
        middle = [re.sub(rb"<price>.*?</price>", b"", other), page_2]
    else:
        middle = [other, None]
    _save_itch_day(db_manager, [page_1, page_2], "2026-12-10T07:23:00+00:00")
    _save_itch_day(db_manager, middle, "2026-12-11T07:23:00+00:00", degraded=day == "degraded")
    _save_itch_day(db_manager, [page_1, page_2], "2026-12-12T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "daily.html"), history_runs=30, require_pages=2
    )
    page = report_page
    page.goto("https://reports.test/daily.html")
    expect(page.locator("body")).to_contain_text(f"1 incomplete run left out: run {day}")
    expect(page.locator("#lede")).to_contain_text("No price or stock changes since 10 Dec")
    names = {row["name"] for row in download_rows(page)}
    assert "DummyWar" in names and "Other game" not in names


def test_a_day_left_out_long_ago_still_takes_what_only_it_saw(report_page, tmp_path, db_manager):
    """Ninth review: with --history-runs 2, a partial day (another game in DummyWar's place,
    page 2 failed) followed by four full days fell outside the runs read, so the game only it
    saw was back in the CSV."""
    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_1 = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    other = page_1.replace(b"dummy-warfare", b"another-game").replace(b"DummyWar", b"Other game")
    _save_itch_day(db_manager, [page_1, page_2], "2026-12-06T07:23:00+00:00")
    _save_itch_day(db_manager, [other, None], "2026-12-07T07:23:00+00:00")  # partial
    for day in range(8, 12):
        _save_itch_day(db_manager, [page_1, page_2], f"2026-12-{day:02d}T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "daily.html"), history_runs=2, require_pages=2
    )
    page = report_page
    page.goto("https://reports.test/daily.html")
    names = {row["name"] for row in download_rows(page)}
    assert "DummyWar" in names and "Other game" not in names
    expect(page.locator("body")).not_to_contain_text("left out")


def _priced(amount: bytes) -> bytes:
    """Feed page 1 with DummyWar (its first item) at this price."""
    import re

    from tests.test_itch_feed import FIXTURES

    page_1 = (FIXTURES / "top-sellers-page-1.xml").read_bytes()
    head, item_, tail = page_1.partition(b"</item>")
    return (
        re.sub(rb"<price>.*?</price>", b"<price>" + amount + b"</price>", head, count=1)
        + item_
        + tail
    )


def test_a_change_across_a_day_left_out_is_told_as_since_the_day_before(
    report_page, tmp_path, db_manager
):
    """Eighth review: DummyWar cost USD 2, 1, 1 on 8-10 Dec, 9 Dec was rejected (page 2
    empty), and the report said "On 10 Dec, 1 price dropped": it had dropped by 9 Dec.
    Ninth review: the drop's filter still read "1 product whose price dropped on 10 Dec"."""
    import re

    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    empty_2 = re.sub(rb"<item>.*?</item>", b"", page_2, flags=re.S)
    priced = _priced

    _save_itch_day(db_manager, [priced(b"$2.00"), page_2], "2026-12-08T07:23:00+00:00")
    _save_itch_day(db_manager, [priced(b"$1.00"), empty_2], "2026-12-09T07:23:00+00:00")
    _save_itch_day(db_manager, [priced(b"$1.00"), page_2], "2026-12-10T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "daily.html"), history_runs=30, require_pages=2
    )
    page = report_page
    page.goto("https://reports.test/daily.html")
    expect(page.locator("#lede")).to_have_text(
        "Since 8 Dec (1 run left out), \u25bc1 price dropped."
    )
    page.locator('#lede button[data-ev="drop"]').click()
    expect(page.locator("#status")).to_contain_text(
        "1 product whose price dropped since 8 Dec (1 run left out)"
    )


def test_a_product_missing_after_a_day_left_out_is_told_on_its_day(
    report_page, tmp_path, db_manager
):
    """Tenth review: a game seen on 8 Dec and on 9 Dec (a day the check rejected), and not
    on 10 Dec, read "1 product that wasn't seen since 8 Dec": it was seen on 9 Dec. A
    change is still told since 8 Dec. Issue #18: the notes said "1 not seen since 8 Dec"."""
    import re
    from xml.etree import ElementTree

    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    empty_2 = re.sub(rb"<item>.*?</item>", b"", page_2, flags=re.S)
    first, second, *rest = _priced(b"$1.00").split(b"</item>")
    without_second = b"</item>".join([first, *rest])  # the page's second game is gone
    _save_itch_day(db_manager, [_priced(b"$2.00"), page_2], "2026-12-08T07:23:00+00:00")
    _save_itch_day(db_manager, [_priced(b"$1.00"), empty_2], "2026-12-09T07:23:00+00:00")
    _save_itch_day(db_manager, [without_second, page_2], "2026-12-10T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "daily.html"), history_runs=30, require_pages=2
    )
    game = ElementTree.fromstring(_priced(b"$1.00")).findall(".//item")[1]
    name = game.findtext("plainTitle")
    seen_on = {
        str(manifest["started_at"])[:10]
        for manifest, observations in db_manager.get_multi_run_history(limit=5)
        if any(observation.name == name for observation in observations)
    }
    assert seen_on == {"2026-12-08", "2026-12-09"}  # the run left out did see it
    page = report_page
    page.goto("https://reports.test/daily.html")
    expect(page.locator("#lede")).to_have_text(
        "Since 8 Dec (1 run left out), \u25bc1 price dropped; on 10 Dec, 1 wasn't seen."
    )
    notes = page.locator("#notes")
    expect(notes).to_contain_text(f"1 last seen on 8 Dec in the runs shown: {name}.")
    expect(notes).not_to_contain_text("not seen since")
    note = page.locator("#grid tbody tr", has_text=name).locator(".note")
    expect(note).to_have_text("seen 8 Dec")  # not "last seen": the day left out saw it too
    page.locator('#lede button[data-ev="unseen"]').click()
    expect(page.locator("#status")).to_contain_text("1 product that wasn't seen on 10 Dec")
    page.locator('#lede button[data-ev="drop"]').click()
    expect(page.locator("#status")).to_contain_text(
        "1 product whose price dropped since 8 Dec (1 run left out)"
    )

    # The same with none of the runs shown seeing it: the row said "last seen 8 Dec".
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "latest.html"), history_runs=1, require_pages=2
    )
    page.goto("https://reports.test/latest.html")
    page.get_by_label("Search products").fill(name)
    expect(note).to_have_text("seen 8 Dec")


def test_a_change_hidden_by_an_unreadable_price_is_not_called_no_change(
    report_page, tmp_path, db_manager
):
    """Ninth review: DummyWar at USD 2, unreadable, USD 1 (a day the check rejected), USD 1
    read "No price or stock changes since 9 Dec": its price changed across the gap."""
    import re

    from scrapingstore.cli.app import _generate_pipeline_dashboard
    from tests.test_itch_feed import FIXTURES

    page_2 = (FIXTURES / "top-sellers-page-2.xml").read_bytes()
    empty_2 = re.sub(rb"<item>.*?</item>", b"", page_2, flags=re.S)
    _save_itch_day(db_manager, [_priced(b"$2.00"), page_2], "2026-12-08T07:23:00+00:00")
    _save_itch_day(db_manager, [_priced(b""), page_2], "2026-12-09T07:23:00+00:00")
    _save_itch_day(db_manager, [_priced(b"$1.00"), empty_2], "2026-12-10T07:23:00+00:00")
    _save_itch_day(db_manager, [_priced(b"$1.00"), page_2], "2026-12-11T07:23:00+00:00")
    _generate_pipeline_dashboard(
        db_manager, str(tmp_path / "daily.html"), history_runs=30, require_pages=2
    )
    page = report_page
    page.goto("https://reports.test/daily.html")
    expect(page.locator("#lede")).to_have_text("No confirmed changes since 9 Dec (1 run left out).")


def test_the_price_index_reaches_the_latest_run_when_it_can(report_page, tmp_path):
    """Seventh review: two games unchanged in USD, then EUR 10 and 12, then EUR 5 and 6,
    read "2 prices dropped" beside "Prices unchanged since 8 Dec" (the chain ended on 9 Dec)."""

    def game(key, price, currency):
        product = item(key, price)
        product.currency = currency
        return product

    runs = [
        [game("A", 10, "USD"), game("B", 12, "USD")],
        [game("A", 10, "USD"), game("B", 12, "USD")],
        [game("A", 10, "EUR"), game("B", 12, "EUR")],
        [game("A", 5, "EUR"), game("B", 6, "EUR")],
    ]
    page = report_page
    page.goto(render(tmp_path, _history_snapshot(runs), "latest.html"))
    expect(page.locator("#lede")).to_contain_text("2 prices dropped")
    expect(page.locator("#index-title")).to_have_text("Prices down 50.0% since 10 Dec")
    cut_short = [[game("A", 10, "USD")], [game("A", 8, "USD")], [game("A", 5, "EUR")]]
    page.goto(render(tmp_path, _history_snapshot(cut_short), "short.html"))
    expect(page.locator("#index-title")).to_have_text(
        "Prices down 20.0% from 8 Dec to 9 Dec (later runs share no comparable prices)"
    )


def test_an_unknown_currency_stays_unknown_in_the_csv(report_page, tmp_path):
    """Seventh review: a feed price without its <currency> is saved with no currency and no
    price; the report's CSV said EUR."""
    unknown = item("U", None, "Unknown")
    unknown.currency = ""
    euro = item("E", 9.5)
    page = report_page
    page.goto(render(tmp_path, ReportSnapshot.from_products([unknown, euro]), "currency.html"))
    rows = {row["name"]: row for row in download_rows(page)}
    assert (rows["Product U"]["currency"], rows["Product U"]["price"]) == ("", "")
    assert rows["Product E"]["currency"] == "EUR"


def _runs_at(started, prices=None):
    """One product seen in every run, each run started at the given time."""
    prices = prices or [10] * len(started)
    history = [
        ({"run_id": f"run-{i}", "started_at": at, "status": "complete"}, [item("A", price)])
        for i, (at, price) in enumerate(zip(started, prices, strict=True))
    ]
    return ReportSnapshot.from_products(
        history[-1][1],
        run=history[-1][0],
        history=history,
        generated_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )


def _table(page):
    """How the run headings sit in the table, and whether the latest one is in view."""
    return page.evaluate(
        """() => {
          const wrap = document.getElementById('tablewrap').getBoundingClientRect();
          const box = th => {  // the text itself, which may be wider than its cell
            const text = document.createTreeWalker(th, NodeFilter.SHOW_TEXT), r = [];
            while (text.nextNode()) {
              const range = document.createRange();
              range.selectNodeContents(text.currentNode);
              r.push(...range.getClientRects());
            }
            return [Math.min(...r.map(b => b.left)), Math.max(...r.map(b => b.right))];
          };
          const heads = [...document.querySelectorAll('#grid th[data-run]')].map(box);
          const latest = heads[heads.length - 1];
          return {
            overlaps: heads.filter((h, i) => i && h[0] < heads[i - 1][1]).length,
            latestInView: latest[0] >= wrap.left && latest[1] <= wrap.right,
            scrollLeft: document.getElementById('tablewrap').scrollLeft,
          };
        }"""
    )


@pytest.mark.parametrize("width", [390, 768, 1440])
def test_run_headings_do_not_overlap_and_the_latest_run_is_in_view(report_page, tmp_path, width):
    """Two runs on one day add the time to every heading; 16 of them overlapped at any width,
    and the table opened at the oldest run."""
    started = ["2026-12-17T01:14:00+00:00"] + [
        f"2026-12-{day}T14:27:00+00:00" for day in range(17, 32)
    ]
    page = report_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(render(tmp_path, _runs_at(started)))
    expect(page.locator("#grid th[data-run]").first).to_have_text("17 Dec 01:14")
    table = _table(page)
    assert table["overlaps"] == 0
    assert table["latestInView"]


def test_the_table_stays_where_the_reader_scrolled_it(report_page, tmp_path):
    started = [f"2026-12-{day}T14:27:00+00:00" for day in range(10, 26)]
    page = report_page
    page.goto(render(tmp_path, _runs_at(started)))
    # Narrowing the window keeps the latest run in view.
    page.set_viewport_size({"width": 390, "height": 900})
    page.wait_for_function("document.querySelector('#grid th.name').offsetWidth === 160")
    assert _table(page)["latestInView"]
    # Once the reader scrolls back, filtering the table does not move it.
    page.evaluate("document.getElementById('tablewrap').scrollLeft = 100")
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    page.locator("#q").fill("Product")
    expect(page.locator("#status")).to_contain_text("matches")
    assert _table(page)["scrollLeft"] == 100


def test_price_index_labels_state_the_value_of_their_gridline(report_page, tmp_path):
    """Gridlines 2.5% apart were labelled -3%, -5%, -8%, -10%."""
    started = ["2026-12-17T10:00:00+00:00", "2026-12-18T10:00:00+00:00"]
    page = report_page
    page.goto(render(tmp_path, _runs_at(started, [100, 91])))
    labels = page.locator('#chart-index text[text-anchor="end"]').all_text_contents()
    assert labels == ["−10%", "−7.5%", "−5%", "−2.5%", "0%", "+2.5%"]


def daily_runs(days, products_on):
    """One run a day at 10:00, the products each saw given by `products_on(day)`."""
    history = [
        (
            {
                "run_id": f"run-{day}",
                "started_at": f"2026-09-{1 + day:02d}T10:00:00+00:00",
                "status": "complete",
            },
            products_on(day),
        )
        for day in range(days)
    ]
    return ReportSnapshot.from_products(
        history[-1][1],
        run=history[-1][0],
        history=history,
        generated_at=datetime(2026, 9, 1 + days, tzinfo=timezone.utc),
    )


def test_a_store_s_own_other_category_joins_the_small_ones(report_page, tmp_path):
    """The live itch.io report drew "Other" twice and lost the products really in it."""
    names = ["Other"] * 3 + [f"Genre {i:02d}" for i in range(11) for _ in range(2)]

    def products(day):
        listed = [item(str(i), 10 + i) for i in range(len(names))]
        for product, name in zip(listed, names, strict=True):
            product.category = name
        return listed

    page = report_page
    page.goto(render(tmp_path, daily_runs(2, products)))
    labels = page.locator("#chart-prices text.cat").all_text_contents()
    assert labels.count("Other") == 1 and len(labels) == 10
    assert page.locator("#chart-prices circle.dot").count() == len(names)


@pytest.mark.parametrize("width", [390, 1440])
def test_chart_dates_do_not_overlap(report_page, tmp_path, width):
    """With two runs on one day, the last two dates were printed over each other."""
    snapshot = daily_runs(10, lambda day: [item("A", 10 + day)])
    snapshot.context["timeline"]["runs"][1]["started_at"] = "2026-09-01T18:00:00Z"
    page = report_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(render(tmp_path, snapshot))
    if width == 390:
        page.locator("#charts-toggle").click()
    boxes = page.evaluate(
        """[...document.querySelectorAll('#chart-changes text[text-anchor="middle"]')]
            .map(t => t.getBoundingClientRect()).map(b => [b.left, b.right])"""
    )
    assert len(boxes) >= 3
    assert all(a[1] < b[0] for a, b in zip(boxes, boxes[1:], strict=False)), boxes
    assert boxes[-1][1] <= width


def test_older_missing_products_are_listed_on_request(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, daily_runs(5, lambda day: [item("kept", 5), item(f"day-{day}", 9)])))
    notes = page.locator("#notes")
    expect(notes.locator("li:visible", has_text="last seen on")).to_have_count(2)
    expect(notes).to_contain_text("1 last seen on 4 Sep in the runs shown: Product day-3.")
    notes.get_by_role("button", name="Show products last seen in 2 earlier runs").press("Enter")
    expect(notes.locator("li:visible", has_text="last seen on")).to_have_count(4)
    expect(notes.get_by_role("button")).to_have_count(0)
    # The button is gone: a keyboard reader carries on from the first note it revealed.
    expect(notes.locator("li:focus")).to_contain_text("last seen on 2 Sep")


def test_only_prices_read_twice_are_called_unchanged(report_page, tmp_path):
    """One readable price has nothing to be compared with, however often the product was seen."""

    def products(day):
        listed = [item("same", 10), item("read once", 10 if day else None)]
        return listed + ([item("new", 10)] if day else [])

    page = report_page
    page.goto(render(tmp_path, daily_runs(2, products)))
    show_all = page.locator('[data-all="1"]')
    if show_all.count():
        show_all.first.click()
    changes = {
        row.locator(".nm > :first-child").inner_text(): row.locator("td.chg").inner_text()
        for row in page.locator("#grid tbody tr").all()
    }
    assert changes == {"Product same": "–", "Product read once": "", "Product new": ""}


# --- Phones, taps and the keyboard ---


@pytest.fixture
def phone_page(request, tmp_path):
    """A touch screen without a mouse, 390 px wide."""
    if not request.config.getoption("--run-browser"):
        pytest.skip("Use --run-browser to run the browser regressions")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(
            viewport={"width": 390, "height": 844},
            has_touch=True,
            is_mobile=True,
            reduced_motion="reduce",
        )
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        yield page
        browser.close()
        assert errors == [], f"JS page errors: {errors}"


def open_file(page, tmp_path, snapshot):
    render(tmp_path, snapshot)
    page.goto((tmp_path / "dashboard.html").as_uri())


@pytest.mark.parametrize("width", [320, 390])
def test_a_phone_shows_products_before_the_folded_charts(phone_page, tmp_path, width):
    page = phone_page
    page.set_viewport_size({"width": width, "height": 844})
    open_file(
        page, tmp_path, daily_runs(3, lambda day: [item(str(i), 10 + day) for i in range(30)])
    )
    toggle = page.get_by_role("button", name="Price and stock charts")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#overview")).to_be_hidden()
    rows = page.locator("#grid tbody tr")
    expect(rows).to_have_count(12)
    assert rows.first.bounding_box()["y"] < 844
    assert toggle.bounding_box()["y"] > rows.last.bounding_box()["y"]

    toggle.tap()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#chart-index")).to_be_visible()
    drawn = page.evaluate("document.getElementById('chart-index').viewBox.baseVal.width")
    assert drawn == width - 32
    assert page.evaluate("document.documentElement.scrollWidth") == width

    page.get_by_role("button", name="Show 18 more").tap()
    expect(rows).to_have_count(30)


def test_a_note_does_not_squeeze_the_name_on_a_phone(phone_page, tmp_path):
    page = phone_page
    page.set_viewport_size({"width": 320, "height": 844})
    open_file(page, tmp_path, three_runs())
    row = page.locator("#grid tbody tr", has_text="Product G")
    expect(row.locator(".note")).to_have_text("seen 8 Sep")
    assert row.locator("a").evaluate("e => e.scrollWidth <= e.clientWidth")


def test_the_charts_go_back_above_the_table_on_a_wide_screen(report_page, tmp_path):
    page = report_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(render(tmp_path, three_runs()))
    expect(page.locator("#overview")).to_be_hidden()
    page.set_viewport_size({"width": 1440, "height": 900})
    expect(page.locator("#overview")).to_be_visible()
    expect(page.locator("#charts-toggle")).to_be_hidden()
    page.wait_for_function(
        "document.getElementById('charts').nextElementSibling.id === 'controls'"
        " && document.getElementById('chart-index').viewBox.baseVal.width > 300"
    )


def test_taps_open_and_close_the_details(phone_page, tmp_path):
    page = phone_page
    open_file(page, tmp_path, three_runs())
    tip = page.locator("#tip")
    cell = page.locator("#grid tbody tr", has_text="Product C").locator('td[data-i="2"]')
    cell.tap()
    expect(tip).to_be_visible()
    expect(tip).to_contain_text("the run it changed in is unknown")
    cell.tap()
    expect(tip).to_be_hidden()
    # A blank cell is a product the run did not see, not one that did not change.
    page.locator("#grid tbody tr", has_text="Product G").locator('td[data-i="2"]').tap()
    expect(tip).to_contain_text("15 Sep: not seen")
    page.locator("#facts").tap()
    expect(tip).to_be_hidden()

    page.locator("#charts-toggle").tap()
    page.locator('#chart-changes rect.band[data-i="2"]').tap(force=True)
    expect(tip).to_contain_text("1 dropped, 1 rose since the previous run")
    expect(page.locator('#chart-stock rect.band.on[data-i="2"]')).to_have_count(1)
    page.locator("#chart-prices circle.dot").first.tap(force=True)
    expect(tip).to_contain_text("in stock")
    box = tip.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390


def test_the_table_is_read_with_the_arrow_keys(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    tip = page.locator("#tip")
    page.locator("#csv").focus()
    page.keyboard.press("Tab")
    focused = page.locator("#grid :focus")
    expect(focused).to_have_attribute("href", "https://example.test/products/A")
    assert focused.evaluate("e => getComputedStyle(e).outlineStyle") == "solid"
    expect(tip).to_contain_text("Use the arrow keys to see more")
    for _ in range(3):
        page.keyboard.press("ArrowRight")
    expect(focused).to_have_attribute("aria-describedby", "tip")
    expect(tip).to_contain_text("Down €5.00 from 8 Sep")
    page.keyboard.press("ArrowRight")
    expect(tip).to_contain_text("Down €5.00 from the first price seen")
    page.keyboard.press("Escape")
    expect(tip).to_be_hidden()
    page.keyboard.press("Enter")
    expect(tip).to_be_visible()
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("ArrowUp")
    expect(tip).to_contain_text("Status: complete")
    # One tab stop: the next one is below the table.
    page.keyboard.press("Tab")
    expect(page.locator("#more button")).to_be_focused()
    expect(tip).to_be_hidden()


def test_charts_are_read_with_the_arrow_keys(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    tip = page.locator("#tip")
    page.locator('#lede button[data-ev="unseen"]').focus()
    page.keyboard.press("Tab")
    expect(page.locator('#chart-index [data-i="2"]:focus')).to_have_count(1)
    page.keyboard.press("Tab")
    band = page.locator("#chart-changes :focus")
    expect(band).to_have_attribute("data-i", "2")
    expect(tip).to_contain_text("1 dropped, 1 rose since the previous run")
    page.keyboard.press("Home")
    expect(band).to_have_attribute("aria-label", "1 Sep. First run, nothing to compare")
    expect(tip).to_contain_text("First run, nothing to compare")
    expect(page.locator('#chart-stock rect.band.on[data-i="0"]')).to_have_count(1)
    page.keyboard.press("Space")
    expect(tip).to_be_hidden()

    page.locator("#chart-prices circle.dot").first.focus()
    page.keyboard.press("ArrowRight")
    expect(tip).to_contain_text("Product A")
    page.locator('#chart-restock [tabindex="0"]').focus()
    expect(tip).to_contain_text("came back in stock")


def test_focus_survives_the_button_that_was_used(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    drop = page.locator('#lede button[data-ev="drop"]')
    drop.press("Enter")
    expect(drop).to_be_focused()
    page.get_by_role("button", name="Show all changes").press("Enter")
    expect(drop).to_be_focused()
    page.locator("#more button").press("Enter")
    expect(page.get_by_role("button", name="Hide the 1 products")).to_be_focused()


def test_without_javascript_the_report_says_so(request, tmp_path):
    if not request.config.getoption("--run-browser"):
        pytest.skip("Use --run-browser to run the browser regressions")
    render(tmp_path, three_runs())
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(java_script_enabled=False)
        page.goto((tmp_path / "dashboard.html").as_uri())
        expect(page.locator("noscript p")).to_be_visible()
        # No control that would do nothing.
        assert page.locator("button:visible, input:visible, select:visible").count() == 0
        expect(page.get_by_role("link", name="Made by tzii")).to_be_visible()
        browser.close()


# --- Review of the phone and keyboard changes ---


def _resize(page, width):
    page.set_viewport_size({"width": width, "height": 844})
    page.wait_for_timeout(300)  # the report redraws 120 ms after the last resize


@pytest.mark.parametrize("middle", ["failed", "partial", "degraded", "empty", "complete"])
def test_only_confirmed_absence_counts_as_a_return(report_page, tmp_path, middle):
    complete = [item("A", 10, "Unknown"), item("B", 15, "Unknown")]
    runs = [complete, [] if middle in ("failed", "empty") else complete[1:], complete]
    snapshot = _history_snapshot(runs, statuses=["complete", middle, "complete"])
    report_page.goto(render(tmp_path, snapshot))
    confirmed = middle in ("empty", "complete")
    expect(report_page.locator("#grid tbody tr", has_text="Product A")).to_have_count(
        int(confirmed)
    )
    expect(report_page.locator("#chart-listing path.b-out")).to_have_count(int(confirmed))


@pytest.mark.parametrize("link", [False, True])
def test_narrowing_keeps_a_focused_product_beyond_the_first_twelve(report_page, tmp_path, link):
    page = report_page
    page.set_viewport_size({"width": 1440, "height": 900})
    runs = daily_runs(3, lambda day: [item(str(i), 10 + day) for i in range(600)])
    page.goto(render(tmp_path, runs))
    rows = page.locator("#grid tbody tr")
    if link:
        cell = rows.nth(19).locator("a")
        cell.evaluate("a => a.addEventListener('click', e => e.preventDefault())")
        cell.click()
    else:
        page.locator('#grid [tabindex="0"]').focus()
        for _ in range(19):
            page.keyboard.press("ArrowDown")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowRight")
        cell = rows.nth(19).locator('td[data-i="1"]')
    expect(cell).to_be_focused()
    _resize(page, 390)
    expect(rows).to_have_count(20)
    expect(cell).to_be_focused()
    _resize(page, 1440)
    expect(rows).to_have_count(250)
    expect(cell).to_be_focused()


def test_a_resize_keeps_the_focus_and_its_tooltip(report_page, tmp_path):
    page = report_page
    page.goto(render(tmp_path, three_runs()))
    tip = page.locator("#tip")
    page.keyboard.press("Tab")
    for chart in ("chart-index", "chart-restock"):
        page.locator(f'#{chart} [tabindex="0"]').focus()
        _resize(page, 1300)
        expect(page.locator(f"#{chart} :focus")).to_have_count(1)
        expect(tip).to_be_visible()
        _resize(page, 1440)
    # A run heading stays the table's tab stop.
    page.locator('#grid [tabindex="0"]').focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowUp")
    _resize(page, 1300)
    expect(page.locator('#grid th[data-run="0"]')).to_be_focused()
    # Across the breakpoint the charts fold, and the button stands in for them.
    page.locator('#chart-index [tabindex="0"]').focus()
    _resize(page, 390)
    expect(page.locator("#charts-toggle")).to_be_focused()
    _resize(page, 360)
    expect(page.locator("#charts-toggle")).to_be_focused()
    _resize(page, 1440)
    expect(page.locator("#chart-index :focus")).to_have_count(1)
    # The browser may drop the focus of what the new width hides before the report hears of it.
    for width, focused in ((390, "#charts-toggle:focus"), (1440, "#chart-index :focus")):
        page.evaluate("document.activeElement.blur()")
        _resize(page, width)
        expect(page.locator(focused)).to_have_count(1)
    # A reader who clicked elsewhere is not brought back.
    page.locator("#facts").click()
    _resize(page, 390)
    assert page.evaluate("document.activeElement === document.body")


def test_a_focused_product_is_not_under_the_sticky_heading(report_page, tmp_path):
    page = report_page
    page.set_viewport_size({"width": 1440, "height": 500})
    runs = daily_runs(3, lambda day: [item(str(i), 10 + day) for i in range(40)])
    page.goto(render(tmp_path, runs))
    page.locator('#grid [tabindex="0"]').focus()
    for key, times in (("ArrowDown", 30), ("ArrowUp", 20)):
        for _ in range(times):
            page.keyboard.press(key)
    top = page.locator("#grid :focus").bounding_box()["y"]
    head = page.locator("#grid thead").evaluate("e => e.getBoundingClientRect().bottom")
    assert top >= head


def test_a_tapped_tooltip_closes_when_its_cell_or_focus_is_gone(phone_page, tmp_path):
    page = phone_page
    open_file(page, tmp_path, daily_runs(20, lambda day: [item("A", 10 + day)]))
    tip = page.locator("#tip")
    page.locator("#tablewrap").evaluate("e => { e.scrollLeft = 500; }")
    page.locator('#grid td[data-i="10"]').tap()
    expect(tip).to_be_visible()
    # Under the sticky product name, though still inside the scrolling table.
    page.evaluate(
        """() => {
          const wrap = document.getElementById('tablewrap');
          const cell = document.querySelector('#grid td[data-i="10"]');
          wrap.scrollLeft = cell.offsetLeft - 60;
        }"""
    )
    expect(tip).to_be_hidden()
    name = page.locator("#grid tbody td.name")
    name.tap(position={"x": 140, "y": 20})
    expect(tip).to_be_visible()
    page.keyboard.press("Tab")
    expect(tip).to_be_hidden()


@pytest.mark.parametrize("width", [320, 390])
def test_narrow_headings_and_price_labels_are_not_cut_off(report_page, tmp_path, width):
    def products(day):
        listed = [item(str(i), 1000 + i * 60) for i in range(20)]
        for product in listed:
            product.currency = "USD"
        return listed

    snapshot = daily_runs(6, products)
    snapshot.context["timeline"]["runs"][5]["status"] = "degraded"  # reads "100% read"
    page = report_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(render(tmp_path, snapshot))
    assert page.locator("#grid th .sub").evaluate("e => e.scrollWidth <= e.clientWidth")
    edges = page.locator("#chart-prices text").evaluate_all(
        "els => els.map(e => e.getBoundingClientRect()).map(b => [b.left, b.right])"
    )
    assert min(left for left, _ in edges) >= 8 and max(right for _, right in edges) <= width


def test_clearing_a_filter_keeps_the_place(report_page, tmp_path):
    page = report_page
    page.set_viewport_size({"width": 1440, "height": 500})
    page.goto(render(tmp_path, three_runs()))
    drop = page.locator('#lede button[data-ev="drop"]')
    clear = page.get_by_role("button", name="Show all changes")
    drop.click()
    page.evaluate("scrollTo(0, 300)")
    clear.click()
    assert page.evaluate("scrollY") == 300
    drop.click()
    clear.press("Escape")
    expect(drop).to_be_focused()


def test_private_watch_report_filters_and_evidence_on_a_phone(report_page, tmp_path):
    page = report_page
    page.set_viewport_size({"width": 360, "height": 780})
    baseline = {"run_id": "first-run", "started_at": "2026-03-01T10:00:00Z"}
    target = {
        "run_id": "second-run",
        "started_at": "2026-03-02T10:00:00Z",
        "source_name": "demo",
        "scope": {"description": "all pages"},
    }
    alerts = [
        Alert(
            kind,
            "url:https://example.test/" + "x" * 85,
            "Same item",
            "first-run",
            "second-run",
            999,
            449,
            "EUR",
            "EUR",
            "Out of Stock",
            "In Stock",
        )
        for kind in ("price_drop", "restock")
    ]
    (tmp_path / "watch.html").write_text(
        render_watch_report(baseline, target, alerts), encoding="utf-8"
    )
    page.goto("https://reports.test/watch.html")
    expect(page.get_by_role("listitem")).to_have_count(2)
    page.get_by_text("Price drops 1").click()
    expect(page.get_by_role("listitem")).to_have_count(1)
    expect(page.get_by_text("9.99 EUR → 4.49 EUR")).to_be_visible()
    page.keyboard.press("ArrowRight")
    expect(page.get_by_text("Out of Stock → In Stock")).to_be_visible()
    expect(page.get_by_text("9.99 EUR → 4.49 EUR")).to_be_hidden()
    page.get_by_text("Evidence runs").click()
    expect(page.get_by_text("first-run")).to_be_visible()
    expect(page.get_by_text("second-run")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
