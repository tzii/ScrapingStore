# ScrapingStore

![Python](https://img.shields.io/badge/Python-3.9+-3776AB?style=flat&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green.svg)
![Version](https://img.shields.io/badge/Version-3.1.1-d4a843)

**Collect product prices and stock from online stores, keep every run, and see what changed.**

ScrapingStore saves each collection as a separate run in SQLite, together with the raw HTML of every page. A price it can't read is stored as unknown, never as zero. A product that isn't seen in a run is reported as not seen, never as sold out. When a run reads far fewer prices than usual, it is marked `degraded` and isn't published unless you ask for it. You can `diff` two runs, `blame` a product's fields, and `reparse` old runs with a newer parser.

**[Demo report](https://tzii.github.io/ScrapingStore/demo/)**: five weekly runs of a simulated store (`MockMarket`), built offline with `scrapingstore demo`.

**[Live report](https://tzii.github.io/ScrapingStore/)**: itch.io top sellers, from [the real collections saved so far](#real-data-the-itchio-collection). 72 listings verified against archived RSS in the first production collection (17 December 2026): title, URL, price and currency. That shows the extraction is accurate, not that the prices itch.io publishes are right.

[![The demo report: a sentence summarising the latest run, charts of typical price change, price changes and stock per run, then one row per product and one column per run](assets/report.png)](https://tzii.github.io/ScrapingStore/demo/)

*The demo report, with data from the simulated store. Click the picture to open it.*

<details>
<summary><strong>Each number in the summary filters the table</strong></summary>

![The report filtered to the six products whose price dropped in the latest run](assets/report_dropped.png)

</details>

<details>
<summary><strong>Prices by category, restock times and notes, dark theme</strong></summary>

![Current prices as dots grouped by category, next to a histogram of how long products stayed sold out and notes about a degraded run and products no longer seen](assets/report_dark.png)

</details>

---

## What it does

- **A one-page HTML report** that opens offline, with no external scripts, styles or fonts, in light and dark themes. The first sentence says what changed in the latest run, and each count in it filters the table and dims unrelated dots below. Under it, three charts with synchronized hover crosshairs show how much a typical price has moved since the first run, how many prices dropped or rose in each run, and how much was in stock (or, for a store that never says, which products appeared and which weren't seen). The table has one row per product and one column per run, showing price drops ▼, rises ▲, sold-out stretches and unreadable prices, with `/` keyboard search and reduced-motion-safe animations. Every detail opens by pointing, by tapping, or with Tab and the arrow keys. On a phone the table comes first and the charts fold away below it. Below it are current prices by category, a histogram of how long products stayed sold out, and notes on degraded runs and products that stopped appearing. Download CSV exports the rows you filtered.
- **Careful comparisons.** The summary only compares the last two runs, and only products with a stable ID, the same way `diff` does. If a price changed across a run that couldn't read it, the report marks it ▽ or △ instead of guessing which run it changed in.
- **Data checks (`smells`).** Flags placeholder images, stock read from "Add to Basket" button text, stock that alternates by position, prices that all end in `.99`, identical timestamps, missing product IDs, and a shifted price distribution compared with the last complete run.
- **A CLI built around runs:** `scrape` (`collect`), `runs` (`log`), `inspect-run` (`show`), `diff`, `watch`, `blame`, `reparse`, `smells`, `doctor`, `demo`, `generate-report` (`report`), `export`, `serve` and `tui`. Runs can be named by short ID, `@latest` or `@prev`.
- **Adapters and transports.** Oxylabs sandbox, itch.io RSS feeds, Schema.org JSON-LD, TOML recipes and a seeded `MockMarket` (the offline demo), fetched over HTTP, a Playwright browser, or replayed from the archive. `--type auto` tries HTTP first and falls back to the browser.
- **Polite by default.** Every request carries the project's User-Agent and is checked against the site's robots.txt first (RFC 9309, wildcards included); a forbidden page is never requested, redirects are not followed, requests go one at a time, and each request to the site (robots.txt, listing and detail pages, and in the browser every script and data request a page makes) starts at least `--delay` after the previous one finished (a robots.txt `Crawl-delay` or a server's `Retry-After` on any response that asks for longer wins).

---

## Quick start (no network needed)

```bash
git clone https://github.com/tzii/ScrapingStore.git
cd ScrapingStore
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install .

# 1. Build the demo report from a simulated store (no network or browser)
scrapingstore demo --open

# 2. Or collect real pages (HTTP first, Playwright only if needed)
scrapingstore scrape --pages 5

# 3. Look at the saved runs
scrapingstore runs
scrapingstore diff @prev @latest
scrapingstore blame "Super Mario"
scrapingstore smells
scrapingstore reparse @latest
scrapingstore doctor
scrapingstore serve --open
```

The sandbox's listing pages don't show stock, so a plain `scrape` saves it as `Unknown`. To read it from each product's own page (one extra request per product, spaced by `--delay`):

```bash
scrapingstore scrape --pages 2 --delay 1.5 --stock-from-details
```

itch.io publishes its browse pages as RSS, and allows collecting them (its robots.txt only excludes search, downloads, checkout and embeds). Games are digital, so stock is stored as `Unknown`; prices change when sales start and end:

```bash
scrapingstore scrape --source itch --type static --pages 2 --delay 2
```

For storefronts that need JavaScript, install Chromium for Playwright:

```bash
playwright install chromium
scrapingstore scrape --type browser --pages 5
```

---

## Watch saved runs for price drops and restocks

Create a local `watchlist.toml` in your working directory. Each `[[watch]]` chooses one product selector. Use an exact `source_key` or `source_id` (a string), a `product_url`, or a case-insensitive `title` pattern with `*` and `?`. Matches use the later title. ScrapingStore always joins the two observations by stable source key.

```toml
[[watch]]
title = "*Deluxe*"
currency = "EUR"
target_minor = 1500
min_drop_percent = 20
restock = true

[[watch]]
source_id = "1007"
price_drop = false
restock = true
```

The first rule watches for a drop from above €15 to €15 or less, with a discount of at least 20% from the earlier price. It also reports restocks at **any** price. The second rule watches only stock. Omit the price filters for any confirmed drop. A target uses integer minor units and requires a three-letter currency. The optional percentage is a whole number from 0 to 100.

```bash
scrapingstore watch --preview
scrapingstore watch @prev @latest --file watchlist.toml --report data/watch.html
scrapingstore watch --json
```

The command reads two saved runs offline. Both must be complete, pass the quality gate, cover the same source and scope, and have accepted observations. Give the earlier run first. Watch treats host case and default ports as equivalent. Paths, queries and fragments such as `#variant=blue` distinguish variants. The itch.io feed ignores fragments and also recognizes equivalent Unicode and ASCII host spellings. When a store reuses an ID across different pages, Watch skips that pair. A price drop needs two known prices in the same currency. Only **Out of Stock → In Stock** counts as a restock. A missing listing, a returning listing and unknown stock cannot establish one. The daily itch.io feed only provides price evidence. For an offline example with stock, run `scrapingstore demo --epochs 2`, then `DB_NAME=demo_market.db scrapingstore watch --preview` with `title = "*"` and `restock = true`.

The CLI and JSON show each event once per watchlist, product, run pair and event type. A small SQLite file next to the watchlist (`watchlist.toml.seen.sqlite3`) remembers successful deliveries. Use `--preview` to see all matches without changing this file. If the receipt file is damaged, restore it from backup to preserve delivery history. The optional HTML dashboard always shows all matches for the pair, with filters and the full evidence run IDs. Keep personal rules, receipts and reports local. The scheduled job never reads them.

## Real data: the itch.io collection

`.github/workflows/collect.yml` is scheduled once a day (07:23 UTC), can also be started by hand, and commits its ledgers to the [`collected-data`](https://github.com/tzii/ScrapingStore/tree/collected-data) branch, git-scraping style. Each commit says what triggered it (`schedule` or `workflow_dispatch`):

- **itch.io top sellers**, feed pages 1-2 (72 games). The raw feed of each run is kept in the ledger and as plain XML (`itch/raw` holds exactly the latest run, named in `top-sellers-run.json`), so `git log -p itch/raw` shows what itch.io changed, independently of the parser.
- **A control on a store that never changes.** The Oxylabs sandbox is collected with `--stock-from-details` and checked by `scripts/sandbox_control.py`, which reads SQLite without importing ScrapingStore. It requires the latest and the previous run each to match the ground truth exactly (64 products, every field), with 0 price and 0 stock changes (and no other field changed) between them. If the collector itself drifted, this is where it shows, so a change reported for itch.io can be trusted.

To watch a local copy of the scheduled data, follow the [ledger checkout instructions](https://github.com/tzii/ScrapingStore/tree/collected-data) and run `SCRAPINGSTORE_HOME=../collected/itch scrapingstore watch --preview` from your own workspace. Refresh that checkout to pick up later runs.

The workflow also builds the report from the itch.io runs, labelled with their date range, but only on a day when both collections, the control and the save succeeded. It publishes to GitHub Pages, with the MockMarket demo at `/demo/`. In a fork, that needs the Pages source set to GitHub Actions and the variable `PAGES_FROM_ACTIONS` set to `true`.

---

## Architecture

```mermaid
flowchart TD
    CLI["CLI, TUI and local server (scrapingstore/cli/)"] --> Transport["Transports: HTTP · Browser · Archive replay"]
    Transport --> Adapters["Adapters: Oxylabs · itch.io RSS · JSON-LD · TOML recipe · MockMarket"]
    Adapters --> Quality["Quality gate and data checks (scrapingstore/quality/)"]
    Quality --> Ledger[("SQLite: runs, pages, raw .html.gz, observations")]
    Ledger --> Analytics["Analytics: exact price diffs, restock times, possibly delisted"]
    Analytics --> Report["Single-file HTML report (scrapingstore/report/)"]
    Ledger --> CSV["Formula-safe Power BI CSV"]
```

---

## Documentation

- **[How ScrapingStore handles uncertain data (`docs/CONCEPTS.md`)](docs/CONCEPTS.md)**: unknown prices, unseen products, quality gates, data checks and reparsing.
- **[Reference (`docs/REFERENCE.md`)](docs/REFERENCE.md)**: commands, environment variables, TOML recipes, Docker and tests.
- **[Changelog (`CHANGELOG.md`)](CHANGELOG.md)**: release history from 1.0.0 to 3.1.1.

---

## License

MIT License. See [LICENSE](LICENSE).
