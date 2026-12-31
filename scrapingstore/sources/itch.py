"""itch.io RSS feed adapter: real, changing prices from a store that allows collection.

itch.io publishes every browse page as an RSS feed (for example
https://itch.io/games/top-sellers.xml, paginated with ?page=N). Each <item> carries the
game's URL, plain title, current price, currency and, while a sale runs, the discount, the
full price and when the sale ends. Games are digital, so the feed has no stock field and
availability is stored as Unknown with that reason.

Permission evidence (checked 2026-12-11): https://itch.io/robots.txt disallows only
/embed/, /embed-upload/, /search, /checkout/, /game/download/, /bundle/download/,
/register-for-purchase/ and /email-feedback/; the feeds live under /games/. The terms of
service (https://itch.io/docs/legal/terms) have no clause on automated access; among
prohibited conduct, next to privacy rights, they list "Soliciting, harvesting or collecting
information about others". This adapter keeps game listings only: title, price, genre and
the game's URL (whose subdomain is the seller's page name), nothing about people.
"""

from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from typing import List, Optional, Tuple, Union
from urllib.parse import urlsplit, urlunsplit

import idna

from scrapingstore import PARSER_VERSION
from scrapingstore.ledger.models import Product
from scrapingstore.sources.base import ParsedPrice, default_page_url, parse_price
from scrapingstore.sources.results import PageResult

DEFAULT_FEED_URL = "https://itch.io/games/top-sellers.xml"
NO_STOCK_REASON = "digital product; the feed has no stock field"

_BRACKET_TOKEN = re.compile(r"\[([^\[\]]*)\]")
PLATFORM_TOKENS = frozenset({"Windows", "macOS", "Linux", "Android", "iOS"})
_DISCOUNT_TOKEN = re.compile(r"^\d{1,3}% Off$", re.IGNORECASE)
# The channel title names the page after the first: "Top selling games - Page 2 - itch.io".
_PAGE_MARKER = re.compile(r"\s-\sPage\s+(\d+)\s+-\s", re.IGNORECASE)


def _text(item: ET.Element, tag: str) -> Optional[str]:
    el = item.find(tag)
    if el is None or el.text is None:
        return None
    value = el.text.strip()
    return value or None


def itch_source_id(game_url: str) -> Optional[str]:
    """Stable id from a game URL: https://creator.itch.io/slug -> creator/slug. The host is
    read as a browser resolves it (_canonical_host), so every spelling of one host gives one
    id: "creator.itch.io.", "creator.itch.io\u3002", "CREATOR.itch.io", or a Unicode name
    and its xn-- form ("caf\u00e9" is "xn--caf-dma"). A port is kept only when it is not the
    scheme's default, and a user name is no part of the id."""
    try:
        parts = urlsplit(_split_credentials(game_url)[0])
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    host = _canonical_host(host) if host else None
    path = parts.path.strip("/")
    if not host or not path:
        return None
    host = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS.get(parts.scheme.lower()):
        host = f"{host}:{port}"
    if host.endswith(".itch.io") and host != "www.itch.io":
        return f"{host[: -len('.itch.io')]}/{path}"
    return f"{host}/{path}"


def feed_categories(item: ET.Element, plain_title: str, price_raw: Optional[str]) -> List[str]:
    """Genre tags from the item title, which reads
    "<plainTitle> [N% Off] [<price> or Free] [<genre>] [<platform>...]".

    The feed has no genre element, so the title's bracket tokens are the only source. The
    discount and price tokens are dropped, and so are the trailing download-platform tokens.
    (The <platforms> element cannot be used to count them: browser games list "html" there
    and still name their download platforms in the title.)
    """
    title = _text(item, "title") or ""
    rest = title[len(plain_title) :] if title.startswith(plain_title) else title
    tokens = [" ".join(t.split()) for t in _BRACKET_TOKEN.findall(rest)]
    if tokens and _DISCOUNT_TOKEN.match(tokens[0]):
        tokens = tokens[1:]
    if not tokens or tokens[0] not in {price_raw, "Free"}:
        return []
    tokens = tokens[1:]
    while tokens and tokens[-1] in PLATFORM_TOKENS:
        tokens.pop()
    return [t for t in tokens if t]


_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP"}
_CURRENCIES = ("EUR", "USD", "GBP")


