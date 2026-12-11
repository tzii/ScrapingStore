# collected-data

This branch is written only by the `Collect` workflow (`.github/workflows/collect.yml` on
`main`), once a day. Nothing here is edited by hand.

| Path | What it is |
|---|---|
| `itch/data/products.db` | ScrapingStore ledger for itch.io top sellers (feed pages 1-2): every run, its observations and the raw feed XML |
| `itch/data/runs/*.json` | One manifest per run: status, pages, timings, robots.txt check, errors |
| `itch/raw/top-sellers-page-*.xml` | The feed pages of the latest run, so `git log -p itch/raw` shows what itch.io changed |
| `sandbox/data/products.db` | Daily control run on sandbox.oxylabs.io (a static store), observations only |
| `sandbox/data/runs/*.json` | Its manifests |

To inspect a ledger, check out this branch and point ScrapingStore at it:

```
git worktree add ../collected collected-data
SCRAPINGSTORE_HOME=../collected/itch scrapingstore runs
SCRAPINGSTORE_HOME=../collected/itch scrapingstore diff @prev @latest
SCRAPINGSTORE_HOME=../collected/itch scrapingstore blame <product>
SCRAPINGSTORE_HOME=../collected/itch scrapingstore reparse <run>
```

The control is expected to show 0 price and 0 stock changes between consecutive runs, and an
exact match with the ground truth in `tests/fixtures/oxylabs_sandbox/expected.json`; the
workflow fails when it does not.
