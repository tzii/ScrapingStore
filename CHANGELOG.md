# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Fixed
- **Stock is no longer guessed from "Add to Basket".** The sandbox shows that button on every card, so 3.0 saved every listed product as In Stock: 32 of 64 were wrong on pages 1-2 (16 of 32 on page 1). Listing cards without a stock field now save `Unknown` with the reason, and button text is never read as stock. Names and stock text on a card are read only from what the markup shows (the first shown title names the product, and the link around that title identifies it), and every stock statement on a card must agree, or stock is `Unknown`: a machine-readable value such as `data-availability` counts separately from the text the same element shows. Negated and conditional phrases ("No longer in stock", "Not currently in stock", "Notify me when back in stock", "In stock soon") are never read as In Stock.
- **Categories are kept as a list.** 3.0 joined a card's tags into one string (`Action Platformer 3D`), matching 0 of 64 products. Products and observations now store every tag in `categories` (a JSON column, added to existing databases automatically); `category` is the first tag.

### Added
- `scrape --stock-from-details` reads stock from each product's detail page, one request per product URL spaced by `--delay`. Stock is set only when the page's title names the product and its `og:availability` agrees with the visible text (text the markup hides, including hidden parts inside a shown element, does not count, and all visible availability texts must agree). Redirects are not followed, a 429/5xx cooldown also delays the next product, and no request starts, or is used, after `--run-timeout`. Repeated cards share one request; the detail record follows the first card. The pages are archived, and `reparse` applies the same rules to what the run recorded: a failed or unarchived page stays `Unknown` and keeps the run partial. `--json-progress` streams a `detail` event per page.
- `smells` warns when most stock values came from purchase-button text (`stock_from_button_text`), which flags runs saved by 3.0.
- `reparse` reports stock and category differences.
- Ground-truth fixtures for sandbox listing pages 1-2 and all 64 detail pages, with a test that compares every parsed field (`tests/test_sandbox_ground_truth.py`).

