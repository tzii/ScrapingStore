"""SourceAdapter protocol and shared evidence-preserving parsing primitives."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import TYPE_CHECKING, Optional, Protocol, Tuple, Union
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import Tag

if TYPE_CHECKING:
    from scrapingstore.sources.results import PageResult


@dataclass(frozen=True)
class ParsedPrice:
    value: Optional[float]
    raw: Optional[str]
    status: str
    currency: str = "EUR"


class SourceAdapter(Protocol):
    """Contract implemented by every site adapter (Oxylabs, JSON-LD, Recipe, Mock)."""

    name: str
    empty_text: str

    @property
    def ready_selector(self) -> str: ...

    def page_url(self, base_url: str, number: int) -> str: ...

    def parse_page(self, content: Union[str, bytes], url: str, number: int) -> "PageResult": ...


def default_page_url(base_url: str, number: int) -> str:
    """Append or replace ?page=N for pages > 1, preserving existing query params."""
    parts = urlsplit(base_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "page"]
    if number > 1:
        query.append(("page", str(number)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def parse_price(raw: Optional[str], *, allow_currencies: Tuple[str, ...] = ("EUR",)) -> ParsedPrice:
    """Parse prices strictly without inventing values or silently accepting ambiguities.

    EUR contract: 2 decimals; grouped thousands; no negatives or multiple amounts.
    """
    if not raw or not raw.strip():
        return ParsedPrice(None, raw, "missing")
    text = raw.strip().replace("\u00a0", " ").replace("\u202f", " ")
    if any(mark in text for mark in ("-", "\u2212", "+")):
        return ParsedPrice(None, raw, "invalid")

    # Detect currency
    currency = "EUR"
    symbol_map = {"€": "EUR", "$": "USD", "£": "GBP"}
    detected: list[str] = []
    for sym, code in symbol_map.items():
        if sym in text:
            if text.count(sym) > 1:
                return ParsedPrice(None, raw, "ambiguous")
            detected.append(code)
    for code in ("EUR", "USD", "GBP"):
        matches = re.findall(rf"\b{code}\b", text)
        if len(matches) > 1:
            return ParsedPrice(None, raw, "ambiguous")
        if matches and code not in detected:
            detected.append(code)

    if len(detected) > 1:
        return ParsedPrice(None, raw, "ambiguous")
    if detected:
        currency = detected[0]
        if currency not in allow_currencies:
            return ParsedPrice(None, raw, "unsupported", currency=currency)

    text = re.sub(r"^(?:€|\$|£|EUR|USD|GBP)\s*|\s*(?:€|\$|£|EUR|USD|GBP)$", "", text).strip()

    patterns = (
        r"\d+(?:[.,]\d{2})?",
        r"\d{1,3}(?:\.\d{3})+,\d{2}",
        r"\d{1,3}(?:,\d{3})+\.\d{2}",
        r"\d{1,3}(?: \d{3})+(?:[.,]\d{2})?",
    )
    if not any(re.fullmatch(pattern, text) for pattern in patterns):
        return ParsedPrice(None, raw, "unsupported", currency=currency)

    text = text.replace(" ", "")
    if "," in text and "." in text:
        decimal_mark = "," if text.rfind(",") > text.rfind(".") else "."
        text = text.replace("." if decimal_mark == "," else ",", "")

    try:
        value = float(Decimal(text.replace(",", ".")))
    except (InvalidOperation, OverflowError):
        return ParsedPrice(None, raw, "invalid", currency=currency)

    return (
        ParsedPrice(value, raw, "known", currency=currency)
        if isfinite(value)
        else ParsedPrice(None, raw, "invalid", currency=currency)
    )


_PURCHASE_PHRASE = r"add to (?:basket|cart|bag)|buy(?: it)? now|order now|purchase"
PURCHASE_BUTTON_TEXT = re.compile(rf"^(?:\s*(?:{_PURCHASE_PHRASE})\s*)+$", re.IGNORECASE)
PURCHASE_PHRASE = re.compile(rf"\b(?:{_PURCHASE_PHRASE})\b", re.IGNORECASE)


# A stock statement counts only when a whole sentence of it is one of these plain,
# present-tense forms. Anything else that talks about stock ("Back in stock Monday",
# "Notify me if out of stock", "May be in stock", "No longer out of stock") is not a clear
# statement of stock now, and makes the text Unknown. A list of what to accept stays
# correct as stores find new ways to hedge; a list of hedges to reject never did.
_NOUN = r"(?:(?:this\s+)?(?:item|product)|it)"
_SUBJECT = rf"(?:{_NOUN}\s+is\s+|it['\u2019]s\s+|is\s+)?"
_COUNT = r"0*[1-9]\d*"  # a quantity in stock must be at least one: "Only 0 left" is not
_IN_STOCK_STATEMENT = re.compile(
    rf"{_SUBJECT}(?:(?:currently|now)\s+)?(?:back\s+)?in[\s-]?stock(?:\s+now)?"
    rf"(?:\s*\(?{_COUNT}\s+available\)?)?"
    rf"|only\s+{_COUNT}\s+left(?:\s+in[\s-]?stock)?"
    rf"|{_COUNT}\s+(?:left\s+)?in[\s-]?stock"
)
_OUT_OF_STOCK_STATEMENT = re.compile(
    rf"{_SUBJECT}(?:(?:currently|temporarily|now)\s+)?"
    r"(?:out[\s-]?of[\s-]?stock|sold[\s-]?out|unavailable)"
    rf"|{_SUBJECT}(?:currently\s+)?(?:not|no\s+longer)(?:\s+currently)?\s+in[\s-]?stock"
    rf"|(?:{_NOUN}\s+)?isn['\u2019]t(?:\s+currently)?\s+in[\s-]?stock"
)
# "Notify me when back in stock" is offered beside items that are out of stock: it agrees
# with an out-of-stock statement and contradicts an in-stock one, but says nothing alone.
_RESTOCK_ALERT = re.compile(
    r"(?:notify|email|alert|tell|let)\s+me\s+(?:know\s+)?when\s+"
    r"(?:(?:it|this(?:\s+item)?)\s+is\s+|it['\u2019]s\s+)?"
    r"(?:back\s+in[\s-]?stock|in[\s-]?stock|available(?:\s+again)?|restocked)"
)
# A count of what is left: a quantity, then at most two words, then "left" or "remaining":
# "Only 0 left", "Only zero left", "None left", "No more units left", "0 products
# remaining". Not "the image on the left" (no quantity), "2 days remaining to order" or
# "5 h remaining" (a span of time), or "image 2 on the left" and "picture 2 at top left" (a
# direction: "left" right after "the", "on", "to" or another word that can only lead to a
# direction, or after one of those and a position such as "top"). A word that may name the
# product ("tank top left", "red bottom left") keeps the count, so the text is Unknown
# rather than read one way. An image's number followed by a direction ("image 2 is top
# left", "photo 3 upper left") is taken out first (_IMAGE_DIRECTION).
_TIME_WORD = (
    r"(?:days?|d|hours?|hrs?|h|minutes?|mins?|seconds?|secs?|weeks?|wks?|months?|mos?"
    r"|years?|yrs?|nights?)"
)
_DIRECTION_WORD = r"(?:the|your|my|our|their|his|her|its|to|on|at|far)"
_POSITION_WORD = r"(?:top|bottom|upper|lower|middle|center|centre|far)"
_WORD = rf"(?!{_TIME_WORD}\b)[a-z]+\s+"
_QUANTITY_LEFT = (
    r"\b(?:\d+|oddnumber|zero|none|no|nothing|one|two|three|four|five|six|seven|eight|nine"
    rf"|ten|few|several|some|any)\s+(?:(?:{_WORD}){{0,2}}remaining"
    rf"|(?:(?!{_DIRECTION_WORD}\s+{_POSITION_WORD}\b)(?:{_WORD})?(?!{_DIRECTION_WORD}\b){_WORD})?"
    r"left)\b"
)
# An image's number and the direction after it: "image 2 is top left", "photo #3 upper
# left", "fig. 3 on the left", "picture # 2 is at the bottom left". It says where to look,
# not how many are left, so it is taken out before stock is read. A direction needs a word
# that leads to one ("on", "the", "top" ...), or "is left" and a layout word after a space
# or a hyphen ("image 2 is left of center", "is left-aligned", "is left hand side"): "frame
# 0 units left", "photo 3 left", "frames 0 are left", "3 are left over" and "0 are
# left-all gone" stay counts, and so does any text in doubt (a word not listed, a
# typographic hyphen): unknown stock is safer than wrong stock. Spaces here
# never cross a line, which ends a sentence. Each run of spaces before the number, right
# after it and after "is" is read once and never given back (a lookahead and a
# backreference make it atomic, as Python 3.10's re has no possessive quantifier): what
# follows it is never a space, so no match is lost.
_GAP = r"[^\S\n]"
# "3 are left-most have sold" is a count.
_LAYOUT_WORD = (
    r"(?:of|aligned|justified|hand|handed|side"
    rf"|most(?!{_GAP}+(?:have|has|had|are|is|was|were|will|sold|gone)\b))"
)
# Layout only after a hyphen ("left-facing"): "3 are left facing the wall" is a count. "top"
# and its like must end the phrase: "0 are left-top quality" and "left-top-quality" are counts.
_LAYOUT_COMPOUND = (
    r"(?:align|justify|center|centre|centered|centred|facing|leaning|pointing|oriented|sided"
    rf"|tilted|slanted|bound|to[-\u2010]right|(?:top|bottom|front|rear)(?!{_GAP}*[-\u2010\w]))"
)


def _spaces(name: str) -> str:
    return rf"(?=(?P<{name}>{_GAP}*))(?P={name})"


_IMAGE_DIRECTION = re.compile(
    r"\b(?:image|photo|photograph|picture|pic|figure|fig|slide|thumbnail|view|video|frame"
    rf"|illustration|diagram)s?\.?{_spaces('a')}(?:#{_spaces('b')})?(?:\d+|one|two|three"
    rf"|four|five|six|seven|eight|nine|ten){_GAP}{_spaces('c')}"
    rf"(?=(?:is|are){_GAP}{_spaces('d')}(?:(?:in|{_DIRECTION_WORD}|{_POSITION_WORD})\b"
    rf"|left(?:-{_LAYOUT_COMPOUND}|(?:-|{_GAP}{_spaces('e')}){_LAYOUT_WORD})\b)"
    rf"|(?:in|{_DIRECTION_WORD}|{_POSITION_WORD})\b)"
    rf"(?:(?:is|are){_GAP}{_spaces('f')})?(?:(?:on|at|to|in){_GAP}+)?"
    rf"(?:(?:the|your|my|our|their|his|her|its){_GAP}+)?(?:{_POSITION_WORD}{_GAP}+)?left\b"
)
# Words that make a sentence about stock. One that is none of the forms above is unclear.
_STOCK_WORDS = re.compile(
    rf"stock|sold[\s-]?out|availab|pre-?order|back-?order|notify|{_QUANTITY_LEFT}"
)
# A number with a sign, or with points or commas before a digit ("-1", "+3", ".5", "0.5",
# "-.5", "1,000", "0..5"), is no count of what is in stock. Each is read as the word
# "oddnumber", which no stock statement accepts, so neither the sign nor the point is lost
# with the punctuation around a sentence. Points and commas count only before a digit, so
# the full stop after "$9.99." still ends its sentence; a match starts only where a run of
# digits and points does, so a long run of digits is read once.
_ODD_NUMBER = re.compile(
    r"[-+\u00b1\u2010-\u2015\u2212]\s*[.,]*\d+(?:[.,]+\d+)*"
    r"|(?<![\d.,])\d*(?:[.,]+\d+)+"
)
# Question marks NFKC does not fold into "?" (it turns the Greek one into ";"), and the
# inverted ones that open a question.
_QUESTION_FORMS = str.maketrans(
    {
        **dict.fromkeys(
            "\u037e\u055e\u061f\u1367\u1945\u203d\u2753\u2754\u2cfa\u2cfb\u2e2e\u2e54"
            "\ua60f\ua6f7\U00011143\U0001f679\U0001f67a\U0001f67b\U0001fbc4\U000e003f",
            "?",
        ),
        **dict.fromkeys("\u2e18\U0001e95f", "\u00bf"),
    }
)
_SCHEMA_URL = re.compile(r"(?:https?://)?(?:www\.)?schema\.org/")
_LABEL = re.compile(r"^(?:availability|stock\s+status|stock|status)\b\s*:?\s*")
# Each sentence with the punctuation that ends it: a question ("Out of stock?", or one that
# opens with "\u00bf") states nothing.
_SENTENCE = re.compile(r"([^.;!?|\n\u2022\u00b7]*)([.;!?|\n\u2022\u00b7]*)")


def _plain_text(text: str) -> str:
    """The text with every question mark written "?", compatibility forms folded (NFKC:
    "\uff13" is "3", "\uff1f" is "?") and every decimal digit written in ASCII, so each form
    of a statement reads alike."""
    folded = unicodedata.normalize("NFKC", text.translate(_QUESTION_FORMS))
    return re.sub(r"\d", lambda m: str(unicodedata.decimal(m.group(0))), folded)


def availability_signal(text: str) -> Tuple[str, Optional[str]]:
    """Classify availability text, accepting only plain statements of stock now.

    The text is read sentence by sentence. A sentence counts only when it is a plain,
    present-tense statement: "In stock", "Only 3 left in stock", "Back in stock!", "Out of
    stock", "Sold out", "Not in stock", or the schema.org values InStock, OutOfStock and
    SoldOut. A sentence that talks about stock in any other way ("In stock soon", "Back in
    stock Monday", "May be in stock", "Notify me if out of stock", "No longer out of
    stock", "Out of stock?", "0 in stock", "Only 0 left", "-1 in stock", ".5 in stock",
    "Only zero left") makes the whole text Unknown, as do statements that disagree. Text is read in its plain
    form: fullwidth or other script digits and punctuation count as their ASCII forms.
    Purchase buttons
    ("Add to Basket") are not evidence of stock: stores show them on every card, in stock or
    not, so they are left out. "Notify me when back in stock" supports an out-of-stock
    statement and contradicts an in-stock one.
    """
    lower = PURCHASE_PHRASE.sub(".", _SCHEMA_URL.sub("", _plain_text(text).casefold()))
    if "left" in lower:  # an image direction ends in "left"; most texts have none
        lower = _IMAGE_DIRECTION.sub(" image ", lower)
    lower = _ODD_NUMBER.sub(" oddnumber ", lower)
    found: set[str] = set()
    unclear = False
    for sentence, ending in _SENTENCE.findall(lower):
        question = "?" in ending or "\u00bf" in sentence
        sentence = " ".join(sentence.split())
        sentence = _LABEL.sub("", re.sub(r"^[\W_]+|[\W_]+$", "", sentence))
        if not sentence:
            continue
        if question:
            unclear = unclear or bool(_STOCK_WORDS.search(sentence))
        elif _IN_STOCK_STATEMENT.fullmatch(sentence):
            found.add("In Stock")
        elif _OUT_OF_STOCK_STATEMENT.fullmatch(sentence):
            found.add("Out of Stock")
        elif _RESTOCK_ALERT.fullmatch(sentence):
            found.add("alert")
        elif _STOCK_WORDS.search(sentence):
            unclear = True
    if {"In Stock", "Out of Stock"} <= found or {"In Stock", "alert"} <= found:
        return "Unknown", "conflicting availability signals"
    if unclear:
        return "Unknown", "availability text is not a plain statement of stock now"
    if "Out of Stock" in found:
        return "Out of Stock", None
    if "In Stock" in found:
        return "In Stock", None
    if found:
        return "Unknown", "availability text only says when it may be in stock"
    return "Unknown", "no explicit availability signal"


def _is_placeholder_image(url: str) -> bool:
    low = url.strip().lower()
    if not low:
        return True
    if low.startswith("data:"):
        return True
    if any(
        token in low
        for token in ("placeholder", "blank.gif", "spacer.gif", "1x1.", "transparent.gif")
    ):
        return True
    return False


def _best_from_srcset(srcset: str) -> Optional[str]:
    candidates = [part.strip().split()[0] for part in srcset.split(",") if part.strip()]
    for url in reversed(candidates):
        if not _is_placeholder_image(url):
            return url
    return None


def extract_image_url(
    card: Tag, listing_url: str, *, resolve_relative: bool = True
) -> Optional[str]:
    """Extract a real image URL, checking lazy-load attrs and rejecting data: placeholders."""
    img = card.select_one("img")
    if img is None:
        return None

    candidates: list[str] = []
    for attr in ("data-src", "data-lazy-src", "data-original", "data-srcset", "srcset", "src"):
        val = img.get(attr)
        if not val:
            continue
        raw = str(val).strip()
        if attr in ("srcset", "data-srcset"):
            picked = _best_from_srcset(raw)
            if picked:
                candidates.append(picked)
        else:
            candidates.append(raw)

    for candidate in candidates:
        if _is_placeholder_image(candidate):
            continue
        if resolve_relative and listing_url:
            parts = urlsplit(candidate)
            if not parts.scheme and candidate.startswith("/"):
                return urljoin(listing_url, candidate)
        return candidate
    return None


_GENRE_OVERRIDES = {
    "role-playing": "Role-Playing",
    "rpg": "RPG",
    "fps": "FPS",
    "mmo": "MMO",
    "real-time-strategy": "Real-Time Strategy",
    "turn-based-strategy": "Turn-Based Strategy",
    "point-and-click": "Point & Click",
    "hack-and-slash": "Hack & Slash",
    "beat-em-up": "Beat 'Em Up",
    "sci-fi": "Sci-Fi",
}


def infer_genre_from_image_url(image_url: Optional[str]) -> Optional[str]:
    """Derive a clean category/genre from semantic asset paths like /assets/action.svg."""
    if not image_url or image_url.startswith("data:"):
        return None
    path = urlsplit(image_url).path
    match = re.search(r"/assets/([a-z0-9_-]+)\.svg$", path, re.IGNORECASE)
    if not match:
        return None
    slug = match.group(1).lower().replace("_", "-")
    if slug in ("placeholder", "default", "logo", "icon"):
        return None
    if slug in _GENRE_OVERRIDES:
        return _GENRE_OVERRIDES[slug]
    return " ".join(part.capitalize() for part in slug.split("-") if part)
