"""Build the expected values for the Oxylabs sandbox fixtures from the product detail pages.

Independent of the code under test on purpose: this file imports only the standard library
(no scrapingstore, no BeautifulSoup), and it reads each fact from the product's own detail
page, not from the listing card the scraper parses. Every fact must agree across at least
two places on the detail page, or the build stops:

    name          <h2 class="title">, og:title, __NEXT_DATA__ game.game_name
    price_minor   og:price (with og:currency), visible <div class="price"> text
    availability  og:availability, visible <p class="availability"> text, game.inStock
    categories    og:genre, game.genre   (both are Python-style list literals)

The listing pages only decide which products are in scope and their order.

Run from the repository root:
    python scripts/sandbox_truth.py            # rewrite expected.json
    python scripts/sandbox_truth.py --check    # exit 1 if expected.json is stale
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

BASE = "https://sandbox.oxylabs.io"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "oxylabs_sandbox"
OG_TITLE_SUFFIX = " | Oxylabs Scraping Sandbox"
VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
AVAILABILITY = {"InStock": "In Stock", "OutOfStock": "Out of Stock"}
VISIBLE_AVAILABILITY = {"in stock": "In Stock", "out of stock": "Out of Stock"}


class TruthError(ValueError):
    """Two places on the same page disagree, or a required fact is missing."""


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict[str, str], parent: Node | None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[Node | str] = []
        self.parent = parent

    @property
    def classes(self) -> list[str]:
        return self.attrs.get("class", "").split()

    def iter(self) -> Any:
        for child in self.children:
            if isinstance(child, Node):
                yield child
                yield from child.iter()

    def raw_text(self) -> str:
        parts: list[str] = []
        stack: list[Node | str] = [self]
        while stack:
            item = stack.pop()
            if isinstance(item, str):
                parts.append(item)
            else:
                stack.extend(reversed(item.children))
        return "".join(parts)

    def text(self) -> str:
        """Text content with runs of whitespace collapsed, as a browser would show it."""
        return " ".join(self.raw_text().split())


class TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {}, None)
        self.current = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {k: v or "" for k, v in attrs}, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.current.children.append(Node(tag, {k: v or "" for k, v in attrs}, self.current))

    def handle_endtag(self, tag: str) -> None:
        node: Node | None = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data: str) -> None:
        self.current.children.append(data)


def parse_html(raw: bytes) -> Node:
    builder = TreeBuilder()
    builder.feed(raw.decode("utf-8"))
    builder.close()
    return builder.root


def _only(nodes: list[Node], what: str) -> Node:
    if len(nodes) != 1:
        raise TruthError(f"expected exactly one {what}, found {len(nodes)}")
    return nodes[0]


def _meta(root: Node, prop: str) -> str:
    found = [
        n.attrs.get("content", "")
        for n in root.iter()
        if n.tag == "meta" and n.attrs.get("property") == prop
    ]
    if len(found) != 1 or not found[0]:
        raise TruthError(f"expected one non-empty <meta property={prop!r}>, found {found!r}")
    return found[0]


def _next_data(root: Node) -> dict[str, Any]:
    node = _only(
        [n for n in root.iter() if n.tag == "script" and n.attrs.get("id") == "__NEXT_DATA__"],
        "__NEXT_DATA__ script",
    )
    data: dict[str, Any] = json.loads(node.raw_text())
    return data


def _list_literal(raw: str, what: str) -> list[str]:
    value = ast.literal_eval(raw)
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise TruthError(f"{what} is not a list of names: {raw!r}")
    return value


def _agree(what: str, **sources: Any) -> Any:
    values = list(sources.values())
    if any(v != values[0] for v in values[1:]):
        raise TruthError(f"{what} disagrees between sources: {sources!r}")
    return values[0]


def _visible_price_minor(text: str) -> tuple[int, str]:
    """'1.234,99 €' -> (123499, 'EUR'). The sandbox shows EUR with a decimal comma."""
    match = re.fullmatch(r"(\d{1,3}(?:\.\d{3})*|\d+),(\d{2}) ?€", text)
    if not match:
        raise TruthError(f"unrecognised visible price {text!r}")
    return int(match.group(1).replace(".", "")) * 100 + int(match.group(2)), "EUR"


def _og_price_minor(raw: str) -> int:
    amount = Decimal(raw)
    minor = amount * 100
    if minor != minor.to_integral_value() or amount < 0:
        raise TruthError(f"og:price {raw!r} is not a whole number of cents")
    return int(minor)


def listing_ids(raw: bytes) -> list[str]:
    """Product ids in card order, cross-checked against the listing's own __NEXT_DATA__."""
    root = parse_html(raw)
    ids: list[str] = []
    for card in root.iter():
        if card.tag != "div" or "product-card" not in card.classes:
            continue
        hrefs = [
            n.attrs.get("href", "")
            for n in card.iter()
            if n.tag == "a" and "card-header" in n.classes
        ]
        match = re.fullmatch(r"/products/(\d+)", hrefs[0] if len(hrefs) == 1 else "")
        if not match:
            raise TruthError(f"product card without one /products/<id> link: {hrefs!r}")
        ids.append(match.group(1))
    embedded = [str(p["id"]) for p in _next_data(root)["props"]["pageProps"]["products"]]
    return list(_agree("listing order", cards=ids, next_data=embedded))


