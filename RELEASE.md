# ScrapingStore 3.2.0

ScrapingStore 3.2.0 adds offline price-drop and restock watchlists, a quieter mobile-first report with full keyboard and touch accessibility, faster catalog saves, and returning-product / headless Chromium fixes.

## What's new

- **`scrapingstore watch`:** checks a local TOML watchlist against two saved runs for confirmed price drops and restocks, includes evidence IDs, skips repeated alerts via a local receipt database, preserves product variants (`#variant=red` vs `#variant=blue`), and can render a private offline HTML watch dashboard.
- **Quieter, mobile-first report:** fewer borders and decoration, larger thinned chart labels, products before folded charts on phones, tap/keyboard tooltips (`Tab` + arrows + `Esc`), preserved keyboard focus across filters/resizes, and returning products shown in the changes table.
- **Reliability & speed:** single prepared statement for catalog saves, `doctor` checks headless Chromium (`--only-shell`), HTTP scraper requests complete pages when reused, and `"Other"` category is no longer duplicated when there are more than ten categories.

## Upgrading

- **From 3.1.x:** no database schema changes. Existing watchlists are opt-in and local.

## Validation

- Full test suite, including browser and watchlist tests.
- Static checks: `ruff check`, `ruff format --check`, and `mypy scrapingstore`.
- CI builds the wheel and installs it into clean environments on Linux and Windows (Python 3.10 and 3.13).

## Rollout

1. Push the release commit to `main` and confirm all CI checks pass, including the clean wheel install matrix.
2. Tag `v3.2.0` on the verified commit and publish it on GitHub Releases with the wheel and source archive (`python -m build`).
