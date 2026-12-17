# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Fixed
- **Stock is no longer guessed from "Add to Basket".** The sandbox shows that button on every card, so 3.0 saved every listed product as In Stock: 32 of 64 were wrong on pages 1-2 (16 of 32 on page 1). Listing cards without a stock field now save `Unknown` with the reason, and button text is never read as stock. Names and stock text on a card are read only from what the markup shows (the shown title names the product, and the links around and inside every shown title, together with every shown header link, identify it; two different shown titles, links that disagree, or a `data-product-id` that disagrees with the ID in the link's path, query string or not, reject the card), and every stock statement on a card must agree, or stock is `Unknown`: a machine-readable value such as `data-availability` counts separately from the text the same element shows, and the card element's own attributes count too. Stock text counts only as plain, present-tense statements, read sentence by sentence ("In stock", "Only 3 left in stock", "Out of stock", "Sold out", "This product is not in stock", and the schema.org values InStock, OutOfStock and SoldOut); any other sentence about stock ("In stock tomorrow", "Back in stock Monday", "May be in stock", "Notify me if out of stock", "No longer out of stock", a count of zero, with a sign or with a fractional part such as "Only 0 left", "-1 in stock", "0.5 in stock", ".5 in stock" or "0..5 in stock", a count of what is left such as "Only zero left", "None left" or "No more units left", or a question such as "Out of stock?") makes the stock `Unknown`, whichever way it leans; "left" or "remaining" with no quantity ("See image on the left"), after a span of time ("2 days remaining to order", "5 h remaining") or as a direction ("See image 2 on the left", "Picture 2 at top left", and "Image 2 is top left", "Image 2 is left of center", "Image 2 is left-aligned" or "See Fig. 3 upper left", since an image's number followed by a direction counts nothing; "Only 1 tank top left", "Black frame 0 units left" and "Of the frames 0 are left" are still counts) is not about stock, and the full stop after a price ("Price $9.99. In stock.") still ends its sentence. Text is read in its plain Unicode form, so fullwidth or other script digits and question marks ("３ in stock", "Out of stock？", the Greek question mark) count as their ASCII forms. "Notify me when back in stock" supports an out-of-stock statement and contradicts an in-stock one.
- **Categories are kept as a list.** 3.0 joined a card's tags into one string (`Action Platformer 3D`), matching 0 of 64 products. Products and observations now store every tag in `categories` (a JSON column, added to existing databases automatically); `category` is the first tag.

### Added
- `scrape --stock-from-details` reads stock from each product's detail page, one request per product URL spaced by `--delay`. Stock is set only when the page's title names the product and its `og:availability` agrees with the visible text (text the markup hides, including hidden parts inside a shown element, does not count; all visible availability texts, in every shown product block, must agree; and the shown titles must name one product). Redirects are not followed, a 429/5xx cooldown also delays the next product, and no request starts, or is used, after `--run-timeout`. Repeated cards share one request; the detail record follows the first card. The pages are archived, and `reparse` applies the same rules to what the run recorded: a failed or unarchived page stays `Unknown` and keeps the run partial. `--json-progress` streams a `detail` event per page.
- `smells` warns when most stock values came from purchase-button text (`stock_from_button_text`), which flags runs saved by 3.0.
- `reparse` reports stock and category differences.
- Ground-truth fixtures for sandbox listing pages 1-2 and all 64 detail pages, with a test that compares every parsed field (`tests/test_sandbox_ground_truth.py`).

### Changed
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