def detail_facts(raw: bytes, product_id: str) -> dict[str, Any]:
    root = parse_html(raw)
    data = _next_data(root)
    game = data["props"]["pageProps"]["game"]
    _agree("product id", url=product_id, next_data=str(game["id"]), query=data["query"]["id"])

    info = _only(
        [n for n in root.iter() if n.tag == "div" and "product-info-wrapper" in n.classes],
        "product-info-wrapper",
    )
    in_info = list(info.iter())
    title = _only([n for n in in_info if n.tag == "h2" and "title" in n.classes], "h2.title")
    og_title = _meta(root, "og:title")
    if not og_title.endswith(OG_TITLE_SUFFIX):
        raise TruthError(f"og:title {og_title!r} lacks the site suffix")
    name = _agree(
        "name",
        h2=title.text(),
        og_title=og_title[: -len(OG_TITLE_SUFFIX)].strip(),
        next_data=" ".join(str(game["game_name"]).split()),
    )

    price_node = _only([n for n in in_info if n.tag == "div" and "price" in n.classes], "div.price")
    visible_minor, visible_currency = _visible_price_minor(price_node.text())
    price_minor = _agree(
        "price_minor", og_price=_og_price_minor(_meta(root, "og:price")), visible=visible_minor
    )
    currency = _agree("currency", og_currency=_meta(root, "og:currency"), visible=visible_currency)

    if not isinstance(game["inStock"], bool):
        raise TruthError(f"game.inStock is not a boolean: {game['inStock']!r}")
    og_availability = _meta(root, "og:availability")
    if og_availability not in AVAILABILITY:
        raise TruthError(f"unknown og:availability {og_availability!r}")
    stock_node = _only(
        [n for n in in_info if n.tag == "p" and "availability" in n.classes], "p.availability"
    )
    visible_stock = VISIBLE_AVAILABILITY.get(stock_node.text().casefold())
    if visible_stock is None:
        raise TruthError(f"unknown visible availability {stock_node.text()!r}")
    availability = _agree(
        "availability",
        og_availability=AVAILABILITY[og_availability],
        visible=visible_stock,
        next_data="In Stock" if game["inStock"] else "Out of Stock",
    )

    categories = _agree(
        "categories",
        og_genre=_list_literal(_meta(root, "og:genre"), "og:genre"),
        next_data=_list_literal(str(game["genre"]), "game.genre"),
    )
    return {
        "id": product_id,
        "url": f"{BASE}/products/{product_id}",
        "name": name,
        "price_minor": price_minor,
        "currency": currency,
        "availability": availability,
        "categories": categories,
    }


def build_expected(fixtures: Path = DEFAULT_FIXTURES) -> dict[str, Any]:
    fixtures = Path(fixtures)
    log = json.loads((fixtures / "fetch_log.json").read_text(encoding="utf-8"))
    products: list[dict[str, Any]] = []
    files: dict[str, str] = {}
    for page in log["listing_pages"]:
        rel = f"listing/page-{page}.html"
        raw = (fixtures / rel).read_bytes()
        files[rel] = hashlib.sha256(raw).hexdigest()
        for position, product_id in enumerate(listing_ids(raw), start=1):
            detail_rel = f"products/{product_id}.html"
            detail_raw = (fixtures / detail_rel).read_bytes()
            files[detail_rel] = hashlib.sha256(detail_raw).hexdigest()
            products.append(
                {"page": page, "position": position, **detail_facts(detail_raw, product_id)}
            )
    ids = [p["id"] for p in products]
    if len(set(ids)) != len(ids):
        raise TruthError("a product appears on more than one listing page")
    fetched = sorted(str(r["started_at"]) for r in log["requests"])
    return {
        "source": BASE + "/products",
        "built_by": "scripts/sandbox_truth.py (standard library only; reads detail pages)",
        "fetched_between": [fetched[0], fetched[-1]],
        "user_agent": log["user_agent"],
        "fixture_sha256": files,
        "products": products,
    }


def render(expected: dict[str, Any]) -> str:
    return json.dumps(expected, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    parser.add_argument("--check", action="store_true", help="fail if expected.json is stale")
    args = parser.parse_args(argv)
    expected = build_expected(args.fixtures)
    text = render(expected)
    target = Path(args.fixtures) / "expected.json"
    if args.check:
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            print(f"{target} is stale; rerun scripts/sandbox_truth.py", file=sys.stderr)
            return 1
    else:
        target.write_text(text, encoding="utf-8", newline="\n")
    rows = expected["products"]
    in_stock = sum(p["availability"] == "In Stock" for p in rows)
    print(
        f"{len(rows)} products; {in_stock} in stock, {len(rows) - in_stock} out of stock; "
        f"{sum(len(p['categories']) for p in rows)} category tags",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
