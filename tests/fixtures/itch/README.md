# itch.io RSS fixtures

Three itch.io browse feeds, saved byte for byte on 2026-12-11 (between 13:59 and 14:03 UTC)
while checking whether itch.io allows collection:

| File | Feed | Items |
|---|---|---|
| `top-sellers-page-1.xml` | https://itch.io/games/top-sellers.xml | 36 |
| `top-sellers-page-2.xml` | https://itch.io/games/top-sellers.xml?page=2 | 36 |
| `on-sale-page-1.xml` | https://itch.io/games/on-sale.xml | 36 |

They cover the cases the parser has to get right: regular and discounted prices (`[20% Off]`,
and `[0% Off]`), free games (`[Free]`, `<price>$0.00</price>`), prices in EUR written as
`15.00€` and in GBP, games with no genre token, and browser games whose `<platforms>` say
`html` while the title still lists download platforms.

`tests/test_itch_feed.py` checks the files against these SHA-256 hashes, so an edit shows up:

```
58b464d73fc7f93b37adf2b5f8a9c2e2ebcae9862383e80f533cd708b8d2d960  top-sellers-page-1.xml
d133dd7e7a4217b4fb4a083edf3fae6ea1bef01df5a627d97cf97b3358fc7630  top-sellers-page-2.xml
ca9702a787c3b752b029747cf5d94738a278c347ea48b4fd5159eabfb5f4362d  on-sale-page-1.xml
```

Permission evidence for collecting these feeds is in `scrapingstore/sources/itch.py`.
