# Oxylabs sandbox ground truth

Raw HTML from <https://sandbox.oxylabs.io>, saved byte for byte, plus the expected values
derived from it. Used by `tests/test_sandbox_ground_truth.py`.

| Path | What it is |
|---|---|
| `listing/page-1.html`, `listing/page-2.html` | `/products` and `/products?page=2`: the 64 cards the scraper parses |
| `products/<id>.html` | The detail page of each of those 64 products |
| `fetch_log.json` | URL, HTTP status, time, size, SHA-256, ETag and User-Agent of every request |
| `expected.json` | Name, price in cents, currency, stock and category list per product |

## How it was made

1. `python scripts/sandbox_fixtures.py` downloaded the pages on 2026-12-11 with the project's
   User-Agent, one request at a time, at least 1.5 s apart (`fetch_log.json` records the
   smallest gap).
2. `python scripts/sandbox_truth.py` built `expected.json`. It imports only the standard
   library and reads each fact from the product's detail page, never from the listing card.
   Each fact has to agree across the places the page states it, or the build fails:

   | Fact | Detail-page sources that must agree |
   |---|---|
   | name | `<h2 class="title">`, `og:title`, `__NEXT_DATA__` `game.game_name` |
   | price, currency | `og:price` + `og:currency`, visible `<div class="price">` |
   | stock | `og:availability` (`InStock`/`OutOfStock`), visible `<p class="availability">`, `game.inStock` |
   | categories | `og:genre`, `game.genre` |

   The detail pages carry no `itemprop` microdata; `og:availability` is their
   machine-readable stock field.

`python scripts/sandbox_truth.py --check` fails if `expected.json` no longer matches the
fixtures. The files are marked `-text` in `.gitattributes` so Git never rewrites their line
endings, and the test checks every file against the SHA-256 in `fetch_log.json`.

## Second record

The December 2025 export in git (`git show d2c1500:data/products_raw.csv`) agrees with
`expected.json` on all 64 names, prices and stock values, compared by listing position.
`scripts/sandbox_accuracy.py --archive` repeats that comparison.

The sandbox is a fixed demo catalogue: on these pages odd product ids are in stock and even
ids are out of stock, and all 64 prices are the same as in the December 2025 export.
