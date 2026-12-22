# ScrapingStore 3.1.0

ScrapingStore 3.1.0 fixes wrong stock values saved by 3.0.0, adds an itch.io source, enforces robots.txt, and corrects how the report compares runs.

## Upgrade if you use stock data

3.0.0 read the "Add to Basket" button as "In Stock". The sandbox shows that button on every product, so every listed product was saved as in stock: 32 of the 64 on pages 1-2 were wrong. 3.1.0 never reads stock from button text. A listing card that doesn't state its stock is saved as `Unknown`, and `scrape --stock-from-details` reads the stock from each product's own page.

## Migration and compatibility

- **Existing databases** open as they are, and the new `categories` column is added automatically. Back up the database first.
- **Runs saved by 3.0.0 keep their old stock values.** `scrapingstore smells` warns about stock taken from button text, and `scrapingstore reparse <run>` shows what the current parser reads from the archived pages. Collect again to correct them: in 3.1.0, `reparse <run> --apply` saves a corrected run, but `export` keeps the old values until the next collection, and the report may too.
- **The first run after upgrading** shows stock going from In Stock to Unknown and fuller category lists. That is the correction, not a change in the store.
- **robots.txt is now enforced.** `scrape` stops before saving anything when robots.txt forbids page 1 or can't be read because of a server error.
- **Python 3.10+**, as before. `idna` is a new declared dependency.

## Validation

- Full test suite, including the Chromium report tests (`pytest --run-browser`: 779 tests).
- Static checks: `ruff check`, `ruff format --check` and `mypy scrapingstore`.
- CI builds the wheel and installs it into clean environments on Linux and Windows (Python 3.10 and 3.13).
- Upgrade check: a database saved by the published 3.0.0 wheel was opened, compared, reparsed and added to with 3.1.0.
- Daily collection since 17 December 2026: every itch.io run matches its archived RSS, and the sandbox control shows no changes.

## Rollout

1. Merge the release pull request once all CI checks pass, including the clean wheel install matrix.
2. Tag `v3.1.0` on the merge commit and publish it on GitHub Releases with the wheel and source archive (`python -m build`).
3. Install the published wheel in a clean environment and run `scripts/wheel_smoke.py`.