- **itch.io source (`--source itch`).** Reads itch.io browse feeds (default: top sellers): name, price and currency, the game's URL as its ID, and genre from the title. Stock is `Unknown`, with the reason: games are digital. A price is used only with its `<currency>` element (no currency is ever assumed; the raw price is the feed's own text), and a feed that declares a DTD is refused in any encoding. `reparse` now picks the adapter that collected a run from its manifest.
- **robots.txt is enforced.** `scrape` checks robots.txt before page 1, every later page and every detail page, and in the browser before every request a page makes (scripts and data too), judging the URL as it will be sent (`/a/../b` is `/b`; a path sent with a literal `..`, as from `%2e%2e`, or with repeated slashes must also pass as a server may resolve it), using RFC 9309 rules: the product-token group (Crawl-delay lines do not split it), the most specific match on the canonical form (`%70` is `p`; `%2A` and `%24` are a literal `*` and `$`), `*` and `$` wildcards, a UTF-8 byte order mark ignored, redirects followed hop by hop (up to five, each spaced like any request), a 4xx meaning no rules, and an unreachable file, a 5xx, a 429 or more than five redirects meaning do not crawl. A forbidden page 1 exits 1 before anything is saved, and `doctor --probe` skips its page-1 request when robots.txt forbids it. A `Crawl-delay` longer than `--delay` wins, page 1 is spaced after the robots.txt response, and the check is recorded in the run manifest.
- **Request spacing holds on the wire.** One clock spaces every request a run sends to the site: robots.txt, every listing request (each page, each retry, both transports in auto mode) and every detail page. Each starts at least `--delay` after the previous one started and after its response arrived; a 429/5xx cooldown (its `Retry-After`, or the backoff) only adds to that, and still holds the next request back when the failed page is not retried, a detail page after the last listing page included. In auto mode the probe is page 1 of the run (it is not requested twice) and one deadline covers the whole run. In the browser, page loads go one at a time however many pages render at once (the next starts only after the previous response is in, and the wait for a turn is not taken from the navigation timeout). Listing redirects are not followed in either transport (the target would skip its robots.txt check): the page fails and records where it pointed. In the browser that includes a page that redirects itself (a script or meta refresh).
- **Daily collection** (`.github/workflows/collect.yml`): itch.io top sellers and a sandbox control, committed to the `collected-data` branch. `scripts/sandbox_control.py` fails the run unless both the latest and the previous sandbox run match the ground truth exactly and nothing (price, stock, name, currency, URL, categories) changed between them. `scripts/export_raw_pages.py` writes exactly the latest run's raw pages to plain files, with an index naming the run. Each collection has a 10-minute `--run-timeout`, well inside the job's 30, so a hung run still ends and is saved. `scripts/check_latest_run.py` fails the itch.io step unless its run is complete with at least one game (an empty feed page is a valid end of a feed, not a day's data). The report is built and deployed only when both collections, the control and the save succeeded.
- `generate-report --scope` labels the report (also a single-run report), with `{first}`, `{last}` and `{runs}` filled in from the runs shown, and `--output` picks the file.
- `scripts/sandbox_accuracy.py --strict` exits 1 unless a run matches the ground truth exactly.

### Changed
- `diff` and the TUI print prices in their own currency ($, £, or the code) instead of always €.
- `--no-archive-html` keeps each page's checksum (`content_sha256`) but no archive reference, and the ledger refuses to save a reference to HTML it does not hold, or a manifest whose checksums disagree: a page's `content_sha256` and archive reference must match each other and the HTML saved for it, and each detail page's HTML is checked against that page's own entry.
- Parser version 3.1. The quality gate compares stock coverage only with earlier runs that read stock the same way (same parser version and stock source), so the stock change above is not reported as selector drift; price, image and identity coverage still use every earlier complete run.
- `diff` reports a change of category tags (any tag added or removed); runs saved before every tag was kept are compared on their one category.
- A product repeated within a run with different category tags is reported as conflicting (the run is partial), like a repeat with a different price or stock.
- `smells` also flags stock taken from purchase text joined with other controls (`Add to Basket View details`).

## [3.0.0] - 2026-11-25

### Major Upgrades
- **Proper `scrapingstore` package architecture:** Eliminated `site-packages` top-level namespace pollution; split cleanly into `sources/`, `transport/`, `ledger/`, `quality/`, `analytics/`, `report/`, and `cli/`.
- **Single-file offline report:** One HTML page with no external scripts, styles or fonts replaces the 2.x modern and terminal dashboards, with refined light and dark themes, a hairline masthead, and subtle reduced-motion-safe entrance/scroll animations. The first sentence summarises the latest run and each count in it filters the table with tactile active highlights. Three charts with synchronized hover crosshairs and focus dimming follow it: how much a typical price has moved since the first run, price drops and rises per run, and stock per run. The table has one row per product and one column per run (up to 12), with price drops and rises, sold-out stretches, unreadable prices, degraded runs, and `/` keyboard search. Below it: current prices by category (dots dim to match the table's filter and highlight on hover), a histogram of how long products stayed sold out, notes (degraded runs, products no longer seen, data checks), CSV export of the filtered rows, and a ~12× smaller dictionary-encoded columnar bundle.
- **Careful run-to-run changes:** Summary counts compare only the last two runs and only products with a stable ID, matching `compare-runs`. A price that changed across a run that couldn't read it is marked ▽/△ instead of being attributed to a run. The KS price-shift check compares against the last complete run, so a degraded run doesn't read as a market shift.
- **Typed SQLite Ledger & Content-Addressed Raw HTML Archive:** Added typed columns on `CollectionRun`, `ProductObservation`, `PageRecord` (with latency/bytes/fingerprint), integer minor units (`price_minor`), and gzipped `RawPageBlob` storage powering **`scrapingstore reparse`**.
- **Quality Gates & Auto Data Forensics (`smells`):** Detect silent selector drift (`degraded` status, exit code 3) and automatically flag lazy-load placeholder images, synthetic positional stock alternation, discrete `.99` pricing ladders, batch timestamps, weak identities, and KS distribution shifts.
- **Pluggable Adapters & Built-in Mock Market (`scrapingstore demo`):** Fixed Oxylabs lazy-load image extraction (`data-src`/`srcset` + placeholder rejection) and recovered 23 genres from `/assets/*.svg`; added universal Schema.org `JsonLdAdapter`, declarative TOML `RecipeAdapter`, `--type auto` smart transport fallback, route-blocking Playwright optimization, and a deterministic 5-epoch `MockMarket`.
- **Git-for-the-Shelf CLI, local server & TUI:** Added short run IDs (`@latest`, `@prev`, prefix matching), Rich live progress, `diff`, `blame`, `reparse`, `smells`, `doctor`, `demo`, `serve` (rebuilds the report on every page load), and `tui`.
- **Security, Hygiene & Tooling:** Enabled Jinja autoescape, added server CSV formula-injection escaping, atomic file writes, cwd-aware lazy config, honest default `User-Agent`, `.dockerignore` + non-root Docker user, Ruff linting, pure-Python core analytics (pandas now optional), and untracked 21 MB of orphaned v1.0 artifacts under `data/`.

### Removed
- The terminal-style report (`dashboard_terminal.html`), `generate_terminal_dashboard`, and the `terminal_dashboard_html_path` / `docs_terminal_dashboard_html_path` settings. The 2.x imports in `visualization/`, `main.py` and `config.py` still work and raise a `DeprecationWarning`; `generate_terminal_dashboard` now writes the standard report. The GitHub Pages `dashboard_terminal.html` redirects to the report.

## [2.0.1] - 2026-09-08

- Show original UTC collection dates, median EUR price, separate high-price outliers, and observation freshness.

## [2.0.0] - 2026-09-08

- Introduced `ScrapeRunResult`, nullable unknown prices, immutable per-run observation history, and `compare-runs`.

## [1.0.0] - 2025-12-11

- Initial release with Playwright/Requests scraping, cleaning, SQLite storage, and HTML dashboards.
