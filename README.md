# collected-data

This branch is written only by the `Collect` workflow (`.github/workflows/collect.yml` on
`main`), on its daily schedule or when started by hand; each commit says which (`trigger:`).
Nothing here is edited by hand.

| Path | What it is |
|---|---|
| `itch/data/products.db` | ScrapingStore ledger for itch.io top sellers (feed pages 1-2): every run, its observations and the raw feed XML |
| `itch/data/runs/*.json` | One manifest per run: status, pages, timings, robots.txt check, errors |
| `itch/raw/top-sellers-page-*.xml` | The feed pages of the latest run (exactly that run's pages), so `git log -p itch/raw` shows what itch.io changed |
| `itch/raw/top-sellers-run.json` | Which run those files are: run ID, start time, status, and each page's HTTP status and SHA-256 |
| `sandbox/data/products.db` | Control run on sandbox.oxylabs.io (a static store), observations only (pages keep a checksum, not their HTML) |
| `sandbox/data/runs/*.json` | Its manifests |

To inspect a ledger, check out this branch and point ScrapingStore at it:

```
git worktree add ../collected collected-data
SCRAPINGSTORE_HOME=../collected/itch scrapingstore runs
SCRAPINGSTORE_HOME=../collected/itch scrapingstore diff @prev @latest
SCRAPINGSTORE_HOME=../collected/itch scrapingstore blame <product>
SCRAPINGSTORE_HOME=../collected/itch scrapingstore reparse <run>
```

The control is expected to show 0 price and 0 stock changes (and no other field changed)
between consecutive runs, each of which must match the ground truth in
`tests/fixtures/oxylabs_sandbox/expected.json` exactly; the workflow fails when it does not,
and that day's report is not published.
