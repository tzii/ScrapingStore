# ScrapingStore 3.1.1

ScrapingStore 3.1.1 fixes `reparse --apply`, which saved a corrected run but could leave the old values in the catalog, `export` and the report.

## What was wrong

- **Catalog and `export`** kept the old values until the next collection, because the corrected products were stamped slightly earlier than the originals.
- **`@latest`, `diff` and the report** could use the old run, because both runs start at the same time and their order fell to their random IDs.

A corrected run now replaces the values read from the same run and counts as newer than it. Products a later run has seen keep that run's values.

## Upgrading

- **From 3.1.0:** no database changes. If you used `reparse --apply` and haven't collected since, run it again on the same run to correct the catalog and `export`.
- **From 3.0.0:** back up your database first; the new `categories` column is added automatically. 3.0.0 saved listed products as In Stock because of their "Add to Basket" button. Collect again, or run `scrapingstore reparse <run> --apply`, to replace those values with `Unknown`; `scrape --stock-from-details` reads the real stock. The first comparison then shows stock going from In Stock to Unknown, which is the correction, not a change in the store. robots.txt is also enforced since 3.1.0.

## Validation

- Full test suite, including the Chromium report tests (`pytest --run-browser`: 783 tests).
- Static checks: `ruff check`, `ruff format --check` and `mypy scrapingstore`.
- CI builds the wheel and installs it into clean environments on Linux and Windows (Python 3.10 and 3.13).
- Upgrade check: databases saved by the published 3.0.0 and 3.1.0 wheels were corrected with `reparse --apply`.

## Rollout

1. Merge the release pull request once all CI checks pass, including the clean wheel install matrix.
2. Tag `v3.1.1` on the merge commit and publish it on GitHub Releases with the wheel and source archive (`python -m build`).
3. Install the published wheel in a clean environment and run `scripts/wheel_smoke.py`.