def feed_price(price_raw: Optional[str], currency: str) -> ParsedPrice:
    """Parse <price> ("$2.99", "15.00€", "£17.50") in the currency <currency> states.

    The <currency> element is required: an amount without it has no unit, so its price is
    not used (and no currency is assumed). A currency outside EUR/USD/GBP is kept as stated
    and reported as unsupported. A symbol that names another currency than <currency> is a
    contradiction, so that price is not used either.
    """
    stated = (currency or "").strip().upper()
    if not price_raw or not price_raw.strip():
        return ParsedPrice(None, price_raw, "missing", currency=stated)
    if not stated:
        return ParsedPrice(None, price_raw, "ambiguous", currency="")
    if stated not in _CURRENCIES:
        return ParsedPrice(None, price_raw, "unsupported", currency=stated)
    has_symbol = any(sym in price_raw for sym in _SYMBOLS)
    parsed = parse_price(
        price_raw if has_symbol else f"{price_raw} {stated}", allow_currencies=_CURRENCIES
    )
    if parsed.currency != stated:
        return ParsedPrice(None, price_raw, "ambiguous", currency=stated)
    # The raw text is the feed's own <price>, not the string built to parse it.
    return dataclasses.replace(parsed, raw=price_raw)


_HOST_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_HOSTNAME = re.compile(rf"(?:{_HOST_LABEL}\.)*{_HOST_LABEL}")
# A host whose last label is a number (decimal or 0x hex) is read as an IPv4 address.
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)")
# The full stops IDNA reads as label separators.
_IDNA_DOTS = str.maketrans(dict.fromkeys("\u3002\uff0e\uff61", "."))
_DEFAULT_PORTS = {"http": 80, "https": 443}
# A page as a browser compares addresses: scheme, credentials, host, port, path and query.
_PageKey = Tuple[str, str, str, int, str, str]
# The blocks whose unassigned code points are right-to-left (DerivedBidiClass.txt), so a
# letter newer than Python's Unicode data in one of them still calls for the bidi rule.
_RTL_BLOCKS = (
    (0x0590, 0x08FF),
    (0xFB1D, 0xFDFF),
    (0xFE70, 0xFEFF),
    (0x10800, 0x10FFF),
    (0x1E800, 0x1EFFF),
)
# What a browser percent-encodes in a user name or password (the URL Standard's userinfo
# set), besides controls, spaces and every code point above U+007E.
_USERINFO_ENCODED = frozenset('"#<>?`{}/:;=@[\\]^|')


def _is_right_to_left(char: str) -> bool:
    direction = unicodedata.bidirectional(char)
    if direction:
        return direction in ("R", "AL", "AN")
    return any(low <= ord(char) <= high for low, high in _RTL_BLOCKS)


_AUTHORITY = re.compile(r"([^:/?#]+://)([^/?#]*)(.*)", re.DOTALL)


def _split_credentials(url: str) -> Tuple[str, str]:
    """The address without its user name and password, and its authority as written.
    Python's urlsplit checks brackets across the whole authority, so it refuses
    "https://user[1]@host/", which a browser reads (writing the user name "user%5B1%5D");
    only the host's brackets (an IPv6 address) are left for it to check."""
    match = _AUTHORITY.fullmatch(url)
    if match is None:
        return url, ""
    start, authority, rest = match.groups()
    return start + authority.rpartition("@")[2] + rest, authority


def _credentials(netloc: str) -> Optional[str]:
    """The user name and password of an address as a browser writes them back, or None if
    they cannot be written: percent-encoded, and without an empty password, so "name:@" is
    "name", "caf\u00e9" is "caf%C3%A9" and ":@" is nothing at all."""
    userinfo, at, _ = netloc.rpartition("@")
    if not at:
        return ""

    def encode(part: str) -> str:
        return "".join(
            "".join(f"%{byte:02X}" for byte in char.encode("utf-8"))
            if char in _USERINFO_ENCODED or not "!" <= char <= "~"
            else char
            for char in part
        )

    username, _, password = userinfo.partition(":")
    try:
        username, password = encode(username), encode(password)
    except UnicodeEncodeError:  # a lone surrogate
        return None
    return f"{username}:{password}" if password else username


def _a_label(label: str) -> Optional[str]:
    """A mapped Unicode label's ASCII (xn--) form, checked as Chromium checks it (UTS #46
    with CheckJoiners and CheckBidi, without CheckHyphens or the STD3 rules), or None. So
    "\U0001f3ae" and "caf\u00e9_games" are accepted, while a joiner out of place
    ("a\u200db") or a label that begins with a combining mark is refused. The bidi rule
    applies to a label with a right-to-left letter in it, as in Chromium, so an emoji newer
    than Python's Unicode data ("\U0001fae9") is not refused for want of a direction."""
    if label.startswith("xn--") or unicodedata.category(label[0]).startswith("M"):
        return None
    try:
        for position, char in enumerate(label):
            if char in "\u200c\u200d" and not idna.valid_contextj(label, position):
                return None
        if any(_is_right_to_left(char) for char in label):
            idna.check_bidi(label)
        return "xn--" + label.encode("punycode").decode("ascii")
    except (UnicodeError, ValueError):  # idna.IDNAError included
        return None


def _canonical_host(host: str) -> Optional[str]:
    """The host as a browser resolves it, in ASCII and without the root's trailing dot, or
    None when a browser would refuse it. An IP address is written in its standard form. A
    Unicode host is mapped as Chromium maps it (UTS #46, non-transitional, STD3 rules off)
    and each Unicode label checked by _a_label, so "caf\u00e9" is "xn--caf-dma"; an ASCII
    label is read as written, as Chromium reads "xn--a". "\u3002" and the other IDNA full
    stops separate labels. A host whose last label is a number must be a valid IPv4 address
    ("999.999.999.999" is not)."""
    host = host.translate(_IDNA_DOTS)
    if host.endswith("."):
        host = host[:-1]
    if not host:
        return None
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not host.isascii():
        try:
            host = idna.uts46_remap(host, std3_rules=False, transitional=False)
        except UnicodeError:  # a code point UTS #46 disallows
            return None
    labels = []
    for label in host.split("."):
        if not label.isascii():
            ascii_label = _a_label(label)
            if ascii_label is None:
                return None
            label = ascii_label
        labels.append(label.lower())
    ascii_host = ".".join(labels)
    if _NUMERIC_LABEL.fullmatch(labels[-1]):
        try:
            return str(ipaddress.IPv4Address(ascii_host))
        except ValueError:  # a number a browser would read as an invalid IPv4 address
            return None
    if len(ascii_host) > 253 or not _HOSTNAME.fullmatch(ascii_host):
        return None
    return ascii_host


def _page_key(text: str) -> Optional[_PageKey]:
    """The page an http(s) address names, as a browser would compare it, or None when it is
    no address a browser could open: it needs a valid host (_canonical_host), a port that is
    a number in range if one is given, no spaces, and no backslash before the query or
    fragment (a browser reads "\\" there as "/", so "https://a.itch.io\\@b.itch.io/" is on
    a.itch.io; in "?q=a\\b" it is kept as written). "https://:443/game" and
    "https://bad host/game" are not addresses; "https://caf\u00e9.itch.io/g" and
    "https://xn--caf-dma.itch.io./g" name one page, and so do "https://name:@h/g" and
    "https://name@h/g" (credentials compare as a browser writes them back), while a port
    written out (":0") or another user name makes another."""
    if "\\" in re.split(r"[?#]", text, maxsplit=1)[0]:
        return None
    if any(char.isspace() for char in text):
        return None
    address, authority = _split_credentials(text)
    try:
        parts = urlsplit(address)
        host, port = parts.hostname, parts.port
    except ValueError:  # a port that is not a number in range, or a malformed host
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    canonical = _canonical_host(host)
    if canonical is None:
        return None
    port = port if port is not None else _DEFAULT_PORTS[scheme]
    credentials = _credentials(authority)
    if credentials is None:
        return None
    return (scheme, credentials, canonical, port, parts.path or "/", parts.query)


def product_page_key(text: Optional[str]) -> Optional[_PageKey]:
    """Use the feed's page identity for credential-free product links across sources."""
    key = _page_key(text) if text else None
    return key if key and not key[1] else None


def _is_web_url(text: str) -> bool:
    return _page_key(text) is not None


def game_url(item: ET.Element) -> str:
    """The game's page: the item's <link>, or its <guid> when that is a permalink. A guid
    marked isPermaLink="false" is an opaque id, not a page, and so is an unmarked guid that
    is not written as a web address. Every <link>, every guid marked isPermaLink="true" and
    every unmarked guid written as an http(s) address must be a valid web address, and they
    must all name the same page, as a browser compares them (_page_key); otherwise, or with
    no page named at all, the item is unusable. The first of them is the game's URL."""
    links = [(element.text or "").strip() for element in item.findall("link")]
    for link in links:
        if not _is_web_url(link):
            raise ValueError(f"link {link!r} is not a web address")
    permalinks = []
    for element in item.findall("guid"):
        guid = (element.text or "").strip()
        marked = (element.get("isPermaLink") or "").strip().lower()
        if marked == "false":
            continue
        if marked == "true" or re.match(r"https?:", guid, re.IGNORECASE):
            if not _is_web_url(guid):
                raise ValueError(f"permalink guid {guid!r} is not a web address")
            permalinks.append(guid)
    pages = {_page_key(url): url for url in reversed(links + permalinks)}
    if not pages:
        raise ValueError("no game page: neither guid nor link is a web address")
    if len(pages) > 1:
        urls = list(dict.fromkeys(links + permalinks))
        raise ValueError(f"the item names different pages: {', '.join(urls)}")
    return next(iter(pages.values()))


def parse_feed_item(item: ET.Element, feed_url: str) -> Product:
    name = _text(item, "plainTitle")
    if not name:
        raise ValueError("missing plainTitle")
    guid = game_url(item)
    price_raw = _text(item, "price")
    parsed = feed_price(price_raw, _text(item, "currency") or "")
    categories = feed_categories(item, name, price_raw)
    return Product(
        name=name,
        price=parsed.value,
        price_raw=parsed.raw,
        price_status=parsed.status,
        currency=parsed.currency,
        availability="Unknown",
        availability_raw=None,
        availability_reason=NO_STOCK_REASON,
        source_url=feed_url,
        source_id=itch_source_id(guid),
        product_url=guid,
        image_url=_text(item, "imageurl"),
        category=categories[0] if categories else None,
        categories=categories or None,
        parser_version=PARSER_VERSION,
    )


class _DeclaresDTD(Exception):
    pass


def _refuse_dtd(*_args: object) -> None:
    raise _DeclaresDTD()


def _declares_dtd(raw: bytes) -> bool:
    """True if the document has a DOCTYPE (where entities are declared), in any encoding.

    The XML parser reads the document as itself, so the check holds for UTF-16 or any other
    encoding it accepts, unlike a search of the raw bytes. Not-XML is left to the real parse.
    """
    scanner = expat.ParserCreate()
    scanner.StartDoctypeDeclHandler = _refuse_dtd
    scanner.EntityDeclHandler = _refuse_dtd
    try:
        scanner.Parse(raw, True)
    except _DeclaresDTD:
        return True
    except expat.ExpatError:
        return False
    return False


def _browse_page(url: str) -> Optional[Tuple[str, str]]:
    """(host, path) of the browse page a feed URL or channel link names: the feed
    https://itch.io/games/top-sellers.xml?page=2 and the link https://itch.io/games/top-sellers
    both give ("itch.io", "/games/top-sellers"). None for anything that is not http(s)."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    path = parts.path.rstrip("/")
    path = path[: -len(".xml")] if path.endswith(".xml") else path
    return parts.netloc.lower(), path or "/"


def parse_feed(content: Union[str, bytes], url: str, number: int) -> PageResult:
    raw_bytes = content if isinstance(content, bytes) else content.encode("utf-8")
    result = PageResult(number, url)
    result.set_raw_html(raw_bytes)
    if _declares_dtd(raw_bytes):
        # A DTD is the only place entities can be declared; RSS from itch.io has none.
        result.errors.append("layout_unrecognized: feed declares a DTD; refused")
        return result
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        result.errors.append(f"layout_unrecognized: not XML ({exc})")
        return result
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        result.errors.append(f"layout_unrecognized: expected <rss><channel>, got <{root.tag}>")
        return result
    # Each browse feed names its own page: an on-sale feed served for top sellers (a cache or
    # routing mix-up) would otherwise be saved as top sellers.
    expected, stated = _browse_page(url), _browse_page(channel.findtext("link") or "")
    if expected is not None and stated != expected:
        result.errors.append(
            f"wrong_feed: the channel is {channel.findtext('link') or 'unnamed'}, not "
            f"{urlunsplit(('https', expected[0], expected[1], '', ''))}"
        )
        return result
    items = channel.findall("item")
    if not items:
        result.status = "empty"
        result.source_end = True
        return result
    # And its page: page 3 (or page 1 again) served for page 2 would otherwise be saved as
    # page 2. The first page's title has no marker.
    marker = _PAGE_MARKER.search(channel.findtext("title") or "")
    stated_page = int(marker.group(1)) if marker else 1
    if stated_page != number:
        result.errors.append(f"wrong_page: the channel is page {stated_page}, not page {number}")
        return result
    for index, item in enumerate(items):
        try:
            result.products.append(parse_feed_item(item, url))
        except (ValueError, TypeError) as exc:
            result.errors.append(f"item {index + 1}: {exc}")
            result.rejected_cards += 1
    result.status = (
        "partial" if result.errors and result.products else "failed" if result.errors else "success"
    )
    evidence = [(p.source_id, p.product_url, p.name, p.price_raw) for p in result.products]
    if evidence:
        result.fingerprint = hashlib.sha256(
            json.dumps(evidence, sort_keys=True).encode()
        ).hexdigest()
    return result


class ItchFeedAdapter:
    """Adapter for itch.io browse-page RSS feeds (top sellers, on sale, new and popular)."""

    name = "itch"
    ready_selector = "rss"
    empty_text = "No items"
    default_url = DEFAULT_FEED_URL

    def page_url(self, base_url: str, number: int) -> str:
        return default_page_url(base_url, number)

    def parse_page(self, content: Union[str, bytes], url: str, number: int) -> PageResult:
        return parse_feed(content, url, number)
